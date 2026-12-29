"""
API 入口 — 基于 FastAPI
提供 SSE 流式对话 + 对话管理 + 项目索引 + 记忆统计接口

同时托管 web/dist/ 静态界面（Vue 构建），访问根路径 / 即可使用。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from sage import __version__
from sage.config import get_config, reset_config


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期 — 启动时后台预热 Embedding 模型

    避免首条消息处理时才懒加载模型导致明显延迟（开发环境约30s，桌面端
    onefile 模式首次解压 .pyd/.dll 需数分钟）。

    后台执行不阻塞应用就绪，与前端初始化并行；即使预热未完成用户就发消息，
    LocalEmbedder._ensure_model 的类级单例锁会复用正在进行的加载，不会重复加载。
    """
    async def _warmup_embedder():
        try:
            from sage.context.index import LocalEmbedder
            embedder = LocalEmbedder()
            # 在线程池中执行，避免阻塞 asyncio 事件循环
            await asyncio.to_thread(embedder._ensure_model)
        except Exception as e:
            # 预热失败不影响应用启动，首条消息时仍会尝试加载
            logger.warning("Embedding 模型预热失败: %s", e)

    asyncio.create_task(_warmup_embedder())

    yield


app = FastAPI(
    title="Sage API",
    description="Sage — 多智能体协作的学术论文写作辅助系统",
    version=__version__,
    lifespan=lifespan,
)

# CORS 允许前端直连后端（绕过 Vite 代理的 SSE 缓冲问题）
# 开发模式：仅允许 Vite dev server
# 生产模式（PyInstaller 打包或 Electron）：允许任意 localhost 端口 + file:// + app://
# 注意：Starlette 的 allow_origins 不做端口通配（"http://localhost:*" 无效），
# 任意 localhost 端口需用 allow_origin_regex 正则匹配；file:// 页面 Origin 为 "null"。
if getattr(sys, 'frozen', False) or os.environ.get("SAGE_PRODUCTION", ""):
    _cors_origins = ["file://", "null", "app://", "tauri://localhost"]
    _cors_origin_regex = r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?$"
else:
    _cors_origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
    _cors_origin_regex = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=_cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 静态 Web 界面托管（Vue 构建产物）
if getattr(sys, 'frozen', False):
    # PyInstaller 打包后：多候选路径尝试，覆盖常见的 datas 放置布局变更
    _base = Path(sys._MEIPASS)
    _index_found = False
    for _p in [
        _base / "web" / "dist",
        _base / "_internal" / "web" / "dist",
        _base / "web",                          # 未构建 dist 时直接托管 web/
        _base / "_internal" / "web",
    ]:
        if (_p / "index.html").exists():
            WEB_DIR = _p
            _index_found = True
            break

    if not _index_found:
        # 最后手段：递归搜索 _MEIPASS 下任意包含 index.html 的目录
        for _p in sorted(_base.glob("**/index.html"), key=lambda x: len(str(x))):
            _candidate = _p.parent
            if (_candidate / "assets").is_dir():
                WEB_DIR = _candidate
                _index_found = True
                break

    if not _index_found:
        # 所有路径都失效时返回一个占位目录，后续挂载时跳过
        WEB_DIR = _base / "web" / "dist"
else:
    WEB_DIR = Path(__file__).parent.parent.parent / "web" / "dist"

# 全局 Agent 缓存 — 按 conversation_id 复用，实现多轮对话记忆
# key: conversation_id, value: AgentLoop 实例
_MAX_AGENTS = 50  # 缓存上限，防止内存无限增长
_agents: dict[str, "AgentLoop"] = {}
# 最近使用时间（unix 秒），配合 LRU 淘汰
_agent_last_used: dict[str, float] = {}
# 正在处理中的会话集合 — 并发请求保护：
# 同一会话同一时刻只允许一个 SSE 请求在执行，后续请求返回 busy 提示
_conv_busy: set[str] = set()
# .env 写锁 — 防止并发保存配置时读改写竞态
_ENV_WRITE_LOCK = threading.Lock()


async def _pool_search_literature(query: str, top_k: int | None = None):
    """跨工作空间文献检索（池模式包装函数）— 委托给 paper_ops 的统一实现"""
    from sage.tools.paper_ops import pool_search_literature
    return await pool_search_literature(query=query, top_k=top_k)


def _apply_pool_mode(agent, pool_mode: bool):
    """根据池模式状态切换 agent 的 search_literature 工具注册

    pool_mode=True 时替换为跨工作空间检索；False 时恢复为单工作空间检索。
    """
    from sage.tools.engine import SEARCH_LITERATURE_SCHEMA
    from sage.tools.paper_ops import PaperOps

    if pool_mode:
        agent.tools.register("search_literature", _pool_search_literature, SEARCH_LITERATURE_SCHEMA)
    else:
        paper_ops = PaperOps(agent.workspace)
        agent.tools.register("search_literature", paper_ops.search_literature, SEARCH_LITERATURE_SCHEMA)


def _evict_lru_agent():
    """LRU 淘汰：删除最久未使用且当前未在处理中的 Agent

    正在处理中的会话（在 _conv_busy 中）绝不淘汰，即使因此短暂超过缓存上限。
    """
    candidates = [cid for cid in _agents if cid not in _conv_busy]
    if not candidates:
        return
    oldest = min(candidates, key=lambda cid: _agent_last_used.get(cid, 0.0))
    del _agents[oldest]
    _agent_last_used.pop(oldest, None)


def _get_or_create_agent(conversation_id: str | None = None):
    """获取或创建 Agent（按 conversation_id 复用，保持多轮对话上下文）

    所有 LLM 配置从 .env 读取，前端设置通过 _save_user_settings 写入 .env。
    如果传入已有 conversation_id，会从 SQLite 恢复历史消息到 Agent 上下文。
    """
    from sage.agent.loop import create_agent

    if conversation_id and conversation_id in _agents:
        _agent_last_used[conversation_id] = time.time()
        return _agents[conversation_id], conversation_id

    agent = create_agent(workspace=_current_workspace(), conversation_id=conversation_id)

    # 如果是已有对话（非新对话），从 DB 恢复历史消息到上下文
    if conversation_id:
        _restore_agent_context(agent, conversation_id)

    # 超过上限时按 LRU 淘汰最久未使用的 Agent
    if len(_agents) >= _MAX_AGENTS:
        _evict_lru_agent()

    _agents[agent.conversation_id] = agent
    _agent_last_used[agent.conversation_id] = time.time()
    return agent, agent.conversation_id


def _restore_agent_context(agent, conversation_id: str):
    """从 SQLite 恢复历史消息到 Agent 的 ContextManager 中（委托给 AgentLoop 统一实现）"""
    try:
        agent.restore_history_from_db()

        # 恢复上次持久化的压缩统计（已压缩轮数 / 累计节省），
        # 使切换对话回来时环形指示器能继续显示历史压缩情况。
        try:
            from sage.memory.store import get_store
            store = get_store()
            stats = store.get_context_stats(conversation_id)
            agent.context.compression_stats["rounds"] = stats.get("compressed_rounds", 0)
            agent.context.compression_stats["saved_tokens"] = stats.get("saved_tokens", 0)
        except Exception as e:
            logger.warning("恢复上下文压缩统计失败 conversation_id=%s: %s", conversation_id, e)
    except Exception as e:
        # 恢复失败不影响核心功能，但必须留痕
        logger.warning("恢复对话上下文失败 conversation_id=%s: %s", conversation_id, e)


# ── 请求/响应模型 ──

# 多模态输入限制
MAX_IMAGES_PER_MESSAGE = 5          # 单条消息最多附带的图片数
_MAX_IMAGE_BASE64_CHARS = 7_000_000  # 单张图片 base64 上限（≈5MB 原始图）


class ImageAttachment(BaseModel):
    """用户附带的图片（多模态输入）

    data 为**不含前缀**的 base64（前端负责压缩），media_type 为 MIME 类型。
    """
    media_type: str = Field("image/png", description="MIME 类型（image/png、image/jpeg、image/webp、image/gif）")
    data: str = Field(..., description="base64 编码的图片数据（不含 data: 前缀）")

    @field_validator("media_type")
    @classmethod
    def _check_media_type(cls, v: str) -> str:
        allowed = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}
        v = (v or "image/png").strip().lower()
        if v not in allowed:
            raise ValueError(f"不支持的图片类型: {v}（允许: {', '.join(sorted(allowed))}）")
        return "image/jpeg" if v == "image/jpg" else v

    @field_validator("data")
    @classmethod
    def _check_data(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("图片数据为空")
        # base64 字符集校验 + 长度上限（5MB 原始图片 ≈ 6.7MB base64）
        if len(v) > _MAX_IMAGE_BASE64_CHARS:
            raise ValueError("单张图片过大（base64 超过 7MB），请压缩后再发送")
        if not all(c.isalnum() or c in "+/=" for c in v):
            raise ValueError("图片数据不是合法的 base64")
        return v


class ChatRequest(BaseModel):
    message: str = Field("", description="用户消息（纯图片消息可为空）")
    images: list[ImageAttachment] = Field(
        default_factory=list,
        description=f"附带的图片（多模态输入），最多 {MAX_IMAGES_PER_MESSAGE} 张",
    )
    conversation_id: str | None = Field(None, description="对话 ID（首次对话不传，后续传入以保持上下文）")
    settings: dict | None = Field(None, description="前端设置覆盖（已弃用，配置从 .env 读取）")
    mode: str = Field("single", description="已废弃：统一链路自动做意图分析路由（简单任务单Agent，复杂任务多智能体），该字段被忽略")
    pool_mode: bool = Field(False, description="全选池模式：True 时检索覆盖所有工作空间")
    force_role: str | None = Field(None, description="写作模式下强制指定处理角色（如 literature/coder/reviewer/debugger），跳过意图分析")
    force_complexity: str | None = Field(None, description="P2-2：强制指定任务复杂度（simple/complex），跳过意图分析")
    confirmed_intent: dict | None = Field(None, description="P2-2 阶段二：用户已确认的意图 {complexity, role}，跳过意图分析与确认闸门")
    intent_correction: dict | None = Field(None, description="P2-2：本次意图纠正记录 {original_input, orig:{complexity,role}, corrected:{complexity,role}, supplement}，用于生成用户画像")

    @model_validator(mode="after")
    def _check_payload(self):
        """校验消息内容与图片数量"""
        if not (self.message or "").strip() and not self.images:
            raise ValueError("消息内容不能为空（至少提供文字或一张图片）")
        if len(self.images) > MAX_IMAGES_PER_MESSAGE:
            raise ValueError(
                f"图片数量超出限制（最多 {MAX_IMAGES_PER_MESSAGE} 张，当前 {len(self.images)} 张）"
            )
        return self


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = __version__


class ConversationCreate(BaseModel):
    title: str = ""


class IndexRequest(BaseModel):
    force: bool = False


# ── 基础接口 ──

@app.get("/")
async def root():
    """Web 界面"""
    index_path = WEB_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    raise HTTPException(404, "Web 界面未找到，请先运行 cd web && npm install && npm run build")


# 挂载静态资源（JS/CSS/图片等）
if WEB_DIR.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")


@app.get("/health", response_model=HealthResponse)
async def health():
    """健康检查"""
    return HealthResponse()


def _parse_version(v: str) -> tuple:
    """将版本字符串解析为可比较的元组，去除 v 前缀"""
    v = v.strip().lstrip('vV')
    parts = []
    for p in v.split('.'):
        # 仅保留数字部分，忽略 -beta 等后缀
        num = ''
        for ch in p:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num) if num else 0)
    return tuple(parts)


@app.get("/api/update-check")
async def check_update():
    """检查 GitCode Releases 是否有新版本

    对比当前 __version__ 与 GitCode 最新 Release tag（格式如 v1.0.2）。
    网络失败时返回 has_update=False，不抛异常以免打扰用户。
    """
    current = __version__
    try:
        data = await asyncio.to_thread(_fetch_gitcode_latest_release)
        if not data:
            return {"has_update": False, "current": current, "latest": None, "reason": "fetch_failed"}
        latest_tag = data.get("tag_name") or ""
        latest_version = latest_tag.lstrip('vV')
        # 版本对比
        if _parse_version(latest_version) > _parse_version(current):
            return {
                "has_update": True,
                "current": current,
                "latest": latest_version,
                "release_url": data.get("html_url") or f"https://gitcode.com/{GITCODE_OWNER}/{GITCODE_REPO}/releases",
                "release_notes": data.get("body") or "",
                "release_name": data.get("name") or latest_version,
            }
        return {"has_update": False, "current": current, "latest": latest_version}
    except Exception:
        return {"has_update": False, "current": current, "latest": None, "reason": "network_error"}


@app.get("/debug/webfiles")
async def debug_web_files(request: Request):
    """调试接口：列出 WEB_DIR 路径和文件（仅本机可用）

    安全收紧（防局域网暴露）：
      1. 打包（生产）环境直接禁用（404）：该接口暴露本地 WEB 路径与文件清单。
      2. 设置 SAGE_DEBUG_ACCESS_TOKEN 后，需请求头携带 X-Sage-Debug-Token 且一致。
      3. 未设置令牌时，仅允许环回地址（127.0.0.1 / ::1）访问，
         其它来源一律拒绝——加固后端绑定 0.0.0.0 时被局域网其它机器探测。
    """
    if getattr(sys, "frozen", False):
        raise HTTPException(status_code=404, detail="Not Found")
    # 访问令牌校验：配置了令牌则强制要求携带，环回也不例外
    _token = get_config().debug_access_token
    if _token:
        _provided = request.headers.get("X-Sage-Debug-Token", "")
        if _provided != _token:
            raise HTTPException(status_code=403, detail="Forbidden")
    else:
        # 未配置令牌：仅环回地址可访问
        _client = request.client
        _host = (_client.host if _client else "") or ""
        if _host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(status_code=403, detail="Forbidden")
    web_path = str(WEB_DIR)
    exists = WEB_DIR.exists()
    index_exists = (WEB_DIR / "index.html").exists()
    assets_exists = (WEB_DIR / "assets").exists()
    files = []
    if exists:
        for f in sorted(WEB_DIR.rglob("*")):
            if f.is_file():
                files.append(str(f.relative_to(WEB_DIR)))
    return {
        "web_dir": web_path,
        "exists": exists,
        "index_html": index_exists,
        "assets_dir": assets_exists,
        "pyinstaller_frozen": getattr(sys, 'frozen', False),
        "meipass": getattr(sys, '_MEIPASS', None),
        "file_count": len(files),
        "files": files[:50],
    }


# ── 对话接口 ──

@app.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    """SSE 流式输出 — 实时返回 Agent 的思考和操作

    事件类型:
      - event: tool_start   工具调用开始
      - event: tool_result  工具执行结果
      - event: text         Agent 文本回复
      - event: text_replace 流结束前推送的规整全文（整体替换 text 累积结果，
                            用于消除 LLM 逐词换行导致的竖排）
      - event: reasoning    模型思考内容（reasoning_content，推理模型才有）
      - event: collaborate  多智能体协作事件（mode=writing 时）
      - event: error        错误
      - event: done         完成（data 中含 conversation_id）

    通过传入 conversation_id 实现多轮对话上下文保持。
    统一链路：所有对话先做意图分析——简单任务路由到单个 Agent 直接回复，
    复杂任务（完整论文/多章节等）自动进入多智能体协作（mode 字段已废弃，忽略）。
    """
    return StreamingResponse(
        _collaborate_stream(req, request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _build_intent_diff_text(original_input: str, orig: dict, corrected: dict, supplement: str) -> str:
    """P2-2：把一次意图纠正组织成结构化差异文本（零额外 LLM 调用）

    形如：用户请求「…」被系统判为 简单任务/撰写员，用户纠正为 完整论文(多智能体)/主编。
    写入语义记忆后，供后续意图分析（_analyze_intent_with_llm）召回反哺。
    """
    from sage.agents.orchestrator import _ROLE_LABELS

    def _label(c: str, r: str) -> str:
        rl = _ROLE_LABELS.get(r, r) if r else "—"
        cl = "完整论文(多智能体)" if c == "complex" else "简单任务"
        return f"{cl}/{rl}"

    text = (
        f"用户请求「{(original_input or '')[:80]}」的意图被系统判为 "
        f"{_label(orig.get('complexity', ''), orig.get('role', ''))}，"
        f"用户纠正为 {_label(corrected.get('complexity', ''), corrected.get('role', ''))}。"
    )
    if supplement:
        text += f" 用户补充说明：{supplement[:120]}。"
    return text


def record_intent_correction(conv_id: str, correction: dict) -> None:
    """P2-2：记录一次意图纠正 → 写 intent_feedback 表 + 语义记忆（生成用户画像、反哺后续意图分析）

    correction 结构: {original_input, orig:{complexity,role}, corrected:{complexity,role}, supplement}
    纯副作用，失败仅告警不影响主流程。
    """
    if not correction:
        return
    try:
        orig = correction.get("orig") or {}
        corrected = correction.get("corrected") or {}
        original_input = correction.get("original_input", "") or ""
        supplement = correction.get("supplement", "") or ""

        from sage.memory.store import get_store
        get_store().add_intent_feedback(
            conversation_id=conv_id,
            original_input=original_input,
            orig_complexity=orig.get("complexity", ""),
            orig_role=orig.get("role", ""),
            corrected_complexity=corrected.get("complexity", ""),
            corrected_role=corrected.get("role", ""),
            supplement=supplement,
        )

        # 结构化差异文本写入语义记忆，供后续意图分析召回反哺（零额外 LLM 调用）
        diff_text = _build_intent_diff_text(original_input, orig, corrected, supplement)
        from sage.memory.memory_orch import create_memory_orchestrator
        mem = create_memory_orchestrator()
        if mem and mem.semantic:
            mem.semantic.store(
                content=diff_text,
                memory_type="intent_correction",
                conversation_id=conv_id,
                importance=0.7,
            )
            # store() 不自动失效向量缓存，手动失效使新纠正立即可被后续 search 命中
            mem.semantic.invalidate_cache()
    except Exception as e:
        logger.warning("记录意图纠正反馈失败 (conversation_id=%s): %s", conv_id, e)


async def _collaborate_stream(req: ChatRequest, request: Request):
    """统一对话 SSE 流（意图分析：简单任务单Agent，复杂任务多智能体）

    与原 chat_stream 一样采用 producer task + 心跳保活机制：
    意图分析、工具执行、_run_worker 收集输出等阶段可能长时间无事件，
    需要定期发送 SSE 心跳注释（: heartbeat\\n\\n）防止前端 60s 超时 abort。
    """
    from sage.agents.orchestrator import create_orchestrator
    from sage.memory.store import get_store

    conv_id = req.conversation_id or str(uuid.uuid4())
    orchestrator = create_orchestrator(
        workspace=_current_workspace(), conversation_id=conv_id, pool_mode=req.pool_mode
    )

    # 持久化用户消息（统一链路后所有对话均有历史，worker 的上下文恢复依赖这些记录）
    try:
        store = get_store()
        store.create_conversation(conv_id)
        # P2-2：阶段二确认重跑（带 confirmed_intent）复用已持久化的原始消息，不重复写入 user 气泡
        if not req.confirmed_intent:
            # 多模态消息：文本存 content，图片存 attachments（base64 JSON），
            # 这样下一轮从数据库恢复历史时，模型仍能看到用户上一轮发过的图
            _imgs = [img.model_dump() for img in (req.images or [])]
            if _imgs:
                from sage.agents.orchestrator import _build_multimodal_content
                from sage.context.history import content_text, extract_attachments

                _content = _build_multimodal_content(req.message, _imgs)
                _text = content_text(_content)
                _attachments = json.dumps(extract_attachments(_content), ensure_ascii=False)
                store.add_message(
                    conversation_id=conv_id, role="user",
                    content=_text, attachments=_attachments,
                )
            else:
                store.add_message(conversation_id=conv_id, role="user", content=req.message)
            store.update_conversation_title(conv_id, req.message)
    except Exception as e:
        logger.warning("持久化用户消息失败 (conversation_id=%s): %s", conv_id, e)

    # P2-2：本次请求若携带意图纠正（用户在确认闸门改判/补充说明），记录反馈生成用户画像。
    # embedding 首次调用可能加载模型（较慢），放线程执行避免阻塞事件循环。
    if req.intent_correction:
        await asyncio.to_thread(record_intent_correction, conv_id, req.intent_correction)

    # 汇集本轮已流式输出的 agent 文本。
    # 定义在事件生成器与主消费循环共用的外层作用域（两处协程共享闭包变量），
    # 使「用户中途断开」时也能在 finally 里把已产生的部分回复落库。
    assistant_text_parts: list[str] = []
    _assistant_persisted = False

    def _persist_assistant():
        """将本轮回复持久化（正常收尾 / 异常 / 用户中断 三态共用，失败不影响主流程）

        用 _assistant_persisted 标志保证同一轮最多落库一次
        （done 事件、异常分支、中断分支、finally 兜底可能多路径触发，均不重复写库）。
        """
        nonlocal _assistant_persisted
        if _assistant_persisted:
            return
        text = "".join(assistant_text_parts).strip()
        if text:
            # 兜底规整：修复个别 LLM 把回复按 token 打散成逐词竖排的畸形输出
            text = _normalize_vertical_text(text)
            try:
                get_store().add_message(conversation_id=conv_id, role="assistant", content=text)
            except Exception as e:
                logger.warning("持久化回复消息失败 (conversation_id=%s): %s", conv_id, e)
        _assistant_persisted = True

    def _normalized_assistant_text() -> str:
        """返回本轮回复的竖排规整结果（供前端整体替换显示）。"""
        text = "".join(assistant_text_parts).strip()
        if not text:
            return ""
        return _normalize_vertical_text(text)

    async def event_stream():
        """实际的事件生成器，由 producer task 驱动"""
        # 并发保护：同一会话已有请求在处理中 → busy 提示，避免上下文互相污染
        if conv_id in _conv_busy:
            yield ("event", f"event: busy\ndata: {json.dumps({'content': '该对话上一条消息仍在处理中，请稍候再发送。'}, ensure_ascii=False)}\n\n")
            yield ("event", f"event: done\ndata: {json.dumps({'conversation_id': conv_id}, ensure_ascii=False)}\n\n")
            yield ("done", None)
            return
        _conv_busy.add(conv_id)

        try:
            async for event in orchestrator.collaborate(
                req.message,
                force_role=req.force_role,
                force_complexity=req.force_complexity,
                confirmed_intent=req.confirmed_intent,
                images=[img.model_dump() for img in (req.images or [])],
            ):
                if event.type == "task_created":
                    yield ("event", f"event: collaborate\ndata: {json.dumps({'phase': 'plan', 'role': event.role, 'content': event.content}, ensure_ascii=False)}\n\n")
                elif event.type == "worker_start":
                    yield ("event", f"event: collaborate\ndata: {json.dumps({'phase': 'start', 'role': event.role, 'content': event.content, 'tokens': event.tokens or {}}, ensure_ascii=False)}\n\n")
                elif event.type == "worker_done":
                    yield ("event", f"event: collaborate\ndata: {json.dumps({'phase': 'done', 'role': event.role, 'content': event.content}, ensure_ascii=False)}\n\n")
                elif event.type == "reflection":
                    yield ("event", f"event: collaborate\ndata: {json.dumps({'phase': 'reflection', 'role': event.role, 'content': event.content}, ensure_ascii=False)}\n\n")
                elif event.type == "reasoning":
                    yield ("event", f"event: reasoning\ndata: {json.dumps({'content': event.content, 'role': event.role}, ensure_ascii=False)}\n\n")
                elif event.type == "progress":
                    # 长任务进度通知（索引/OCR/查重等），带角色前缀
                    meta = event.metadata or {}
                    yield ("event", f"event: progress\ndata: {json.dumps({'content': event.content, 'role': event.role, 'tool': meta.get('tool', ''), 'current': meta.get('current'), 'total': meta.get('total')}, ensure_ascii=False)}\n\n")
                elif event.type == "text":
                    assistant_text_parts.append(event.content)
                    yield ("event", f"event: text\ndata: {json.dumps({'content': event.content, 'role': event.role}, ensure_ascii=False)}\n\n")
                elif event.type == "tool_start":
                    # 工具调用开始 — 前端展示工具卡片（与单Agent链路一致）
                    meta = event.metadata or {}
                    yield ("event", f"event: tool_start\ndata: {json.dumps({'tool': meta.get('tool', ''), 'args': meta.get('args', {}), 'content': event.content, 'tokens': event.tokens or {}, 'is_agent': False, 'agent_name': ''}, ensure_ascii=False)}\n\n")
                elif event.type == "tool_result":
                    # 工具执行结果 — 拦截删除确认请求（delete_file 返回 __DELETE_CONFIRM_REQUIRED__ 标记）
                    content = event.content or ""
                    if "__DELETE_CONFIRM_REQUIRED__" in content:
                        token = ""
                        del_path = ""
                        del_type = ""
                        for line in content.split("\n"):
                            if line.startswith("token:"):
                                token = line.split(":", 1)[1].strip()
                            elif line.startswith("path:"):
                                del_path = line.split(":", 1)[1].strip()
                            elif line.startswith("type:"):
                                del_type = line.split(":", 1)[1].strip()
                        yield ("event", f"event: delete_confirm_required\ndata: {json.dumps({'tool': (event.metadata or {}).get('tool', ''), 'token': token, 'path': del_path, 'type': del_type}, ensure_ascii=False)}\n\n")
                    else:
                        meta = event.metadata or {}
                        yield ("event", f"event: tool_result\ndata: {json.dumps({'tool': meta.get('tool', ''), 'content': event.content}, ensure_ascii=False)}\n\n")
                elif event.type == "retry":
                    # LLM 调用重试通知 — 前端展示 "重试中 (1/3)..."
                    meta = event.metadata or {}
                    yield ("event", f"event: retry\ndata: {json.dumps({'content': event.content, 'role': event.role, 'attempt': meta.get('attempt', 0), 'max_retries': meta.get('max_retries', 0), 'delay': meta.get('delay', 0), 'error': meta.get('error', '')}, ensure_ascii=False)}\n\n")
                elif event.type == "context_usage":
                    # 上下文用量通知 — 前端环形指示器展示（多智能体模式下带角色）
                    yield ("event", f"event: context_usage\ndata: {json.dumps({**(event.metadata or {}), 'role': event.role}, ensure_ascii=False)}\n\n")
                elif event.type == "intent_confirm_required":
                    # P2-2：意图确认闸门 — 高风险任务暂停，回显意图供前端确认/纠正
                    m = event.metadata or {}
                    yield ("event", f"event: intent_confirm_required\ndata: {json.dumps({'complexity': m.get('complexity'), 'role': m.get('role'), 'confidence': m.get('confidence'), 'reason': event.content, 'echo_message': m.get('echo_message', '')}, ensure_ascii=False)}\n\n")
                elif event.type == "done":
                    # 流式增量逐字到达，无法在过程中判断竖排；此处推送规整后的
                    # 完整正文，前端整体替换显示，消除逐词竖排。
                    _normalized = _normalized_assistant_text()
                    if _normalized and _normalized != "".join(assistant_text_parts).strip():
                        yield ("event", f"event: text_replace\ndata: {json.dumps({'content': _normalized}, ensure_ascii=False)}\n\n")
                    _persist_assistant()
                    yield ("event", f"event: done\ndata: {json.dumps({'conversation_id': conv_id, 'tokens': event.tokens or {}}, ensure_ascii=False)}\n\n")
                    yield ("done", None)
                    return
        except Exception as e:
            _normalized = _normalized_assistant_text()
            if _normalized and _normalized != "".join(assistant_text_parts).strip():
                yield ("event", f"event: text_replace\ndata: {json.dumps({'content': _normalized}, ensure_ascii=False)}\n\n")
            _persist_assistant()
            yield ("event", f"event: error\ndata: {json.dumps({'content': str(e), 'conversation_id': conv_id}, ensure_ascii=False)}\n\n")
            yield ("event", f"event: done\ndata: {json.dumps({'conversation_id': conv_id}, ensure_ascii=False)}\n\n")
            yield ("done", None)

    # 将事件生成器放入队列，主循环按心跳节奏消费
    event_queue: asyncio.Queue = asyncio.Queue()

    async def producer():
        try:
            async for item in event_stream():
                await event_queue.put(item)
        except Exception as e:
            await event_queue.put(("event", f"event: error\ndata: {json.dumps({'content': str(e), 'conversation_id': conv_id}, ensure_ascii=False)}\n\n"))
            await event_queue.put(("event", f"event: done\ndata: {json.dumps({'conversation_id': conv_id}, ensure_ascii=False)}\n\n"))
            await event_queue.put(("done", None))

    producer_task = asyncio.create_task(producer())
    heartbeat_interval = 10  # 秒（低于前端 60s 超时）

    try:
        while True:
            # 用户中断：客户端断开连接时立即停止消费并取消后台 producer，
            # 终止后续 LLM/工具轮次，节省 token（不断开则正常继续）
            if await request.is_disconnected():
                # 中断时先把已产生的部分回复落库，刷新页面后能看见 agent 已回答的内容
                _persist_assistant()
                break
            try:
                item_type, item_data = await asyncio.wait_for(
                    event_queue.get(),
                    timeout=heartbeat_interval,
                )
            except asyncio.TimeoutError:
                # 10 秒无事件 — 发送心跳注释，保持连接活跃
                if producer_task.done():
                    break
                yield ": heartbeat\n\n"
                continue

            if item_type == "done":
                break
            # item_type == "event"
            yield item_data
    except asyncio.CancelledError:
        pass
    finally:
        if not producer_task.done():
            producer_task.cancel()
            try:
                await producer_task
            except (asyncio.CancelledError, Exception):
                pass
        # 兜底：无论以何种路径收尾（done / 异常 / 中断 / 外层取消），
        # 只要存在已产生的回复且尚未落库，就保存下来（_persist_assistant 内部幂等去重）。
        # cancel 并 await producer_task 完成后，本轮文本已稳定，读取无竞态。
        _persist_assistant()
        _conv_busy.discard(conv_id)


# ── 对话管理接口 ──

@app.get("/conversations")
async def list_conversations(limit: int = 50):
    """获取对话列表（按更新时间倒序）"""
    from sage.memory.store import get_store

    store = get_store()
    conversations = store.list_conversations(limit=limit)
    return {"conversations": conversations}


@app.post("/conversations")
async def create_conversation(req: ConversationCreate):
    """创建新对话"""
    from sage.memory.store import get_store

    store = get_store()
    conv_id = str(uuid.uuid4())
    store.create_conversation(conv_id, req.title)
    return {"id": conv_id, "title": req.title}


@app.get("/conversations/{conversation_id}/messages")
async def get_messages(conversation_id: str, limit: int = 100):
    """获取对话消息列表"""
    from sage.memory.store import get_store

    store = get_store()
    messages = store.get_messages(conversation_id, limit=limit)
    return {"conversation_id": conversation_id, "messages": messages}


def _normalize_vertical_text(text: str) -> str:
    """竖排文本规范化 — 防御性修复被按 token 打散成\"每行极短\"的回复。

    实现在 sage.text_normalize，本处保留薄封装以兼容既有调用点。
    论文正文与成稿审阅也复用同一套逻辑（见 sage.paper_project）。
    """
    from sage.text_normalize import normalize_vertical_text

    return normalize_vertical_text(text)


def _replace_nth_data_placeholder(text: str, nth: int, value: str) -> tuple[str, int]:
    """把文本中第 nth 个【数据】占位直接替换为 value（nth 为 0-based）。

    Args:
        nth: 0 起计数，即第几个【数据】占位。
    Returns:
        (替换后的文本, 实际替换次数)。
    """
    import re as _re

    pat = _re.compile(_re.escape("【数据】"))
    count = 0
    def _rep(m: "_re.Match") -> str:
        nonlocal count
        if count == nth:
            count += 1
            return value
        count += 1
        return m.group(0)
    replaced = pat.sub(_rep, text)
    return replaced, (1 if count > nth else 0)


def _context_usage_payload(agent) -> dict:
    """构建上下文用量查询响应（当前占用 / 触发阈值 / 完整窗口 / 压缩统计）"""
    from sage.context.model_limits import COMPRESSION_TRIGGER_RATIO, get_context_window

    trigger = agent.context.history.summary_trigger_tokens or 1
    window = get_context_window(agent.context.history.model) or int(trigger / COMPRESSION_TRIGGER_RATIO)
    stats = getattr(agent.context, "compression_stats", {}) or {}
    current = agent.context.token_count()
    return {
        "current_tokens": current,
        "trigger_tokens": agent.context.history.summary_trigger_tokens,
        "max_tokens": window,
        "percent": round(current * 100 / window, 1) if window else 0,
        "compressed_rounds": stats.get("rounds", 0),
        "saved_tokens": stats.get("saved_tokens", 0),
    }


@app.get("/api/conversation/{conversation_id}/context-usage")
async def get_context_usage(conversation_id: str):
    """查询当前对话的上下文用量与压缩统计（切换对话时恢复环形指示器）"""
    agent, _ = _get_or_create_agent(conversation_id)
    return _context_usage_payload(agent)


@app.post("/api/conversation/{conversation_id}/recheck-context")
async def recheck_context(conversation_id: str):
    """模型切换后重新检查上下文是否超限，超限则立即压缩并持久化统计"""
    from sage.memory.store import get_store

    agent, _ = _get_or_create_agent(conversation_id)
    stats = getattr(agent.context, "compression_stats", {}) or {}
    rounds_before = stats.get("rounds", 0)
    await agent.context.maybe_compress(agent.llm)
    just_compressed = stats.get("rounds", 0) > rounds_before
    # 压缩后立即持久化最新统计（与对话记录关联）
    try:
        get_store().update_context_stats(
            conversation_id,
            stats.get("rounds", 0),
            stats.get("saved_tokens", 0),
        )
    except Exception as e:
        logger.warning("持久化上下文压缩统计失败: %s", e)

    payload = _context_usage_payload(agent)
    payload["just_compressed"] = just_compressed
    return payload


@app.get("/api/review/draft")
async def review_draft(conversation_id: Optional[str] = None):
    """成稿审阅 — 返回指定对话（或当前工作区）论文草稿的章节树

    每节包含：key/title/content/实际字数/目标字数/锁定状态/【数据】占位符列表，
    供前端「成稿审阅」视图展示字数进度、占位填写与逐段审阅。
    conversation_id 指定对话时审阅该对话隔离的草稿；缺省时回退工作区根目录旧稿。
    """
    from sage.paper_project import PaperProject

    ws = _current_workspace()
    project = _review_project(conversation_id)
    try:
        project.load()
    except Exception as e:
        logger.warning("审阅草稿加载失败: %s", e)
    tree = project.review_tree()
    return {
        "workspace": str(ws),
        "conversation_id": conversation_id,
        "total_words": project.draft_word_count(),
        "sections": tree,
        "draft_path": str(project._draft_path),
    }


def _review_project(conversation_id: Optional[str] = None) -> "PaperProject":
    """按对话 ID 定位审阅草稿；无对话 ID 时回退工作区根目录旧稿

    与 orchestrator._create_project 一致：对话草稿存储在
    <workspace>/.sage/papers/{conversation_id}/ 下，互不覆盖。
    """
    from sage.paper_project import PaperProject

    ws = _current_workspace()
    if conversation_id:
        papers_dir = ws / ".sage" / "papers" / str(conversation_id)
        return PaperProject(
            workspace=ws,
            meta_path=papers_dir / "paper_project.json",
            draft_path=papers_dir / "paper.md",
        )
    return PaperProject(ws)


class ExportDocxRequest(BaseModel):
    conversation_id: Optional[str] = Field(None, description="要导出的对话草稿 ID；缺省回退工作区旧稿")


@app.get("/api/review/full-text")
async def review_full_text(conversation_id: Optional[str] = None):
    """完整版论文 — 返回整篇论文的章节结构（含层级）与纯 markdown 正文

    供「成稿审阅」页面的「完整版」视图使用：一次取回全文，前端无需再拼接，
    也保证页面展示与 Word 导出用的是同一份内容（同一套过滤与归一化规则）。
    """
    project = _review_project(conversation_id)
    try:
        project.load()
    except Exception as e:
        logger.warning("完整版论文加载失败: %s", e)

    sections = project.full_text_sections()
    return {
        "conversation_id": conversation_id,
        "total_words": sum(s["word_count"] for s in sections),
        "section_count": len(sections),
        "sections": sections,
        "markdown": _full_text_markdown(sections),
    }


def _full_text_markdown(sections: list[dict]) -> str:
    """把章节列表拼为完整 markdown（章=##、节=###、小节=####）。

    与 read_draft() 的标题层级约定保持一致：论文章节统一从 `##` 起，
    使 Word 导出时章/节/小节分别落到 Word 的 1/2/3 级标题。
    """
    parts: list[str] = []
    # 按父子关系计算相对深度：章=1、节=2、小节=3…
    # 直接用 level 会把 4.1.1（小节）与 4.1（节）压成同一层级。
    depth_by_key = _section_depths(sections)
    for s in sections:
        title = str(s.get("title") or "").strip()
        content = str(s.get("content") or "").strip()
        if not content:
            continue
        depth = depth_by_key.get(s.get("key"), 1)
        hashes = "#" * min(depth + 1, 6)
        parts.append(f"{hashes} {title}\n\n{content}")
    return "\n\n".join(parts)


def _section_depths(sections: list[dict]) -> dict[str, int]:
    """按 parent 关系算出每个章节相对顶层的深度（顶层章=1，其下节=2…）。"""
    by_key = {s.get("key"): s for s in sections if s.get("key")}
    depths: dict[str, int] = {}

    def _depth(node: dict, seen: set) -> int:
        key = node.get("key")
        if key in depths:
            return depths[key]
        if key in seen:  # 防御性：避免环形 parent 引用导致死循环
            return 1
        seen.add(key)
        parent_key = node.get("parent")
        parent = by_key.get(parent_key) if parent_key else None
        if parent is not None and parent.get("key") != key:
            d = _depth(parent, seen) + 1
        else:
            d = 1
        depths[key] = d
        return d

    for s in sections:
        _depth(s, set())
    return depths


@app.post("/api/review/export-docx")
async def review_export_docx(req: ExportDocxRequest):
    """导出 Word — 把成稿审阅的全部有效章节按大纲顺序拼接后转 .docx

    与前端成稿审阅的归并规则保持一致：跳过 `_preamble` 与纯数字标题章节，
    其内容并入首个有效章节；导出内容 = 左侧所有完整章节正文，而非右侧单章。

    章节层级（章/节/小节）由 full_text_sections() 判定，与「完整版」视图
    渲染同一份内容，保证页面所见即导出所得。
    """
    import re as _re
    import tempfile

    from sage.paper_export import to_docx

    project = _review_project(req.conversation_id)
    try:
        project.load()
    except Exception as e:
        logger.warning("导出草稿加载失败: %s", e)

    # 完整版章节（含层级）——与「完整版」视图同源
    sections = project.full_text_sections()

    # 归并无意义章节：与前端 loadDraft 一致
    # _preamble（论文题目）单独成章放最前 —— 它的内容本身就是「# 论文题目」，
    # 若按原逻辑并入首个章节，导出会变成「摘要 → 论文题目 → 摘要正文」，
    # 与页面（题目在最前）不一致。
    useful: list[dict] = []
    carry = ""
    preamble = ""
    for s in sections:
        title = str(s.get("title") or "").strip()
        if s.get("key") == "_preamble":
            preamble = str(s.get("content") or "").strip()
            continue
        if _re.fullmatch(r"\d+", title):
            if s.get("content"):
                carry = (carry + "\n\n" if carry else "") + s["content"]
            continue
        useful.append(s)
    if carry and useful:
        useful[0]["content"] = carry + "\n\n" + (useful[0].get("content") or "")

    if not useful:
        raise HTTPException(status_code=404, detail="当前工作区还没有可导出的论文草稿")

    draft = _full_text_markdown(useful)
    if preamble:
        draft = f"{preamble}\n\n{draft}"

    # 文件名：优先取首章标题或成稿文件名，兜底「论文成稿」
    stem = Path(project._draft_path).stem
    fname = stem if stem and stem != "paper" else (useful[0].get("title") or "论文成稿")

    fd, tmp = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        # 先完整写出 .docx，再读为 bytes 返回，避免 FileResponse 在 finally 清理前尚未发送
        await asyncio.to_thread(to_docx, draft, tmp_path)
        data = await asyncio.to_thread(tmp_path.read_bytes)
        from fastapi.responses import Response

        # RFC 5987：filename* 用 UTF-8 百分号编码，支持中文文件名
        from urllib.parse import quote

        ascii_name = (fname or "export").encode("ascii", "ignore").decode() or "export"
        content_disposition = (
            f"attachment; filename=\"{ascii_name}.docx\"; "
            f"filename*=UTF-8''{quote(f'{fname}.docx')}"
        )
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": content_disposition},
        )
    finally:
        tmp_path.unlink(missing_ok=True)


class DetectAIRequest(BaseModel):
    text: str = Field(..., description="要检测 AI 痕迹的文本")


@app.post("/api/review/detect-ai")
async def review_detect_ai(req: DetectAIRequest):
    """降AI味 — 规则检测指定文本的 AI 生成痕迹，返回问题点清单

    仅做检测（不改写）；前端展示问题点供用户确认后，再调用改写接口。
    """
    from sage.tools.paper_ops import PaperOps
    from sage.config import get_config

    ops = PaperOps(workspace=_current_workspace())
    result = await ops.reduce_ai_pattern(req.text)
    return {
        "success": result.success,
        "issues": result.data.get("patterns", []),
        "output": result.output,
    }


class RewriteRequest(BaseModel):
    section_key: str = Field(..., description="章节 key（审阅章节树中的 key）")
    issues: list[str] = Field(default_factory=list, description="检测到的 AI 痕迹问题点")
    conversation_id: Optional[str] = None


@app.post("/api/review/rewrite")
async def review_rewrite(req: RewriteRequest):
    """降AI味 — 对指定章节做 LLM 深度改写（句式多样化、逻辑重写、术语具体化）

    锁定章节拒绝改写。改写结果写回章节并落盘 paper.md。
    """
    from sage.paper_project import PaperProject
    import asyncio as _asyncio

    ws = _current_workspace()
    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    if project.is_locked(req.section_key):
        raise HTTPException(status_code=409, detail="该章节已锁定，请先解锁再改写")

    section = next((s for s in project.outline if s.key == req.section_key), None)
    if section is None or not section.content.strip():
        raise HTTPException(status_code=404, detail=f"章节不存在或为空: {req.section_key}")

    agent, _ = _get_or_create_agent()
    issues_text = "\n".join(f"- {i}" for i in req.issues) if req.issues else "（由模型自行识别）"
    prompt = (
        "你是学术论文润色专家。请对给定章节做深度改写以去除 AI 生成痕迹，要求：\n"
        "1. 变换句式结构，避免机械排比与模板化开头\n"
        "2. 打散过长整句，控制句子长度变化\n"
        "3. 用更具体、学术化的表达替换空泛套话\n"
        "4. 保持原意、事实、引用编号与章节结构不变\n"
        "5. 只输出改写后的正文，不含标题、不解释\n\n"
        f"检测到的 AI 痕迹：\n{issues_text}\n\n"
        f"原文：\n{section.content}"
    )
    messages = [
        {"role": "system", "content": "你是严谨的学术论文润色专家，只输出改写结果。"},
        {"role": "user", "content": prompt},
    ]
    rewritten = await _asyncio.to_thread(
        lambda: agent.llm.chat(messages, temperature=0.4, max_tokens=min(agent.llm.max_tokens or 8192, 8192))
    )
    rewritten = (rewritten or "").strip()
    if not rewritten:
        raise HTTPException(status_code=502, detail="LLM 改写无返回，请重试")

    # 版本快照：改写前自动存档，便于回滚
    project.snapshot(f"改写 {req.section_key}")
    section.content = rewritten
    project.finalize()
    return {
        "success": True,
        "section_key": req.section_key,
        "content": rewritten,
        "word_count": len(rewritten),
    }


class DataFillRequest(BaseModel):
    section_key: str = Field(..., description="章节 key")
    placeholder_index: int = Field(..., ge=0, description="该章节内【数据】占位的序号（第几个）")
    value: str = Field(..., min_length=1, description="用户填写的真实数据/数值")
    conversation_id: Optional[str] = None


@app.post("/api/review/data-fill")
async def review_data_fill(req: DataFillRequest):
    """数据回填 — 将章节内某处【数据】占位直接替换为真实数据（纯字符串替换，不走 LLM）

    锁定章节拒绝回填。替换后写回章节并落盘。
    """
    from sage.paper_project import PaperProject
    from sage.paper_data import find_data_placeholders

    ws = _current_workspace()
    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    if project.is_locked(req.section_key):
        raise HTTPException(status_code=409, detail="该章节已锁定，请先解锁再填写数据")

    section = next((s for s in project.outline if s.key == req.section_key), None)
    if section is None or not section.content.strip():
        raise HTTPException(status_code=404, detail=f"章节不存在或为空: {req.section_key}")

    placeholders = list(find_data_placeholders(section.content))
    # req.placeholder_index 是节内第 N 处（1-based），转 0-based 下标
    if not (1 <= req.placeholder_index <= len(placeholders)):
        raise HTTPException(status_code=404, detail=f"章节内没有第 {req.placeholder_index} 处【数据】占位")
    idx0 = req.placeholder_index - 1

    # 数据回填：直接字符串替换第 idx0 个占位（节内第 req.placeholder_index 处），不再调用 LLM
    new_content, n_replaced = _replace_nth_data_placeholder(section.content, idx0, req.value)
    if n_replaced == 0:
        raise HTTPException(status_code=500, detail="未在原文中找到可替换的占位")

    # 版本快照：数据回填前自动存档，便于回滚
    project.snapshot(f"数据回填 {req.section_key}")
    section.content = new_content
    project.finalize()
    return {
        "success": True,
        "section_key": req.section_key,
        "content": section.content,
        "word_count": len(section.content),
    }


class ReviseRequest(BaseModel):
    section_key: str = Field(..., description="章节 key")
    content: str = Field(..., description="修订后的完整章节内容")
    conversation_id: Optional[str] = None


@app.post("/api/review/revise")
async def review_revise(req: ReviseRequest):
    """成稿审阅 — 用户直接修订章节内容（锁定章节拒绝）"""
    from sage.paper_project import PaperProject

    ws = _current_workspace()
    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    if project.is_locked(req.section_key):
        raise HTTPException(status_code=409, detail="该章节已锁定，请先解锁再修订")

    section = next((s for s in project.outline if s.key == req.section_key), None)
    if section is None:
        raise HTTPException(status_code=404, detail=f"章节不存在: {req.section_key}")
    # 版本快照：修订前自动存档，便于回滚
    project.snapshot(f"修订 {req.section_key}")
    section.content = req.content or ""
    project.finalize()
    return {"success": True, "section_key": req.section_key, "word_count": len(section.content)}


class LockRequest(BaseModel):
    section_key: str = Field(..., description="章节 key")
    locked: bool = Field(..., description="true=锁定，false=解锁")
    conversation_id: Optional[str] = None


@app.post("/api/review/lock")
async def review_lock(req: LockRequest):
    """成稿审阅 — 锁定/解锁章节（锁定后 AI 改写/数据回填/自动修订不再覆盖）"""
    from sage.paper_project import PaperProject

    ws = _current_workspace()
    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    if req.locked:
        ok = project.lock_section(req.section_key)
    else:
        ok = project.unlock_section(req.section_key)
    if not ok:
        raise HTTPException(status_code=404, detail=f"章节不存在: {req.section_key}")
    return {"success": True, "section_key": req.section_key, "locked": req.locked}


class VersionListRequest(BaseModel):
    conversation_id: Optional[str] = None


@app.get("/api/review/versions")
async def review_versions(conversation_id: Optional[str] = None):
    """版本历史 — 列出当前草稿的全部快照（新→旧），含原因/时间/字数）"""
    project = _review_project(conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    return {"success": True, "versions": project.list_snapshots()}


class VersionRestoreRequest(BaseModel):
    conversation_id: Optional[str] = None
    version_id: str = Field(..., description="要恢复的版本快照 id（文件名）")


@app.post("/api/review/versions/restore")
async def review_version_restore(req: VersionRestoreRequest):
    """版本恢复 — 用指定快照覆盖当前草稿并落盘"""
    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    ok = project.restore_snapshot(req.version_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"版本快照不存在或无效: {req.version_id}")
    return {"success": True, "version_id": req.version_id}


class CitationVerifyRequest(BaseModel):
    conversation_id: Optional[str] = None


@app.post("/api/review/verify-references")
async def review_verify_references(req: CitationVerifyRequest):
    """引用真实性硬校验 — 对当前草稿的参考文献逐条 CrossRef/维普/万方验证

    编造引用是学术写作最致命的失信点。此端点为确定性校验（不依赖 LLM），
    结果持久化到 paper_project.json，审阅页可随时重新验证。
    """
    from sage.citation_verify import verify_references

    project = _review_project(req.conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    report = await verify_references(project.read_draft(), workspace=project.workspace)
    project.citation_report = report.to_dict()
    project.save()
    return {"success": True, **report.to_dict()}


@app.get("/api/review/citation-report")
async def review_citation_report(conversation_id: Optional[str] = None):
    """读取最近一次引用验证报告（不重新联网验证）"""
    project = _review_project(conversation_id)
    if not project.load():
        raise HTTPException(status_code=404, detail="工作区没有可审阅的草稿")
    return {"success": True, "report": project.citation_report or None}


@app.get("/api/review/drafts")
async def review_drafts():
    """成稿审阅 — 列出工作区内所有有草稿的对话清单（草稿列表页）

    每条包含：conversation_id、对话标题、论文主题（首条 user 消息截断）、
    已写/目标字数、更新时间、成稿路径。供前端「草稿列表页」展示与跳转。
    """
    from sage.memory.store import get_store
    from sage.paper_project import PaperProject

    ws = _current_workspace()
    store = get_store()
    convs = {c["id"]: c for c in store.list_conversations(limit=10000)}
    papers_dir = ws / ".sage" / "papers"
    items = []
    if papers_dir.exists():
        for d in papers_dir.iterdir():
            if not d.is_dir():
                continue
            conv_id = d.name
            project = PaperProject(
                workspace=ws,
                meta_path=d / "paper_project.json",
                draft_path=d / "paper.md",
            )
            try:
                has = project.load()
            except Exception:
                has = False
            if not has or not project.outline:
                continue
            conv = convs.get(conv_id) or {}
            # 论文主题：该对话中第一条 user 消息（前 80 字）
            topic = ""
            for m in store.get_messages(conv_id, limit=200):
                if m.get("role") == "user" and (m.get("content") or "").strip():
                    topic = m["content"].strip().replace("\n", " ")[:80]
                    break
            items.append({
                "conversation_id": conv_id,
                "conversation_title": conv.get("title") or "（未命名对话）",
                "topic": topic,
                "total_words": project.draft_word_count(),
                "target_words": sum(s.target_words for s in project.outline),
                "updated_at": conv.get("updated_at"),
                "draft_path": str(d / "paper.md"),
            })
    items.sort(key=lambda x: x["updated_at"] or "", reverse=True)
    return {"drafts": items}


class FixVerticalMessagesRequest(BaseModel):
    conversation_id: Optional[str] = Field(None, description="要修复的对话 ID；缺省修复全部对话")
    dry_run: bool = False


@app.post("/api/review/fix-vertical-messages")
async def review_fix_vertical_messages(req: FixVerticalMessagesRequest):
    """修复历史消息竖排 — 对 assistant 消息应用竖排规范化并落库

    个别 LLM 会产出\"每 token 换行\"的畸形回复，导致历史记录逐词竖排。
    此端点遍历（指定或全部）对话的 assistant 消息，用 _normalize_vertical_text
    规整后写回。返回修复条数（dry_run=True 时不写库，仅报告将修复哪些）。

    不改变输入接口与其它逻辑，仅用于历史数据补救。
    """
    from sage.memory.store import get_store

    store = get_store()
    convs = store.list_conversations(limit=10000)
    targets = [c["id"] for c in convs] if not req.conversation_id else [req.conversation_id]

    fixed = 0
    repaired_list: list[dict] = []
    for cid in targets:
        for m in store.get_messages(cid, limit=100000):
            if m.get("role") != "assistant":
                continue
            raw = m.get("content") or ""
            norm = _normalize_vertical_text(raw)
            if norm != raw:
                repaired_list.append({"conversation_id": cid, "message_id": m.get("id"), "old_len": len(raw), "new_len": len(norm)})
                fixed += 1
                if not req.dry_run:
                    store.update_message_content(m["id"], norm)
    return {"success": True, "dry_run": req.dry_run, "conversations": len(targets), "fixed": fixed, "entries": repaired_list}


@app.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """删除对话及其所有消息"""
    from sage.memory.store import get_store

    store = get_store()
    store.delete_conversation(conversation_id)
    # 清理该对话隔离的草稿目录（.sage/papers/{conversation_id}/）
    try:
        drafts_dir = _current_workspace() / ".sage" / "papers" / str(conversation_id)
        if drafts_dir.exists():
            import shutil
            shutil.rmtree(drafts_dir, ignore_errors=True)
    except Exception as e:
        logger.warning("删除对话草稿目录失败: %s", e)
    # 清理 Agent 缓存
    if conversation_id in _agents:
        del _agents[conversation_id]
    return {"success": True, "id": conversation_id}


# ── 项目索引接口 ──

@app.post("/index")
async def index_project(req: IndexRequest):
    """索引项目代码库（用于 search_code 语义搜索）

    通过 asyncio.to_thread 在后台线程执行，避免阻塞事件循环。
    """
    from sage.context.index import ProjectIndex

    try:
        project_index = ProjectIndex(_current_workspace())
        stats = await asyncio.to_thread(project_index.index_project, force=req.force)
        return {"success": True, "stats": stats}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ── 记忆系统接口 ──

@app.get("/memory/stats")
async def memory_stats():
    """获取三层记忆系统统计"""
    from sage.memory.memory_orch import create_memory_orchestrator

    orch = create_memory_orchestrator()
    data = orch.stats()
    data["active_agents"] = len(_agents)
    return data


@app.get("/api/token-stats")
async def token_stats():
    """获取 Token 用量统计（供仪表盘展示）"""
    try:
        from sage.memory.store import get_store
        store = get_store()
        return store.get_token_stats()
    except Exception as e:
        return {
            "total_prompt": 0, "total_completion": 0,
            "total_tokens": 0, "total_calls": 0,
            "today_prompt": 0, "today_completion": 0,
            "today_tokens": 0, "today_calls": 0,
            "error": str(e),
        }


@app.get("/memory/summaries")
async def list_memory_summaries(limit: int = 10):
    """获取跨会话记忆摘要列表"""
    from sage.memory.memory_orch import create_memory_orchestrator

    orch = create_memory_orchestrator()
    summaries = orch.long_term.get_recent_summaries(limit=limit)
    return {"summaries": summaries, "count": len(summaries)}


@app.get("/memory/memories")
async def list_memories(limit: int = 20):
    """获取所有语义记忆（按重要性排序）"""
    from sage.memory.memory_orch import create_memory_orchestrator

    orch = create_memory_orchestrator()
    memories = orch.long_term.recall_important_memories(limit=limit)
    return {"memories": memories, "count": len(memories)}


@app.post("/memory/search")
async def search_memories(query: str = "", top_k: int = 5):
    """语义搜索记忆"""
    if not query:
        return {"results": [], "count": 0}
    from sage.memory.memory_orch import create_memory_orchestrator

    orch = create_memory_orchestrator()
    if orch.semantic:
        results = orch.semantic.search(query, top_k=top_k)
        return {"results": results, "count": len(results)}
    return {"results": [], "count": 0, "note": "语义记忆未启用"}


# ── 版本检查与更新接口 ──

@app.get("/api/agent/info")
async def get_agent_info():
    """获取当前 Agent 的基本信息"""
    return {
        "name": "Sage 论文写作智能体",
        "version": __version__,
        "description": "Sage 多智能体协作的学术论文写作辅助系统 — 主控+平等协作+整理汇报+多重验证。具备文献索引、文档解析、写作辅助、引用管理、外部检索、降AI味等完整能力。支持 SCI/SSCI/CSSCI/EI 多学科论文写作。",
        "capabilities": [
            "文献语义检索与索引",
            "PDF/Word/LaTeX 文档解析",
            "论文大纲生成与段落撰写",
            "学术化润色与逻辑检查",
            "参考文献提取与引用插入",
            "多格式引用（APA/MLA/GB-T7714/Vancouver/Chicago/IEEE）",
            "查重检测",
            "外部学术检索（Scholar/arXiv/CrossRef/Semantic Scholar）",
            "降AI味改写",
            "多智能体协作写作",
            "多轮对话上下文保持",
            "工具执行反思与自动修正",
            "技能（Skill）扩展系统",
        ],
        "tools_endpoint": "/api/tools",
        "skills_endpoint": "/api/skills",
    }


@app.get("/api/agents")
async def list_agents():
    """获取所有已定义的 Agent 角色列表（含专属技能信息 + 自定义标记）"""
    from sage.agents.loader import get_agent_loader

    loader = get_agent_loader()
    agents = loader.get_all_role_info()
    # 标记自定义智能体
    for agent in agents:
        agent["is_custom"] = loader.is_custom_agent(agent.get("role", ""))
    return {"agents": agents, "count": len(agents)}


@app.delete("/api/agents/{role}")
async def delete_agent(role: str):
    """删除自定义智能体（仅允许删除自定义的，不可删除内置）"""
    from sage.agents.loader import get_agent_loader

    loader = get_agent_loader()
    # 内置智能体不可删除
    if not loader.is_custom_agent(role):
        raise HTTPException(status_code=400, detail=f"内置智能体 '{role}' 不可删除")
    # 执行删除
    if loader.delete_custom_agent(role):
        return {"success": True, "message": f"自定义智能体 '{role}' 已删除"}
    raise HTTPException(status_code=404, detail=f"自定义智能体 '{role}' 不存在")


# ── 工作区管理 API ──


def _current_workspace() -> Path:
    """获取当前工作区路径"""
    from sage.config import get_config
    cfg = get_config()
    ws = cfg.workspace
    if ws is None or str(ws) == ".":
        ws = Path.cwd()
    return ws.resolve()


@app.get("/api/workspace")
async def get_workspace():
    """获取当前工作区路径和顶层文件列表"""
    ws = _current_workspace()
    return {
        "path": str(ws),
        "name": ws.name,
    }


@app.get("/api/workspace/tree")
async def get_workspace_tree(path: str = ""):
    """浏览目录树 — 返回指定目录下的一级内容

    Args:
        path: 要浏览的目录路径（绝对路径或相对当前工作区）。
              不传则返回当前工作区的内容。
              传 "roots" 返回磁盘根目录列表（Windows）。
    """
    import os

    if path == "roots" or not path:
        if not path:
            ws = _current_workspace()
            target = ws
        else:
            # Windows 磁盘根目录
            roots = []
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                drive = f"{letter}:\\"
                if os.path.exists(drive):
                    roots.append({"name": f"{letter}:", "path": drive, "type": "dir"})
            return {"path": "roots", "entries": roots}
    else:
        p = Path(path)
        if not p.is_absolute():
            p = _current_workspace() / p
        target = p.resolve()

    if not target.exists():
        raise HTTPException(status_code=404, detail=f"路径不存在: {target}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"不是目录: {target}")

    entries = []
    try:
        for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            # 跳过隐藏文件和常见忽略目录
            if item.name.startswith(".") and item.name not in (".env", ".gitignore"):
                continue
            if item.name in {"node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".git"}:
                continue
            try:
                stat = item.stat()
                entries.append({
                    "name": item.name,
                    "path": str(item),
                    "type": "dir" if item.is_dir() else "file",
                    "size": stat.st_size if item.is_file() else 0,
                    "ext": item.suffix.lower() if item.is_file() else "",
                })
            except (PermissionError, OSError):
                continue
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"无权限访问: {target}")

    return {"path": str(target), "entries": entries}


class WorkspaceSwitchRequest(BaseModel):
    path: str = Field(..., description="新的工作区路径")


@app.post("/api/workspace")
async def switch_workspace(req: WorkspaceSwitchRequest):
    """切换工作区到指定路径

    切换后会清除所有缓存的 Agent 实例，下次对话将使用新工作区。
    """
    from sage.config import get_config, reset_config
    import os

    target = Path(req.path).resolve()
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"路径不存在: {target}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"不是目录: {target}")

    # 更新配置中的 workspace
    cfg = get_config()
    cfg.workspace = target

    # 清除所有缓存的 Agent 实例（它们绑定的是旧 workspace）
    cleared = len(_agents)
    _agents.clear()

    return {
        "success": True,
        "path": str(target),
        "name": target.name,
        "cleared_agents": cleared,
    }


@app.get("/api/tools")
async def list_tools():
    """获取所有已注册工具的名称和描述"""
    from sage.tools.engine import ToolEngine
    from sage.config import get_config
    cfg = get_config()
    engine = ToolEngine(workspace=cfg.workspace)
    schemas = engine.get_schemas()
    tools = []
    for s in schemas:
        tools.append({
            "name": s.get("function", {}).get("name", ""),
            "description": s.get("function", {}).get("description", ""),
            "parameters": s.get("function", {}).get("parameters", {}),
        })
    return {"tools": tools, "count": len(tools)}


@app.get("/api/skills")
async def list_skills():
    """获取所有已安装技能的信息（含调用时机等丰富信息）"""
    try:
        from sage.skill_system import SkillLoader
        loader = SkillLoader()
        manifest = loader.generate_manifest()
        return manifest
    except Exception as e:
        return {"skills": [], "count": 0, "error": str(e)}


@app.get("/api/skills/remote-search")
async def search_remote_skills(q: str = "", limit: int = 10):
    """搜索远程技能库（内置 HTTP 客户端，不依赖 skillhub CLI）"""
    try:
        from sage.skill_hub_client import SkillHubClient
        client = SkillHubClient()
        results = await client.search(query=q, limit=limit)
        return {
            "query": q,
            "count": len(results),
            "skills": [r.to_dict() for r in results],
        }
    except Exception as e:
        return {"query": q, "count": 0, "skills": [], "error": str(e)}


@app.post("/api/skills/install")
async def install_skill_api(req: dict):
    """通过 API 安装技能到 .agent/skills/ 目录

    Body: {"name": "skill-slug", "force": false}
    """
    from sage.skill_hub_client import SkillHubClient
    from sage.skill_system import SkillLoader

    name = req.get("name", "").strip()
    force = bool(req.get("force", False))
    if not name:
        return {"success": False, "error": "缺少技能名称"}

    try:
        from sage.skill_system import get_skills_dir
        skills_dir = get_skills_dir()
        skills_dir.mkdir(parents=True, exist_ok=True)

        client = SkillHubClient()
        result = await client.download_and_install(
            slug=name,
            target_dir=skills_dir,
            force=force,
        )

        if not result.get("success"):
            return {"success": False, "error": result.get("error", "未知错误")}

        # 重新加载技能清单
        SkillLoader.reload()

        return {
            "success": True,
            "name": name,
            "path": result.get("path"),
            "skill_json": result.get("skill_json"),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/skills/manifest")
async def get_skills_manifest():
    """直接返回 manifest.json 文件内容（快速加载，无需重新扫描）"""
    from sage.skill_system import get_skills_dir
    manifest_path = get_skills_dir() / "manifest.json"
    if manifest_path.exists():
        try:
            import json
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    # fallback: 重新扫描
    from sage.skill_system import SkillLoader
    return SkillLoader().generate_manifest()


@app.get("/api/models")
async def list_models(
    provider: str = "",
    api_key: str = "",
    base_url: str = "",
):
    """获取供应商的真实模型列表

    直接调用供应商的 GET {base_url}/models 接口拉取真实模型清单。
    不提供内置回退——需要用户提供有效的 API Key 和 Base URL。
    """
    import httpx

    result = {
        "models": [],
        "source": "none",
        "error": None,
    }

    if not base_url:
        result["error"] = "请先配置 Base URL"
        return result

    if not api_key:
        result["error"] = "请先配置 API Key"
        return result

    try:
        models_url = base_url.rstrip("/") + "/models"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                models_url,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if resp.status_code == 200:
                data = resp.json()
                raw_models = data.get("data", data.get("models", []))
                if isinstance(raw_models, list) and raw_models:
                    result["models"] = [
                        {"id": m.get("id", m) if isinstance(m, dict) else str(m),
                         "name": m.get("id", m) if isinstance(m, dict) else str(m)}
                        for m in raw_models
                    ]
                    result["source"] = "api"
                else:
                    result["error"] = "API 返回的模型列表为空"
            else:
                result["error"] = f"API 请求失败 (HTTP {resp.status_code})"
    except Exception as e:
        result["error"] = f"连接失败: {str(e)}"

    return result


@app.get("/api/system/models-status")
async def system_models_status():
    """检测本地模型状态（Embedding + OCR）

    返回各模型的安装/下载状态：
    - embedding: sentence-transformers/all-MiniLM-L6-v2 是否已下载到 HuggingFace 缓存
    - ocr: rapidocr-onnxruntime 是否安装 + ONNX 模型是否可用
    - reranker: cross-encoder 是否已下载（可选，不影响核心功能）
    """
    status = {
        "embedding": {"name": "all-MiniLM-L6-v2", "status": "unknown", "detail": ""},
        "ocr": {"name": "RapidOCR (ONNX)", "status": "unknown", "detail": ""},
        "reranker": {"name": "cross-encoder/ms-marco-MiniLM-L-6-v2", "status": "unknown", "detail": ""},
    }

    # 1. Embedding 模型
    try:
        from sage.config import get_config
        cfg = get_config()
        model_name = cfg.llm_embedding_model
        status["embedding"]["name"] = model_name
        from sage.context.index import LocalEmbedder
        if LocalEmbedder._is_model_cached(model_name):
            status["embedding"]["status"] = "ready"
            status["embedding"]["detail"] = "已下载，可正常使用"
        else:
            status["embedding"]["status"] = "not_downloaded"
            status["embedding"]["detail"] = "未下载，首次索引时自动下载（约 80MB）"
    except ImportError:
        status["embedding"]["status"] = "missing"
        status["embedding"]["detail"] = "sentence-transformers 未安装"
    except Exception as e:
        status["embedding"]["status"] = "error"
        status["embedding"]["detail"] = f"检测失败: {e}"

    # 2. OCR 模型 (RapidOCR)
    try:
        from rapidocr_onnxruntime import RapidOCR
        # 尝试初始化（会加载 ONNX 模型）
        RapidOCR()
        status["ocr"]["status"] = "ready"
        status["ocr"]["detail"] = "已安装，扫描版 PDF 可自动 OCR"
    except ImportError:
        status["ocr"]["status"] = "missing"
        status["ocr"]["detail"] = "rapidocr-onnxruntime 未安装，扫描版 PDF 无法 OCR"
    except Exception as e:
        # 可能是 ONNX Runtime 缺失或模型文件损坏
        err_msg = str(e)[:120]
        status["ocr"]["status"] = "error"
        status["ocr"]["detail"] = f"已安装但加载失败: {err_msg}"

    # 3. Reranker 模型（cross-encoder，可选）
    try:
        from sage.config import get_config
        model_name = "cross-encoder/ms-marco-MiniLM-L-6-v2"
        status["reranker"]["name"] = model_name
        from huggingface_hub import try_to_load_from_cache
        if try_to_load_from_cache(model_name, "config.json") is not None:
            status["reranker"]["status"] = "ready"
            status["reranker"]["detail"] = "已下载，检索结果自动重排"
        else:
            status["reranker"]["status"] = "not_downloaded"
            status["reranker"]["detail"] = "未下载，首次检索时自动下载（约 80MB）"
    except ImportError:
        status["reranker"]["status"] = "missing"
        status["reranker"]["detail"] = "huggingface_hub 未安装"
    except Exception as e:
        status["reranker"]["status"] = "error"
        status["reranker"]["detail"] = f"检测失败: {e}"

    return {"models": status}


class DownloadModelRequest(BaseModel):
    model_type: str = Field("reranker", description="要下载的模型类型: embedding/ocr/reranker")
    retry_mode: str = Field("resume", description="重试模式: resume=断点续传(默认), restart=清理缓存后重新下载")


def _clear_hf_model_cache(model_name: str) -> tuple[bool, str]:
    """清理指定模型的 HuggingFace 缓存目录。

    用于"重新下载"场景：当缓存可能损坏时，先清掉再从头下载。
    Returns:
        (success, message)
    """
    import shutil
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        cache_dir = Path(HF_HUB_CACHE) if HF_HUB_CACHE else Path.home() / ".cache" / "huggingface" / "hub"
    except Exception:
        cache_dir = Path.home() / ".cache" / "huggingface" / "hub"

    repo_cache = cache_dir / f"models--{model_name.replace('/', '--')}"
    if not repo_cache.exists():
        return True, "缓存目录不存在，无需清理"
    try:
        shutil.rmtree(repo_cache)
        return True, f"已清理缓存: {repo_cache.name}"
    except Exception as e:
        return False, f"清理缓存失败: {e}"


# HF 模型配置：model_type → (model_name, display_name)
_HF_MODELS = {
    "reranker": ("cross-encoder/ms-marco-MiniLM-L-6-v2", "Reranker 重排模型"),
    "embedding": ("sentence-transformers/all-MiniLM-L6-v2", "Embedding 向量模型"),
}


def _stream_download_hf_model(model_type: str, retry_mode: str = "resume"):
    """流式下载 HuggingFace 模型（embedding/reranker），生成 SSE 进度事件。

    使用 huggingface_hub + 国内镜像（hf-mirror.com），独立于模型加载逻辑，
    不修改原有加载流程。下载完成后模型进入 HF 缓存，后续加载直接命中缓存。

    Args:
        model_type: "embedding" 或 "reranker"
        retry_mode: "resume"=断点续传(默认); "restart"=先清缓存再重新下载
    """
    import os as _os
    # 优先使用已设置的 HF_ENDPOINT，否则走国内镜像（与 CrossEncoderReranker 保持一致）
    if not _os.environ.get("HF_ENDPOINT"):
        _os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
    _os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "0")
    _os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")

    model_name, display_name = _HF_MODELS.get(model_type, (None, None))
    if not model_name:
        yield f"data: {json.dumps({'status': 'error', 'percent': 0, 'message': f'不支持的模型类型: {model_type}'}, ensure_ascii=False)}\n\n"
        return

    def emit(status: str, percent: int = 0, message: str = ""):
        return f"data: {json.dumps({'status': status, 'percent': percent, 'message': message}, ensure_ascii=False)}\n\n"

    # 重新下载模式：先清理缓存
    if retry_mode == "restart":
        yield emit("info", 0, "正在清理旧缓存...")
        ok, msg = _clear_hf_model_cache(model_name)
        if not ok:
            yield emit("error", 0, f"无法清理缓存: {msg}")
            return
        yield emit("info", 0, f"缓存已清理，开始重新下载")

    yield emit("info", 0, "正在获取文件列表...")

    try:
        from huggingface_hub import list_repo_files, hf_hub_download
        import httpx
        import tempfile
        import shutil
        from huggingface_hub.constants import HF_HUB_CACHE

        all_files = list_repo_files(model_name)
    except Exception as e:
        yield emit("error", 0, f"获取文件列表失败: {e}")
        return

    # 排除不必要的大文件（与 LocalEmbedder._download_model_streaming 策略一致）
    skip_extensions = {".bin", ".h5", ".msgpack", ".pt", ".pth", ".ckpt", ".onnx"}
    download_files = [f for f in all_files if Path(f).suffix.lower() not in skip_extensions]
    if not download_files:
        yield emit("error", 0, "未找到可下载的模型文件")
        return

    # 估算总大小
    total_bytes = 0
    file_sizes: dict[str, int] = {}
    base_url = _os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")
    try:
        with httpx.Client(timeout=10, follow_redirects=True) as client:
            for fname in download_files:
                try:
                    url = f"{base_url}/{model_name}/resolve/main/{fname}"
                    head_resp = client.head(url)
                    if head_resp.status_code == 200:
                        size = int(head_resp.headers.get("content-length", 0))
                        file_sizes[fname] = size
                        total_bytes += size
                except Exception:
                    pass
    except Exception:
        pass

    if total_bytes == 0:
        total_bytes = 90 * 1024 * 1024  # 约 90MB
    total_mb = total_bytes / (1024 * 1024)
    yield emit("info", 0, f"开始下载（共 {total_mb:.0f}MB）...")

    # 缓存目录
    try:
        cache_dir = Path(HF_HUB_CACHE) if HF_HUB_CACHE else Path.home() / ".cache" / "huggingface" / "hub"
    except Exception:
        cache_dir = Path.home() / ".cache" / "huggingface" / "hub"
    repo_cache = cache_dir / f"models--{model_name.replace('/', '--')}" / "snapshots"
    repo_cache.mkdir(parents=True, exist_ok=True)

    downloaded_bytes = 0
    for fname in download_files:
        fsize = file_sizes.get(fname, 0)
        is_large = fsize > 1 * 1024 * 1024
        try:
            if is_large:
                url = f"{base_url}/{model_name}/resolve/main/{fname}"
                with tempfile.NamedTemporaryFile(delete=False, suffix=Path(fname).suffix) as tmp:
                    tmp_path = tmp.name
                try:
                    with httpx.Client(timeout=120, follow_redirects=True) as client:
                        with client.stream("GET", url) as resp:
                            resp.raise_for_status()
                            with open(tmp_path, "wb") as f:
                                for chunk in resp.iter_bytes(1024 * 1024):
                                    f.write(chunk)
                                    downloaded_bytes += len(chunk)
                                    if total_bytes > 0:
                                        pct = min(int(downloaded_bytes * 100 / total_bytes), 95)
                                        dl_mb = downloaded_bytes / (1024 * 1024)
                                        yield emit("progress", pct, f"下载中 {dl_mb:.1f}/{total_mb:.1f}MB ({pct}%)")
                    dest = repo_cache / fname
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(tmp_path, str(dest))
                except Exception:
                    try:
                        Path(tmp_path).unlink(missing_ok=True)
                    except Exception:
                        pass
                    # 回退到 hf_hub_download
                    yield emit("info", min(int(downloaded_bytes * 100 / total_bytes), 95), f"切换下载方式: {Path(fname).name}")
                    hf_hub_download(model_name, fname, resume_download=True)
                    if fsize > 0:
                        downloaded_bytes += fsize
            else:
                hf_hub_download(model_name, fname, resume_download=True)
                if fsize > 0:
                    downloaded_bytes += fsize
        except Exception as e:
            # 单个文件失败不中断，继续下一个
            yield emit("info", min(int(downloaded_bytes * 100 / max(total_bytes, 1)), 95), f"文件 {fname} 跳过: {e}")

    yield emit("progress", 100, "下载完成，验证中...")
    # 最终校验：config.json 是否可从缓存读取
    try:
        from huggingface_hub import try_to_load_from_cache
        if try_to_load_from_cache(model_name, "config.json") is not None:
            yield emit("done", 100, f"{display_name}下载完成")
        else:
            yield emit("done", 100, "下载已完成，但缓存校验未通过，可能需要重启应用")
    except Exception:
        yield emit("done", 100, f"{display_name}下载完成")


def _stream_install_pip_package(package_name: str, display_name: str, retry_mode: str = "resume"):
    """通过 pip 安装 Python 包（如 rapidocr-onnxruntime），生成 SSE 进度事件。

    使用当前 Python 解释器的 pip，以 --progress-stream 方式输出进度。
    安装完成后包立即可用，无需重启应用。

    Args:
        package_name: pip 包名（如 "rapidocr-onnxruntime"）
        display_name: 显示名称（如 "OCR 文字识别"）
        retry_mode: "resume"=直接安装(默认); "restart"=先卸载再安装
    """
    import subprocess
    import sys as _sys

    def emit(status: str, percent: int = 0, message: str = ""):
        return f"data: {json.dumps({'status': status, 'percent': percent, 'message': message}, ensure_ascii=False)}\n\n"

    # 重新安装模式：先卸载
    if retry_mode == "restart":
        yield emit("info", 0, f"正在卸载旧版本 {package_name}...")
        try:
            subprocess.run(
                [_sys.executable, "-m", "pip", "uninstall", "-y", package_name],
                capture_output=True, timeout=60,
            )
            yield emit("info", 0, "卸载完成，开始重新安装")
        except Exception as e:
            yield emit("info", 0, f"卸载跳过: {e}")

    yield emit("info", 0, f"正在安装 {display_name} ({package_name})...")

    try:
        proc = subprocess.Popen(
            [_sys.executable, "-m", "pip", "install", package_name, "--progress-bar=on"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        # pip 没有精确的进度百分比，用行读取模拟进度
        lines_processed = 0
        for line in proc.stdout:
            lines_processed += 1
            line = line.strip()
            if line:
                # 模拟进度：前 90% 逐步增长，留 10% 给完成
                pct = min(90, lines_processed * 3)
                yield emit("progress", pct, line[:120])

        proc.wait()
        if proc.returncode == 0:
            yield emit("progress", 95, "安装完成，验证中...")
            # 验证安装：pip 包名 → import 名映射
            _IMPORT_NAMES = {
                "rapidocr-onnxruntime": "rapidocr_onnxruntime",
            }
            import_name = _IMPORT_NAMES.get(package_name, package_name.replace('-', '_'))
            try:
                result = subprocess.run(
                    [_sys.executable, "-c", f"import {import_name}; print('OK')"],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0:
                    yield emit("done", 100, f"{display_name}安装完成")
                else:
                    yield emit("done", 100, f"{display_name}安装完成，但验证未通过，可能需要重启应用")
            except Exception:
                yield emit("done", 100, f"{display_name}安装完成")
        else:
            yield emit("error", 0, f"安装失败 (exit code {proc.returncode})，请检查网络或手动执行 pip install {package_name}")
    except Exception as e:
        yield emit("error", 0, f"安装异常: {e}")


@app.post("/api/system/download-model")
async def download_model(req: DownloadModelRequest):
    """触发本地模型下载（SSE 流式返回进度）

    支持 embedding/ocr/reranker 三种本地模型：
    - embedding: HuggingFace 模型（sentence-transformers/all-MiniLM-L6-v2）
    - reranker: HuggingFace 模型（cross-encoder/ms-marco-MiniLM-L-6-v2）
    - ocr: pip 包（rapidocr-onnxruntime）

    retry_mode:
      - "resume" (默认): 断点续传/直接安装
      - "restart": 先清理缓存/卸载再重新下载安装
    """
    if req.model_type in ("embedding", "reranker"):
        return StreamingResponse(
            _stream_download_hf_model(model_type=req.model_type, retry_mode=req.retry_mode),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    elif req.model_type == "ocr":
        return StreamingResponse(
            _stream_install_pip_package("rapidocr-onnxruntime", "OCR 文字识别", retry_mode=req.retry_mode),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── 用户配置持久化接口 ──

def _get_data_dir() -> Path:
    """获取用户数据目录

    优先级（与 sage.config._get_data_dir 保持一致）：
    1. 环境变量 SAGE_DATA_DIR（Electron main.cjs 设置）
    2. PyInstaller frozen 模式 → %LOCALAPPDATA%/Sage
    3. 开发模式 → 当前工作目录
    """
    import os as _os
    import sys as _sys
    env_dir = _os.environ.get("SAGE_DATA_DIR", "")
    if env_dir:
        return Path(env_dir)
    if getattr(_sys, "frozen", False):
        local_appdata = _os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            return Path(local_appdata) / "Sage"
    return Path.cwd()


_USER_SETTINGS_FILE = _get_data_dir() / "data" / "settings.json"


def _load_user_settings() -> dict:
    """从磁盘加载用户配置"""
    try:
        if _USER_SETTINGS_FILE.exists():
            return json.loads(_USER_SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("加载 settings.json 失败: %s", e)
    return {}


_DOTENV_KEY_MAP = {
    "LLM_CHAT_API_KEY": ("apiKeys", "provider"),
    "LLM_CHAT_BASE_URL": ("baseUrl",),
    "LLM_CHAT_MODEL": ("model",),
    "LLM_CHAT_TEMPERATURE": ("temperature",),
    "LLM_CHAT_MAX_TOKENS": ("maxTokens",),
    "LLM_CHAT_MAX_TOOL_ROUNDS": ("maxToolRounds",),
    "TAVILY_API_KEY": ("tavilyApiKey",),
}


def _save_to_dotenv(data: dict) -> None:
    """将前端用户配置写入 .env 文件，确保后端始终使用前端配置

    原子写入：先写临时文件再 os.replace，崩溃/并发中断不会留下半截 .env。
    写失败抛异常由上层转成 500 返回，不再静默吞掉。
    """
    with _ENV_WRITE_LOCK:
        dotenv_path = _get_data_dir() / ".env"
        if not dotenv_path.exists():
            # 打包后首次运行通常没有 .env，自动创建空文件
            dotenv_path.parent.mkdir(parents=True, exist_ok=True)
            dotenv_path.touch()

        # 从 data 中提取值，映射为 .env 变量
        env_values: dict[str, str] = {}
        for env_key, keys in _DOTENV_KEY_MAP.items():
            if env_key == "LLM_CHAT_API_KEY":
                # apiKeys 是 { provider: key } 字典，需要知道当前 provider
                api_keys = data.get("apiKeys") or {}
                provider = data.get("provider", "deepseek")
                value = api_keys.get(provider, "")
            else:
                # 其他字段直接取
                value = data.get(keys[0])
            if value is not None and value != "":
                env_values[env_key] = str(value)

        if not env_values:
            return

        # 读取当前 .env，逐行替换
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
        new_lines: list[str] = []
        updated_keys = set()
        for line in lines:
            stripped = line.strip()
            # 跳过注释，但保留
            if stripped.startswith("#") or "=" not in stripped:
                new_lines.append(line)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in env_values:
                new_lines.append(f"{key}={env_values[key]}")
                updated_keys.add(key)
            else:
                new_lines.append(line)

        # 追加尚未在 .env 中的新变量
        for key, value in env_values.items():
            if key not in updated_keys:
                new_lines.append(f"{key}={value}")

        # 原子替换：临时文件 + os.replace，避免写入中断损坏 .env
        tmp_path = dotenv_path.with_name(".env.tmp")
        tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.replace(tmp_path, dotenv_path)
        # 日志脱敏：API Key 只显示前后各 4 位
        masked = {
            k: (v[:4] + "..." + v[-4:] if len(v) > 12 else "***")
            for k, v in env_values.items()
        }
        logger.info(".env 已更新: %s", masked)


def _save_user_settings(data: dict) -> None:
    """将用户配置写入磁盘，同时写入 .env 并重载配置

    settings.json 写入失败仅告警（.env 是权威来源）；
    .env 写入失败向上抛异常，由接口返回 500。
    """
    # 1) 写入 data/settings.json（保持向前兼容）
    try:
        _USER_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _USER_SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("保存 settings.json 失败: %s", e)

    # 2) 写入 .env 并重载配置（失败向上传播）
    _save_to_dotenv(data)
    reset_config()
    # 触发一次 get_config() 让新配置生效并打印
    cfg = get_config()
    masked_key = cfg.llm_chat_api_key[:8] + "..." + cfg.llm_chat_api_key[-4:] if len(cfg.llm_chat_api_key) > 12 else "***"
    logger.info("配置已重载: model=%s, base_url=%s, api_key=%s", cfg.llm_chat_model, cfg.llm_chat_base_url, masked_key)

    # 3) 清空已缓存的 AgentLoop 实例
    # 已缓存的 Agent 在创建时就持有了旧 LLMClient（用旧 config 初始化），
    # 仅 reset_config 不会更新它们的 api_key。清空后下次对话会用新配置重建 AgentLoop。
    # 注意：_conv_busy 不清空，正在处理的会话由请求自身的 finally 负责释放。
    cleared = len(_agents)
    _agents.clear()
    _agent_last_used.clear()
    if cleared:
        logger.info("已清空 %d 个缓存的 Agent 实例，下次对话将使用新配置", cleared)


@app.get("/api/user-settings")
async def get_user_settings():
    """获取持久化的用户配置（provider / apiKeys / model / baseUrl / temperature /
    maxTokens / maxToolRounds）"""
    return _load_user_settings()


class UserSettingsPayload(BaseModel):
    provider: str | None = None
    apiKeys: dict | None = None
    model: str | None = None
    baseUrl: str | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    maxToolRounds: int | None = None
    tavilyApiKey: str | None = None


@app.post("/api/user-settings")
async def save_user_settings(payload: UserSettingsPayload):
    """保存用户配置到磁盘，与 localStorage 双写保证多端一致"""
    current = _load_user_settings()
    # 仅更新传入的非 None 字段
    update = payload.model_dump(exclude_none=True)
    current.update(update)
    try:
        _save_user_settings(current)
    except Exception as e:
        logger.error("保存用户配置失败: %s", e)
        raise HTTPException(status_code=500, detail=f"配置保存失败: {e}")
    return {"success": True}


@app.get("/api/version/check")
async def version_check():
    """检查最新版本（优先 GitHub Releases，回退 PyPI）

    国内访问 api.github.com 经常失败，因此采用多镜像回退机制：
    1. 优先尝试 api.github.com（VPN 或可直连环境）
    2. 失败时通过 gh-proxy.com 等镜像代理 api.github.com
    3. 镜像也失败时通过 kkgithub.com 解析 releases.atom + expanded_assets
    4. 最后回退到 PyPI

    带 1 小时缓存，避免短时间内重复请求触发 GitHub API 速率限制（60次/小时）。

    下载 URL 始终包装为 mirror.ghproxy.com 代理，确保国内无需 VPN 即可下载。
    """
    import httpx
    import time as _time

    global _version_cache
    current = __version__

    # ── 缓存检查（成功结果 1 小时；速率限制 5 分钟；普通失败不缓存）──
    now = _time.time()
    if _version_cache is not None:
        age = now - _version_cache["ts"]
        ttl = _version_cache.get("ttl", 3600)
        if age < ttl and _version_cache.get("current") == current:
            return _version_cache["data"]

    result = {
        "current": current,
        "latest": current,
        "changelog": "",
        "has_update": False,
        "release_url": "",
        "download_url": "",
        "source": "none",
    }

    rate_limited = False       # 是否命中 GitHub API 速率限制
    rate_reset_at: float = 0   # 速率限制重置时间（Unix timestamp）

    # ── 第 0 步：优先使用 GitCode API（国内可用，需 token）──
    gc_data = _fetch_gitcode_latest_release()
    if gc_data:
        tag = gc_data.get("tag_name", "").lstrip("v")
        changelog_body = gc_data.get("body", "") or ""
        # GitCode API 不返回 html_url，用 tag 拼一个指向具体版本的地址
        html_url = (
            gc_data.get("html_url")
            or f"https://gitcode.com/{GITCODE_OWNER}/{GITCODE_REPO}/releases/tag/{gc_data.get('tag_name', '')}"
        )
        # 查找 Windows 安装包资源
        download_url = ""
        file_name = ""
        asset = _pick_gitcode_asset(gc_data.get("assets", []))
        if asset:
            file_name = asset.get("name", "")
            download_url = _build_gitcode_download_url(asset)

        if tag:
            result["latest"] = tag
            result["changelog"] = changelog_body[:4096]
            result["release_url"] = html_url
            result["download_url"] = download_url
            result["has_update"] = _compare_versions(tag, current) > 0
            result["source"] = "gitcode"
            # gitcode 成功则跳过后续 GitHub 回退逻辑
            if result["has_update"] and result["latest"] != current:
                commits_changelog = await asyncio.to_thread(
                    _fetch_commits_between_versions, current, result["latest"]
                )
                if commits_changelog:
                    result["changelog"] = commits_changelog
            _version_cache = {"ts": now, "data": result, "current": current, "ttl": 3600}
            return result

    # ── 第 1 步：直连 GitHub API ──
    gh_api_ok = False
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            gh_resp = client.get(
                f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                headers={
                    "User-Agent": "Sage-Updater",
                    "Accept": "application/vnd.github.v3+json",
                },
            )
            gh_resp.raise_for_status()
            gh_data = gh_resp.json()
            tag = gh_data.get("tag_name", "").lstrip("v")
            changelog_body = gh_data.get("body", "") or ""
            html_url = gh_data.get("html_url", "")

            # 查找 Windows 安装包资源
            download_url = ""
            for asset in gh_data.get("assets", []):
                name = asset.get("name", "")
                if name.endswith(".exe") and ("Setup" in name or "setup" in name or "install" in name or "Installer" in name):
                    download_url = asset.get("browser_download_url", "")
                    break
            if not download_url:
                for asset in gh_data.get("assets", []):
                    if asset.get("name", "").endswith(".exe"):
                        download_url = asset.get("browser_download_url", "")
                        break

            if tag:
                result["latest"] = tag
                result["changelog"] = changelog_body[:4096]
                result["release_url"] = html_url
                result["download_url"] = _wrap_ghproxy(download_url)
                result["has_update"] = _compare_versions(tag, current) > 0
                result["source"] = "github"
                gh_api_ok = True
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 403:
            # 检查是否是速率限制
            remaining = e.response.headers.get("x-ratelimit-remaining", "")
            reset_at = e.response.headers.get("x-ratelimit-reset", "")
            if remaining == "0" or "rate limit" in (e.response.text or "").lower():
                rate_limited = True
                if reset_at:
                    try:
                        rate_reset_at = float(reset_at)
                    except ValueError:
                        pass
    except Exception:
        pass

    # ── 第 2 步：国内镜像代理 api.github.com ──
    if not gh_api_ok and not rate_limited:
        proxied_data = _fetch_latest_release_via_ghproxy_api()
        if proxied_data:
            tag = proxied_data.get("tag_name", "").lstrip("v")
            changelog_body = proxied_data.get("body", "") or ""
            html_url = proxied_data.get("html_url", "")
            download_url = ""
            for asset in proxied_data.get("assets", []):
                name = asset.get("name", "")
                if name.endswith(".exe") and ("Setup" in name or "setup" in name or "install" in name or "Installer" in name or "Windows" in name):
                    download_url = asset.get("browser_download_url", "")
                    break
            if not download_url:
                for asset in proxied_data.get("assets", []):
                    if asset.get("name", "").endswith(".exe"):
                        download_url = asset.get("browser_download_url", "")
                        break

            if tag:
                result["latest"] = tag
                result["changelog"] = changelog_body[:4096]
                result["release_url"] = html_url
                result["download_url"] = _wrap_ghproxy(download_url)
                result["has_update"] = _compare_versions(tag, current) > 0
                result["source"] = "github-mirror"
                gh_api_ok = True

    # ── 第 3 步：Atom Feed 解析（绕过 API 速率限制）──
    if not gh_api_ok:
        atom_info = _fetch_latest_release_via_atom()
        if atom_info and atom_info.get("tag"):
            tag = atom_info["tag"]
            release_url = atom_info.get("release_url", "") or f"https://github.com/{GITHUB_REPO}/releases/tag/v{tag}"
            asset_url = _fetch_asset_url_via_mirror(tag)

            result["latest"] = tag
            result["release_url"] = release_url
            result["download_url"] = _wrap_ghproxy(asset_url) if asset_url else ""
            result["has_update"] = _compare_versions(tag, current) > 0
            result["source"] = "github-mirror"
            gh_api_ok = True

    # ── 第 4 步：回退 PyPI ──
    if result["source"] == "none":
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                py_resp = client.get(
                    "https://pypi.org/pypi/sage-paper/json",
                    headers={"User-Agent": "Sage-Updater"},
                )
                py_resp.raise_for_status()
                data = py_resp.json()
                latest = data.get("info", {}).get("version", current)
                release_url = data.get("info", {}).get("release_url", "")

                result["latest"] = latest
                result["release_url"] = release_url
                result["has_update"] = _compare_versions(latest, current) > 0
                result["source"] = "pypi"

                if result["has_update"]:
                    result["changelog"] = f"PyPI 新版本 {latest} 已发布，请使用 pip install --upgrade sage-paper 更新。"
        except Exception as e:
            result["error"] = f"检查更新失败: {str(e)}"

    # ── 速率限制提示 ──
    if rate_limited and result["source"] == "none":
        wait_minutes = "几"
        if rate_reset_at > 0:
            wait_seconds = max(0, int(rate_reset_at - now))
            wait_minutes = str(max(1, wait_seconds // 60))
        result["error"] = (
            f"GitHub API 速率限制（每小时 60 次），请等待约 {wait_minutes} 分钟后重试。\n"
            f"您也可以直接访问 {f'https://github.com/{GITHUB_REPO}/releases'} 手动下载。"
        )
        # 速率限制场景：缓存 5 分钟，避免用户疯狂重试触发更多限制
        _version_cache = {"ts": now, "data": result, "current": current, "ttl": 300}
        return result

    # ── 有新版本时：用版本间的 commit 列表覆盖 changelog ──
    # 调用 GitHub Compare API 获取 v{current}...v{latest} 之间的所有 commit message，
    # 比手动填写的 Release body 更准确、更及时。获取失败时保留原 Release body。
    if result["has_update"] and result["latest"] != current:
        commits_changelog = await asyncio.to_thread(
            _fetch_commits_between_versions, current, result["latest"]
        )
        if commits_changelog:
            result["changelog"] = commits_changelog

    # 成功时写缓存（1 小时）；普通失败（source='none'）不缓存，允许用户立即重试
    if result["source"] != "none":
        _version_cache = {"ts": now, "data": result, "current": current, "ttl": 3600}
    else:
        _version_cache = None
    return result


@app.post("/api/version/download")
async def version_download():
    """下载最新版本的安装包到下载目录，返回本地文件路径（SSE 流式进度）

    流程：
    1. 获取最新 release 信息（优先 api.github.com，失败时使用 kkgithub.com 镜像）
    2. 下载 URL 包装为 mirror.ghproxy.com 代理，确保国内可下载
    3. 支持断点续传与失败重试，镜像失败时自动切换备用镜像
    """
    import asyncio
    import httpx

    async def download_stream():
        import time
        release_url = ""
        tag = ""
        download_url = ""
        file_name = ""

        try:
            # ── 优先使用 GitCode（国内直连，下载源已切到 gitcode）──
            # 关键：GitCode 一旦拿到可用下载地址就直接采用，不再访问 GitHub API。
            # 否则 GitHub 若恰好能连通，会把 download_url 覆盖回 GitHub 地址，
            # 下载源名义上换了、实际仍从 GitHub 走 —— 这正是"改成 gitcode 后
            # 仍报 GitHub 网络错误"的根因。
            gc_data = await asyncio.to_thread(_fetch_gitcode_latest_release)
            if gc_data:
                gc_tag = gc_data.get("tag_name", "")
                tag = gc_tag.lstrip("v")
                # GitCode API 不返回 html_url，用 tag 拼一个指向具体版本的地址
                release_url = (
                    gc_data.get("html_url")
                    or f"https://gitcode.com/{GITCODE_OWNER}/{GITCODE_REPO}/releases/tag/{gc_tag}"
                )
                asset = _pick_gitcode_asset(gc_data.get("assets", []))
                if asset:
                    file_name = asset.get("name", "")
                    download_url = _build_gitcode_download_url(asset)

            # GitCode 没拿到下载地址 → 回退到 GitHub API 链路
            if not download_url:
                gh_api_ok = False
                try:
                    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                        gh_resp = await client.get(
                            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                            headers={
                                "User-Agent": "Sage-Updater",
                                "Accept": "application/vnd.github.v3+json",
                            },
                        )
                        if gh_resp.status_code == 200:
                            gh_data = gh_resp.json()
                            tag = gh_data.get("tag_name", "").lstrip("v")
                            release_url = gh_data.get("html_url", "")
                            for asset in gh_data.get("assets", []):
                                name = asset.get("name", "")
                                if name.endswith(".exe"):
                                    download_url = asset.get("browser_download_url", "")
                                    file_name = name
                                    break
                            if download_url:
                                gh_api_ok = True
                except Exception:
                    pass

                # 直连失败 → 优先用国内镜像代理 api.github.com（与 version_check 一致）
                if not gh_api_ok:
                    proxied_data = await asyncio.to_thread(_fetch_latest_release_via_ghproxy_api)
                    if proxied_data:
                        tag = proxied_data.get("tag_name", "").lstrip("v")
                        release_url = proxied_data.get("html_url", "") or release_url
                        for asset in proxied_data.get("assets", []):
                            name = asset.get("name", "")
                            if name.endswith(".exe"):
                                download_url = asset.get("browser_download_url", "")
                                file_name = name
                                break
                        if download_url:
                            gh_api_ok = True

                # 镜像代理也失败 → 使用 atom feed 解析版本号 + 资源 URL
                if not gh_api_ok:
                    # 同步函数包装为异步执行
                    atom_info = await asyncio.to_thread(_fetch_latest_release_via_atom)
                    if atom_info and atom_info.get("tag"):
                        tag = atom_info["tag"]
                        release_url = atom_info.get("release_url", "") or f"https://github.com/{GITHUB_REPO}/releases/tag/v{tag}"
                        asset_url = await asyncio.to_thread(_fetch_asset_url_via_mirror, tag)
                        if asset_url:
                            download_url = asset_url
                            file_name = asset_url.rsplit("/", 1)[-1] if asset_url else ""

            if not download_url:
                msg = "未找到可用安装包"
                if release_url:
                    msg += f"，请手动下载: {release_url}"
                yield f"data: {json.dumps({'status': 'error', 'message': msg, 'release_url': release_url}, ensure_ascii=False)}\n\n"
                return

            # GitHub 源的地址需包装成国内加速镜像；GitCode 源本身在国内可直连，保持原样
            mirrored_download_url = _wrap_ghproxy(download_url)
            if not file_name:
                file_name = download_url.rsplit("/", 1)[-1]

            download_dir = _resolve_download_dir()
            if download_dir is None:
                yield f"data: {json.dumps({'status': 'error', 'message': '找不到可写入的下载目录，请检查系统权限设置'}, ensure_ascii=False)}\n\n"
                return
            dest = download_dir / file_name

            total_size = 0
            # 先获取文件大小并检查已下载多少
            try:
                async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                    head_resp = await client.head(mirrored_download_url, headers={"User-Agent": "Sage-Updater"})
                    if head_resp.status_code == 200:
                        total_size = int(head_resp.headers.get("Content-Length", 0))
            except Exception:
                pass

            existing_size = dest.stat().st_size if dest.exists() else 0
            if existing_size > 0 and total_size > 0 and existing_size >= total_size:
                # 文件已完整下载
                yield f"data: {json.dumps({'status': 'done', 'message': '文件已存在，跳过下载', 'file_path': str(dest)}, ensure_ascii=False)}\n\n"
                return
            elif existing_size > 0 and total_size > 0:
                yield f"data: {json.dumps({'status': 'info', 'message': f'发现未完成的下载，从 {existing_size/1024/1024:.1f}MB 处续传…'}, ensure_ascii=False)}\n\n"
            else:
                yield f"data: {json.dumps({'status': 'info', 'message': f'找到版本 {tag}，开始下载 {file_name}（使用国内镜像）…'}, ensure_ascii=False)}\n\n"

            # 进度报告间隔控制
            last_report = 0.0

            download_client = httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=15.0),
                follow_redirects=True,
                headers={"User-Agent": "Sage-Updater"},
            )

            max_retries = 3
            total_downloaded = existing_size

            # 候选地址列表：失败时依次切换
            # 第一个为首选，后续为备用
            if "github.com" in download_url:
                # GitHub 源：依次尝试国内加速镜像，最后回退原始地址
                mirror_urls_to_try = [mirrored_download_url]
                for mirror_prefix in _GH_PROXY_MIRRORS[1:]:
                    mirror_urls_to_try.append(mirror_prefix + download_url)
                # 最后回退到原始 URL（可能需要 VPN）
                mirror_urls_to_try.append(download_url)
            else:
                # GitCode 源：browser_download_url 即为国内可直连地址，
                # 无需镜像；额外补一个 releases 页面地址供人工下载兜底。
                mirror_urls_to_try = [mirrored_download_url]

            download_success = False
            current_url_idx = 0

            for attempt in range(max_retries + 1):
                try:
                    current_url = mirror_urls_to_try[current_url_idx]
                    headers = {"User-Agent": "Sage-Updater"}
                    resume_from = dest.stat().st_size if dest.exists() else 0
                    if resume_from > 0:
                        headers["Range"] = f"bytes={resume_from}-"

                    async with download_client.stream("GET", current_url, headers=headers) as resp:
                        if resp.status_code not in (200, 206):
                            # 切换备用镜像
                            if current_url_idx < len(mirror_urls_to_try) - 1:
                                current_url_idx += 1
                                yield f"data: {json.dumps({'status': 'info', 'message': '当前镜像不可用，切换备用镜像…'}, ensure_ascii=False)}\n\n"
                                continue
                            # 最后一个候选也失败：给出可操作的提示而非裸状态码
                            _hint = {
                                404: "下载地址无效或附件已被删除",
                                401: "下载需要鉴权，请检查 GitCode Token 配置",
                                403: "无下载权限，请检查 GitCode Token 配置",
                            }.get(resp.status_code, f"服务器返回 HTTP {resp.status_code}")
                            raise RuntimeError(f"{_hint}（{current_url[:120]}）")

                        # 206 = 断点续传
                        if resp.status_code == 206:
                            cr = resp.headers.get("Content-Range", "")
                            if cr:
                                total_size = int(cr.split("/")[-1])

                        open_mode = "ab" if (resp.status_code == 206 and resume_from > 0) else "wb"
                        with open(dest, open_mode) as f:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                f.write(chunk)
                                total_downloaded += len(chunk)
                                now = time.time()
                                if total_size and (now - last_report > 0.5 or total_downloaded >= total_size):
                                    last_report = now
                                    pct = int(total_downloaded * 100 / total_size)
                                    yield f"data: {json.dumps({'status': 'progress', 'message': f'下载中 {total_downloaded//1024//1024}MB / {total_size//1024//1024}MB ({pct}%)', 'percent': pct}, ensure_ascii=False)}\n\n"

                    # 下载成功，跳出重试循环
                    download_success = True
                    break

                except Exception as e:
                    if current_url_idx < len(mirror_urls_to_try) - 1:
                        current_url_idx += 1
                        yield f"data: {json.dumps({'status': 'info', 'message': f'镜像下载失败，切换备用镜像… ({str(e)[:80]})'}, ensure_ascii=False)}\n\n"
                        continue
                    if attempt < max_retries:
                        delay = 2 ** attempt
                        yield f"data: {json.dumps({'status': 'info', 'message': f'连接中断，{delay}秒后重试 (第{attempt+1}次)…'}, ensure_ascii=False)}\n\n"
                        await asyncio.sleep(delay)
                    else:
                        raise

            await download_client.aclose()
            if download_success:
                yield f"data: {json.dumps({'status': 'done', 'message': '下载完成', 'file_path': str(dest)}, ensure_ascii=False)}\n\n"

        except Exception as e:
            err_msg = f"下载失败: {str(e)}"
            if release_url:
                err_msg += f" | 请手动下载: {release_url}"
            # 清理半下载文件，避免残留文件影响下次断点续传判断
            try:
                dest.unlink(missing_ok=True)
            except (NameError, AttributeError, OSError):
                pass
            yield f"data: {json.dumps({'status': 'error', 'message': err_msg, 'release_url': release_url}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        download_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.post("/api/version/install")
async def version_install(request: Request):
    """先卸载旧版本（如已安装），再安装新版本。返回 JSON 状态。

    改进点：
    - 安装后等待 3 秒检查进程状态，若已退出则返回退出码
    - 卸载操作增加错误信息收集
    - 同步子进程操作放入线程池执行，避免阻塞事件循环（SSE 全局卡顿）
    """

    body = await request.json()

    import asyncio as _asyncio
    return await _asyncio.to_thread(_version_install_sync, body)


def _version_install_sync(body: dict) -> dict:
    """版本安装的同步实现（卸载旧版 + 启动新版安装程序）

    因含 subprocess 阻塞调用与 sleep，统一由 async 入口放入线程池执行。
    """
    import subprocess
    import winreg
    import time

    file_path = body.get("file_path", "")

    if not file_path or not Path(file_path).exists():
        return {"success": False, "error": f"安装包不存在: {file_path}"}

    try:
        uninstalled = False
        uninstall_result = ""

        # 查找已安装的 Sage（Inno Setup 注册表项 / NSIS）
        base_keys = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]

        uninstaller_path = ""
        for hkey_root, subkey_path in base_keys:
            try:
                with winreg.OpenKey(hkey_root, subkey_path) as uninstall_key:
                    i = 0
                    while True:
                        try:
                            subkey_name = winreg.EnumKey(uninstall_key, i)
                            with winreg.OpenKey(uninstall_key, subkey_name) as app_key:
                                try:
                                    display_name = winreg.QueryValueEx(app_key, "DisplayName")[0]
                                    if "Sage" in display_name or "sage-paper" in display_name.lower():
                                        try:
                                            uninstaller_path = winreg.QueryValueEx(app_key, "UninstallString")[0]
                                            uninstaller_path = uninstaller_path.strip('"')
                                        except FileNotFoundError:
                                            pass
                                        break
                                except FileNotFoundError:
                                    pass
                            i += 1
                        except OSError:
                            break
                if uninstaller_path:
                    break
            except OSError:
                continue

        # 如果注册表没找到，尝试常见安装路径
        if not uninstaller_path:
            program_files = os.environ.get("ProgramFiles", "") or "C:\\Program Files"
            program_files_x86 = os.environ.get("ProgramFiles(x86)", "") or "C:\\Program Files (x86)"
            local_appdata = os.environ.get("LOCALAPPDATA", "") or ""
            common_paths = [
                Path(program_files) / "Sage" / "unins000.exe",
                Path(program_files_x86) / "Sage" / "unins000.exe",
            ]
            if local_appdata:
                common_paths.append(Path(local_appdata) / "Sage" / "unins000.exe")
            for p in common_paths:
                if p.exists():
                    uninstaller_path = str(p)
                    break

        # 执行卸载（等待完成 + 超时保护）
        if uninstaller_path and Path(uninstaller_path).exists():
            try:
                proc = subprocess.run(
                    [uninstaller_path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                    capture_output=True, text=True, timeout=120,
                )
                uninstalled = True
                uninstall_result = f"旧版本已卸载 (返回码 {proc.returncode})"
                if proc.returncode != 0:
                    stderr_tail = proc.stderr.strip()[-200:] if proc.stderr else "(无错误输出)"
                    uninstall_result += f"，stderr: {stderr_tail}"
            except subprocess.TimeoutExpired:
                uninstall_result = "旧版本卸载超时（120秒），可能仍需管理员权限"

        # 安装新版本 — 启动后短暂等待确认进程未立即崩溃
        proc = subprocess.Popen(
            [file_path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # 等待 3 秒检测是否立即失败
        time.sleep(3)
        exit_code = proc.poll()
        if exit_code is not None and exit_code != 0:
            stdout_tail = ""
            stderr_tail = ""
            try:
                out, err = proc.communicate(timeout=5)
                stdout_tail = (out or b"").decode("utf-8", errors="replace")[-200:]
                stderr_tail = (err or b"").decode("utf-8", errors="replace")[-200:]
            except Exception:
                pass
            return {
                "success": False,
                "error": f"安装程序启动失败 (退出码 {exit_code})。可能需要以管理员身份运行。\nstdout: {stdout_tail}\nstderr: {stderr_tail}",
            }

        msg_parts = []
        if uninstalled:
            msg_parts.append(uninstall_result)
        msg_parts.append("安装程序已启动，应用即将关闭以完成更新。")

        return {
            "success": True,
            "message": " ".join(msg_parts),
            "pid": proc.pid,
            "uninstalled": uninstalled,
        }
    except Exception as e:
        return {"success": False, "error": f"安装失败: {str(e)}"}


def _compare_versions(v1: str, v2: str) -> int:
    """比较两个 semver 版本号，返回 1(v1>v2) / 0(相等) / -1(v1<v2)"""
    try:
        from packaging.version import parse as parse_version
    except ImportError:
        def parse_version(v: str):
            parts = []
            for x in v.replace("-", ".").split("."):
                try:
                    parts.append(int(x))
                except ValueError:
                    parts.append(0)
            return tuple(parts)

    p1 = parse_version(v1)
    p2 = parse_version(v2)
    if p1 > p2:
        return 1
    elif p1 < p2:
        return -1
    return 0


# ── GitHub 镜像辅助函数 ──
# 国内访问 api.github.com 经常失败，使用多镜像回退机制确保可用性
GITHUB_REPO = "joker-144/Sage"

# ── GitCode Release API 配置 ──
# 优先从 update_config.json 读取（打包时不清空，桌面端可用），
# 回退到 .env（开发环境使用，pydantic-settings 不会注入 os.environ，这里显式加载）
def _load_gitcode_config() -> tuple[str, str, str]:
    """加载 GitCode 配置：优先 update_config.json，回退 .env 环境变量"""
    # 1. 尝试从 update_config.json 读取（与 api.py 同目录，打包后在 _MEIPASS/sage/）
    try:
        _cfg_path = Path(__file__).resolve().parent / "update_config.json"
        if _cfg_path.exists():
            import json as _json
            with open(_cfg_path, "r", encoding="utf-8") as f:
                cfg = _json.load(f)
            token = cfg.get("gitcode_token", "")
            owner = cfg.get("gitcode_owner", "")
            repo = cfg.get("gitcode_repo", "")
            if token:
                return token, owner or "wu_yout", repo or "Sage"
    except Exception:
        pass

    # 2. 回退：从 .env 读取（开发环境）
    try:
        from dotenv import load_dotenv as _load_dotenv
        _env_path = Path(__file__).resolve().parent.parent.parent / ".env"
        if not _env_path.exists():
            _env_path = Path.cwd() / ".env"
        _load_dotenv(_env_path, override=False)
    except Exception:
        pass

    token = os.environ.get("GITCODE_TOKEN", "")
    owner = os.environ.get("GITCODE_OWNER", "wu_yout")
    repo = os.environ.get("GITCODE_REPO", "Sage")
    return token, owner, repo

GITCODE_TOKEN, GITCODE_OWNER, GITCODE_REPO = _load_gitcode_config()

# GitHub 下载加速镜像列表（按优先级排序，已验证可用性）
# gh-proxy.com: 支持 Range 断点续传，国内可直连
# gh.api.99988866.xyz: Cloudflare 加速
# mirror.ghproxy.com: 备用
_GH_PROXY_MIRRORS = [
    "https://gh-proxy.com/",
    "https://gh.api.99988866.xyz/",
    "https://mirror.ghproxy.com/",
]


def _wrap_ghproxy(download_url: str) -> str:
    """将 GitHub 下载 URL 包装为国内加速镜像 URL

    仅对 github.com 域名生效，其他域名原样返回。
    若镜像包装后 URL 异常则回退到原始 URL。
    """
    if not download_url or "github.com" not in download_url:
        return download_url
    # 优先使用第一个镜像，下载失败时由上层重试逻辑切换
    return _GH_PROXY_MIRRORS[0] + download_url


def _fetch_gitcode_latest_release() -> dict | None:
    """通过 GitCode API 获取最新 Release（列表第一个）

    使用 .env 中的 GITCODE_TOKEN 认证，返回含 tag_name、assets、html_url 的 dict。
    失败时返回 None。
    """
    import httpx

    if not GITCODE_TOKEN:
        return None
    api_url = f"https://api.gitcode.com/api/v5/repos/{GITCODE_OWNER}/{GITCODE_REPO}/releases"
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            resp = client.get(
                api_url,
                params={"access_token": GITCODE_TOKEN, "per_page": 1, "direction": "desc"},
                headers={"Accept": "application/json", "User-Agent": "Sage-Updater"},
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            if isinstance(data, list) and data:
                return data[0]
            return None
    except Exception:
        return None


def _pick_gitcode_asset(assets: list | None) -> dict | None:
    """从 GitCode Release 的 assets 中挑出 Windows 安装包

    优先 .exe，其次 .zip（部分 release 只上传了压缩包）。
    """
    if not assets:
        return None
    for suffix in (".exe", ".zip"):
        for a in assets:
            if str(a.get("name") or "").lower().endswith(suffix):
                return a
    return None


def _is_writable_dir(path: Path) -> bool:
    """目录是否真的可写（仅看权限位不够——ACL 可能仍会拒绝）"""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        return False
    probe = path / f".sage_write_test_{os.getpid()}.tmp"
    try:
        probe.write_bytes(b"0")
        probe.unlink(missing_ok=True)
        return True
    except Exception:
        try:
            probe.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _resolve_download_dir() -> Path | None:
    """挑选一个真正可写的下载目录

    优先用户习惯的「下载」目录；若该目录被 ACL 锁定（常见于被安全软件或
    组策略改过权限的用户目录，此时写入会抛 Permission denied），
    依次回退到 桌面 → 应用数据目录 → 临时目录。

    实测存在「Downloads 目录对 BUILTIN\\Users 只有读权限」的机器，
    固定写 Downloads 会让版本更新必然失败。
    """
    candidates: list[Path] = [Path.home() / "Downloads", Path.home() / "Desktop"]
    try:
        from sage.config import _get_data_dir

        candidates.append(_get_data_dir() / "downloads")
    except Exception:
        pass
    candidates.append(Path(tempfile.gettempdir()) / "SageDownloads")

    for d in candidates:
        if _is_writable_dir(d):
            return d
    return None


def _build_gitcode_download_url(asset: dict | None) -> str:
    """从 asset 取出可用的 GitCode 附件下载 URL

    只用 asset 自带的 ``browser_download_url``（形如
    ``https://gitcode.com/<owner>/<repo>/releases/download/v1.3.2/Sage-1.3.2-Windows.exe``）
    ——该地址公开可直连，已实测 HTTP 200。

    不要再手工拼 ``/api/v5/repos/.../attach_files/{文件名}/download``：
    无论用 tag 还是 asset id 作路径段，该接口均返回 404
    （GitCode 的附件下载不暴露在 v5 REST 路径下），拼出来的地址必然下载失败。
    """
    if not asset:
        return ""
    return str(asset.get("browser_download_url") or "").strip()


def _fetch_latest_release_via_ghproxy_api() -> dict | None:
    """通过国内镜像代理 api.github.com 的 releases/latest 接口

    国内直连 api.github.com 经常超时，但 gh-proxy.com 等镜像可代理该 API 请求
    并返回完整 JSON（含 tag_name、assets、html_url）。

    Returns:
        解析后的 release JSON dict，或 None（所有镜像均失败时）
    """
    import httpx

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    for mirror_prefix in _GH_PROXY_MIRRORS:
        proxied_url = mirror_prefix + api_url
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                resp = client.get(
                    proxied_url,
                    headers={
                        "User-Agent": "Sage-Updater",
                        "Accept": "application/vnd.github.v3+json",
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("tag_name"):
                        return data
        except Exception:
            continue
    return None


def _fetch_commits_between_versions(current: str, latest: str) -> str:
    """获取两个版本 tag 之间的所有 commit message，拼接为 changelog 文本

    调用 GitHub Compare API: /repos/{owner}/{repo}/compare/{base}...{head}
    返回两个 tag 之间的完整 commit 列表，每条取第一行（标题）拼接为更新日志。

    镜像策略与 version_check 一致：
      1. 优先直连 api.github.com
      2. 失败时通过 gh-proxy.com 等镜像代理

    Args:
        current: 当前版本号（如 "0.5.7"）
        latest:  最新版本号（如 "0.5.8"）

    Returns:
        拼接好的 changelog 文本；获取失败时返回空字符串（降级为 Release body）
    """
    import httpx

    # 统一加 v 前缀（GitHub tag 通常为 v0.5.7 格式）
    base_tag = f"v{current.lstrip('v')}"
    head_tag = f"v{latest.lstrip('v')}"
    if base_tag == head_tag:
        return ""

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/compare/{base_tag}...{head_tag}"
    headers = {
        "User-Agent": "Sage-Updater",
        "Accept": "application/vnd.github.v3+json",
    }

    # 第 1 步：直连 GitHub API
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(api_url, headers=headers)
            if resp.status_code == 200:
                return _parse_compare_commits(resp.json())
    except Exception:
        pass

    # 第 2 步：国内镜像代理
    for mirror_prefix in _GH_PROXY_MIRRORS:
        proxied_url = mirror_prefix + api_url
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                resp = client.get(proxied_url, headers=headers)
                if resp.status_code == 200:
                    return _parse_compare_commits(resp.json())
        except Exception:
            continue

    return ""


def _parse_compare_commits(compare_data: dict) -> str:
    """解析 GitHub Compare API 返回的 JSON，提取完整 commit message 拼接为 changelog

    格式：
        • commit 完整 message1（可能多行）
        • commit 完整 message2（可能多行）
        ...

    保留 commit message 的完整内容（含多行 body），对重复内容自动去重。
    """
    commits = compare_data.get("commits", [])
    if not commits:
        return ""

    seen = set()  # 记录已出现的 commit message，用于去重
    lines = []
    for c in commits:
        msg = (c.get("commit", {}).get("message") or "").strip()
        if not msg or msg in seen:
            continue
        seen.add(msg)
        lines.append(f"• {msg}")

    return "\n".join(lines) if lines else ""


def _fetch_latest_release_via_atom() -> dict | None:
    """通过 GitHub releases.atom 获取最新版本信息

    Atom feed 比 api.github.com 更易访问（走 github.com 而非 api 子域），
    格式稳定且易解析。kkgithub.com 作为备用镜像。

    Returns:
        {"tag": "0.5.5", "release_url": "..."} 或 None
    """
    import xml.etree.ElementTree as ET

    import httpx

    # 优先直连 github.com（许多国内环境可直连 github.com 但无法访问 api.github.com）
    # kkgithub.com 作为备用镜像
    atom_urls = [
        f"https://github.com/{GITHUB_REPO}/releases.atom",
        f"https://kkgithub.com/{GITHUB_REPO}/releases.atom",
    ]

    for atom_url in atom_urls:
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                resp = client.get(
                    atom_url,
                    headers={"User-Agent": "Sage-Updater"},
                )
                resp.raise_for_status()
                root = ET.fromstring(resp.text)
                # Atom namespace
                ns = {"atom": "http://www.w3.org/2005/Atom"}
                entries = root.findall("atom:entry", ns)
                if not entries:
                    # 退而求其次：使用无命名空间解析
                    entries = root.findall("entry")
                if not entries:
                    return None

                # 第一条 entry 即为最新 release
                entry = entries[0]
                # 提取版本号：从 <title> 或 <id> 中解析
                title_el = entry.find("atom:title", ns) or entry.find("title")
                id_el = entry.find("atom:id", ns) or entry.find("id")
                link_el = entry.find("atom:link", ns) or entry.find("link")

                title = (title_el.text or "").strip() if title_el is not None else ""
                id_text = (id_el.text or "").strip() if id_el is not None else ""
                release_url = ""
                if link_el is not None:
                    release_url = link_el.get("href", "") or id_text

                # 从 title 中提取版本号（常见格式: "v0.5.5" 或 "Release 0.5.5" 或 "0.5.5"）
                tag = ""
                for candidate in (title, id_text):
                    if not candidate:
                        continue
                    # 提取 v?数字.数字.数字 格式
                    import re
                    m = re.search(r"v?(\d+\.\d+(?:\.\d+)*)", candidate)
                    if m:
                        tag = m.group(1)
                        break

                if tag:
                    if not release_url:
                        release_url = id_text
                    return {"tag": tag, "release_url": release_url}
        except Exception:
            continue
    return None


def _fetch_asset_url_via_mirror(tag: str) -> str:
    """获取指定版本 release 的 Windows 安装包下载 URL

    使用 GitHub 的 expanded_assets 端点，返回 HTML 页面列出该 release 的所有资源。
    解析 HTML 找到 .exe 安装包的下载链接。
    kkgithub.com 作为备用镜像。

    Args:
        tag: 版本号（如 "0.5.5"）

    Returns:
        原始 github.com 下载 URL（未包装 ghproxy），失败返回空字符串
    """
    import re

    import httpx

    # 尝试带 v 前缀和不带 v 前缀两种 tag 格式
    tag_variants = [f"v{tag}", tag] if not tag.startswith("v") else [tag, tag.lstrip("v")]

    for tag_variant in tag_variants:
        # 优先直连 github.com，kkgithub.com 作为备用
        for base in ["https://github.com", "https://kkgithub.com"]:
            url = f"{base}/{GITHUB_REPO}/releases/expanded_assets/{tag_variant}"
            try:
                with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                    resp = client.get(
                        url,
                        headers={"User-Agent": "Sage-Updater"},
                    )
                    if resp.status_code != 200:
                        continue
                    html = resp.text

                    # 解析所有 href 中的下载链接
                    # 格式: href="/joker-144/Sage/releases/download/v0.5.5/Sage-0.5.5-Windows.exe"
                    pattern = re.compile(
                        r'href="(/[^"]*?/releases/download/[^"]*\.exe)"',
                        re.IGNORECASE,
                    )
                    matches = pattern.findall(html)

                    if not matches:
                        continue

                    # 优先选择包含 Setup/installer/Windows 关键字的资源
                    preferred = ""
                    for path in matches:
                        lower = path.lower()
                        if "setup" in lower or "installer" in lower or "install" in lower or "windows" in lower:
                            preferred = path
                            break
                    if not preferred:
                        preferred = matches[0]

                    # 将相对路径转为绝对 URL（始终使用 github.com 域名，由上层 _wrap_ghproxy 包装代理）
                    if preferred.startswith("/"):
                        return f"https://github.com{preferred}"
                    return preferred
            except Exception:
                continue
    return ""


# ── Sage 工作空间管理 API（新增，不修改原有 /api/workspace 接口）──
# 路由前缀: /api/sage/workspaces
# 功能: 多工作空间创建/列表/删除 + 文件夹导入 + 文件上传 + 自动向量化 + 切换


class SageWorkspaceCreateRequest(BaseModel):
    """创建 Sage 工作空间请求"""
    domain_tag: str = Field(..., description="领域标签（如 CS-AI, MED-Cardio, SSCI-PSY）")
    description: str = Field(default="", description="工作空间描述")
    index_level: str = Field(default="standard", description="索引级别 standard(标准索引)/premium(高精度索引)")


class SageFolderImportRequest(BaseModel):
    """从文件夹导入论文请求"""
    source_path: str = Field(..., description="源文件夹路径")


@app.post("/api/sage/workspaces")
async def sage_create_workspace(req: SageWorkspaceCreateRequest):
    """创建新的 Sage 工作空间

    命名规则: 时间戳_领域标签（如 20260721_143022_CS-AI）
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        ws = manager.create_workspace(
            domain_tag=req.domain_tag,
            description=req.description,
            index_level=req.index_level,
        )
        return {"success": True, "workspace": ws}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/sage/workspaces")
async def sage_list_workspaces():
    """列出所有 Sage 工作空间"""
    from sage.workspace_manager import get_workspace_manager

    manager = get_workspace_manager()
    workspaces = manager.list_workspaces()
    return {"workspaces": workspaces, "count": len(workspaces)}


@app.get("/api/sage/workspaces/{ws_id}")
async def sage_get_workspace(ws_id: str):
    """获取 Sage 工作空间详情"""
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        ws = manager.get_workspace(ws_id)
        return {"workspace": ws}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/sage/workspaces/{ws_id}")
async def sage_delete_workspace(ws_id: str):
    """删除 Sage 工作空间（含所有文件与索引）"""
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        result = manager.delete_workspace(ws_id)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sage/workspaces/{ws_id}/import-folder")
async def sage_import_folder(ws_id: str, req: SageFolderImportRequest):
    """从本地文件夹导入论文到工作空间

    导入完成后自动触发向量化索引。
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        result = manager.import_folder(ws_id, req.source_path)
        return {"success": True, **result}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sage/workspaces/{ws_id}/upload")
async def sage_upload_file(ws_id: str, request: Request):
    """上传单个论文文件到工作空间

    支持表单上传：
    - file: 文件内容
    - filename: 文件名（可选，默认从表单读取）
    - subdir: 子目录（可选，默认 papers）

    上传后自动触发增量向量化索引。
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        form = await request.form()
        upload_file = form.get("file")
        filename = form.get("filename") or (upload_file.filename if upload_file else "")
        subdir = form.get("subdir") or "papers"

        if not upload_file or not filename:
            raise HTTPException(status_code=400, detail="缺少 file 或 filename")

        content = await upload_file.read()
        manager = get_workspace_manager()
        result = manager.upload_file(
            ws_id=ws_id,
            filename=filename,
            content=content,
            subdir=subdir,
        )
        return {"success": True, **result}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sage/workspaces/{ws_id}/index")
async def sage_trigger_indexing(ws_id: str, force: bool = False):
    """触发工作空间向量化索引

    Args:
        force: 是否强制重建索引（查询参数）
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        result = manager.trigger_indexing(ws_id, force=force)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/sage/workspaces/{ws_id}/index-status")
async def sage_get_index_status(ws_id: str):
    """获取工作空间索引状态"""
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        status = manager.get_index_status(ws_id)
        return {"success": True, **status}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/sage/workspaces/{ws_id}/async-index")
async def sage_async_index(ws_id: str, force: bool = False):
    """异步触发工作空间向量化索引

    立即返回任务状态，索引在后台执行。
    前端可通过 GET /api/sage/workspaces/{ws_id}/index-task-status 轮询状态，
    或通过 GET /api/sage/workspaces/{ws_id}/index-events 订阅 SSE 进度事件。

    Args:
        force: 是否强制重建索引（查询参数）
    """
    from sage.workspace_manager import get_index_task_manager

    try:
        mgr = get_index_task_manager()
        result = await mgr.start_index(ws_id, force=force)
        return {"success": True, **result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/sage/workspaces/{ws_id}/index-task-status")
async def sage_get_index_task_status(ws_id: str):
    """获取异步索引任务的实时状态（用于前端轮询）"""
    from sage.workspace_manager import get_index_task_manager

    mgr = get_index_task_manager()
    status = mgr.get_status(ws_id)
    return {"success": True, **status}


@app.get("/api/sage/workspaces/{ws_id}/index-events")
async def sage_index_events(ws_id: str):
    """SSE 订阅异步索引进度事件

    事件类型:
      - event: start    索引开始
      - event: progress 单个文件索引完成
      - event: done     全部索引完成
      - event: error    索引失败
    """
    from sage.workspace_manager import get_index_task_manager

    mgr = get_index_task_manager()
    queue = await mgr.subscribe(ws_id)

    async def event_stream():
        try:
            # 先推送当前状态（便于客户端连接后立即获取进度）
            current = mgr.get_status(ws_id)
            if current["status"] in ("running", "pending"):
                yield f"event: progress\ndata: {json.dumps({'progress': current['progress'], 'total': current['total'], 'current_file': current['current_file'], 'message': current['message']}, ensure_ascii=False)}\n\n"
            elif current["status"] == "done":
                yield f"event: done\ndata: {json.dumps({'stats': current['stats'], 'message': current['message']}, ensure_ascii=False)}\n\n"
            elif current["status"] == "error":
                yield f"event: error\ndata: {json.dumps({'error': current['error'], 'message': current['message']}, ensure_ascii=False)}\n\n"

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    event_type = event.get("type", "progress")
                    yield f"event: {event_type}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if event_type in ("done", "error"):
                        break
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            await mgr.unsubscribe(ws_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/sage/workspaces/{ws_id}/switch")
async def sage_switch_workspace(ws_id: str):
    """切换到指定 Sage 工作空间

    切换后更新全局配置的 workspace 字段，所有后续 Agent 操作基于该工作空间。
    原有 /api/workspace 接口返回的路径将指向当前激活的 Sage 工作空间。
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        result = manager.switch_to(ws_id)

        # 清除所有缓存的 Agent 实例（它们绑定的是旧 workspace）
        cleared = len(_agents)
        _agents.clear()

        return {"success": True, "cleared_agents": cleared, **result}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/sage/workspaces/{ws_id}/papers")
async def sage_list_papers(ws_id: str):
    """列出工作空间中的所有论文文件"""
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        ws_path = manager.get_workspace_path(ws_id)
        papers_dir = ws_path / "papers"

        if not papers_dir.exists():
            return {"papers": [], "count": 0}

        papers = []
        for f in sorted(papers_dir.rglob("*"), key=lambda x: x.name.lower()):
            if not f.is_file():
                continue
            try:
                stat = f.stat()
                papers.append({
                    "name": f.name,
                    "path": str(f.relative_to(ws_path)),
                    "size": stat.st_size,
                    "ext": f.suffix.lower(),
                    "modified": stat.st_mtime,
                })
            except (PermissionError, OSError):
                continue

        return {"papers": papers, "count": len(papers)}
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/sage/workspaces/{ws_id}/papers/download")
async def sage_download_paper(ws_id: str, path: str):
    """下载工作空间中的论文文件

    Args:
        ws_id: 工作空间 ID
        path: 论文相对于工作空间根目录的路径（如 "papers/xxx.pdf"）
              —— 与 /papers 端点返回的 path 字段一致
    """
    from pathlib import Path as _Path
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        ws_path = manager.get_workspace_path(ws_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"工作空间不存在: {e}")

    # 安全校验：解析后的绝对路径必须仍位于工作空间内，防止路径穿越
    try:
        rel = _Path(path)
        # 拒绝绝对路径和 .. 穿越
        if rel.is_absolute() or ".." in rel.parts:
            raise HTTPException(status_code=400, detail="非法路径")
        target = (ws_path / rel).resolve()
        ws_root = ws_path.resolve()
        # 使用 is_relative_to 而非字符串 startswith，避免 'ws1' 误匹配 'ws10' 前缀
        if not target.is_relative_to(ws_root):
            raise HTTPException(status_code=400, detail="路径越界")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"路径解析失败: {e}")

    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    return FileResponse(
        path=str(target),
        filename=target.name,
        media_type="application/octet-stream",
    )


@app.delete("/api/sage/workspaces/{ws_id}/papers")
async def sage_delete_paper(ws_id: str, path: str):
    """删除工作空间中的论文文件，并同步清理索引块

    Args:
        ws_id: 工作空间 ID
        path: 论文相对于工作空间根目录的路径（如 "papers/xxx.pdf"）
              —— 与 /papers 端点返回的 path 字段一致
    """
    from sage.workspace_manager import get_workspace_manager

    try:
        manager = get_workspace_manager()
        result = manager.delete_paper(ws_id, path)
        return {"success": True, **result}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e}")


# ── Sage 论文工具直接 API（封装 PaperOps，不通过 Agent 对话）──
# 路由前缀: /api/sage
# 功能: 文献检索/引用提取/格式化/查重/外部检索
# 这些 API 使用当前激活的工作空间（_current_workspace()）


class SageSearchRequest(BaseModel):
    """文献语义检索请求"""
    query: str = Field(..., description="自然语言查询")
    top_k: int = Field(default=5, description="返回结果数量")


class SageExtractRefsRequest(BaseModel):
    """提取参考文献请求"""
    file_path: str = Field(..., description="论文文件路径（相对工作空间）")


class SageFormatRefsRequest(BaseModel):
    """格式化参考文献请求"""
    references: str = Field(..., description="参考文献列表（每行一条）")
    style: str = Field(default="APA", description="引用格式: APA/MLA/GB-T7714/Vancouver/Chicago/IEEE")


class SagePlagiarismRequest(BaseModel):
    """查重检测请求（与本地文献库的重复比对）"""
    content: str = Field(..., description="要检测的论文内容")
    threshold: float = Field(default=0.8, description="相似度阈值（0-1）")


class SageExternalSearchRequest(BaseModel):
    """外部学术检索请求"""
    query: str = Field(..., description="检索查询")
    source: str = Field(default="scholar", description="检索源: scholar/arxiv/crossref/semantic_scholar")
    max_results: int = Field(default=5, description="最大返回结果数")


def _get_paper_ops():
    """获取当前工作空间的 PaperOps 实例"""
    from sage.tools.paper_ops import PaperOps
    return PaperOps(_current_workspace())


@app.post("/api/sage/search")
async def sage_search_literature(req: SageSearchRequest):
    """语义检索当前工作空间的文献库

    首次使用前需通过 /api/sage/workspaces/{ws_id}/index 建立索引。
    """
    ops = _get_paper_ops()
    result = await ops.search_literature(query=req.query, top_k=req.top_k)
    return {
        "success": result.success,
        "data": result.data if result.success else None,
        "error": result.error if not result.success else None,
    }


@app.post("/api/sage/search-pool")
async def sage_search_pool(req: SageSearchRequest):
    """跨工作空间检索（池模式）

    遍历所有工作空间的索引库，合并检索结果，每条结果标注来源工作空间。
    用于"全选池模式"下不分工作空间的全量检索。

    返回结果按相关度降序排列，每条结果含 workspace_id 和 workspace_tag 元数据。
    """
    from sage.workspace_manager import get_workspace_manager
    from sage.tools.paper_ops import PaperOps

    manager = get_workspace_manager()
    all_workspaces = manager.list_workspaces()

    all_results = []
    for ws in all_workspaces:
        ws_id = ws.get("id")
        if not ws_id:
            continue
        ws_path = manager.get_workspace_path(ws_id)
        db_path = ws_path / ".sage" / "index.db"
        if not db_path.exists():
            continue
        try:
            ops = PaperOps(ws_path)
            result = await ops.search_literature(query=req.query, top_k=req.top_k)
            if result.success and result.data:
                for r in result.data:
                    r["workspace_id"] = ws_id
                    r["workspace_tag"] = ws.get("domain_tag", "")
                    all_results.append(r)
        except Exception:
            continue

    all_results.sort(key=lambda x: x.get("score", 0), reverse=True)
    return {
        "success": True,
        "data": all_results[:req.top_k],
        "total": len(all_results),
        "pool_mode": True,
    }


@app.post("/api/sage/extract-references")
async def sage_extract_references(req: SageExtractRefsRequest):
    """从论文文件中提取参考文献列表"""
    ops = _get_paper_ops()
    result = await ops.extract_references(file_path=req.file_path)
    return {
        "success": result.success,
        "data": result.data if result.success else None,
        "error": result.error if not result.success else None,
    }


class PoolModeRequest(BaseModel):
    pool_mode: bool = Field(..., description="是否启用全选池模式")


@app.get("/api/sage/pool-mode")
async def sage_get_pool_mode():
    """获取当前全选池模式状态"""
    from sage.workspace_manager import get_pool_mode
    return {"pool_mode": get_pool_mode()}


@app.post("/api/sage/pool-mode")
async def sage_set_pool_mode(req: PoolModeRequest):
    """设置全选池模式状态

    启用后，智能体对话中的 search_literature 工具将跨所有工作空间检索。
    """
    from sage.workspace_manager import set_pool_mode
    new_value = set_pool_mode(req.pool_mode)
    return {"pool_mode": new_value, "success": True}


@app.post("/api/sage/format-references")
async def sage_format_references(req: SageFormatRefsRequest):
    """按目标期刊格式化参考文献列表"""
    ops = _get_paper_ops()
    result = await ops.format_references(references=req.references, style=req.style)
    return {
        "success": result.success,
        "data": result.data if result.success else None,
        "error": result.error if not result.success else None,
    }


@app.post("/api/sage/check-plagiarism")
async def sage_check_plagiarism(req: SagePlagiarismRequest):
    """与本地文献库的重复比对（仅比对上传文献，不联网、非全网查重）"""
    ops = _get_paper_ops()
    result = await ops.check_plagiarism(content=req.content, threshold=req.threshold)
    return {
        "success": result.success,
        "data": result.data if result.success else None,
        "error": result.error if not result.success else None,
    }


@app.post("/api/sage/search-external")
async def sage_search_external(req: SageExternalSearchRequest):
    """外部学术检索（Google Scholar/arXiv/CrossRef/Semantic Scholar）

    用于本地文献库不足时补充检索，或验证引用真实性。
    """
    ops = _get_paper_ops()

    if req.source == "scholar":
        result = await ops.search_scholar(query=req.query, max_results=req.max_results)
    elif req.source == "arxiv":
        result = await ops.search_arxiv(query=req.query, max_results=req.max_results)
    elif req.source == "crossref":
        # crossref 源按关键词检索候选列表（search_crossref(doi) 仅按 DOI 验证单条，
        # 二者契约不同：端点收 query/max_results，故调用专门的 by-query 方法）
        result = await ops.search_crossref_by_query(query=req.query, max_results=req.max_results)
    elif req.source == "semantic_scholar":
        result = await ops.search_semantic_scholar(query=req.query, max_results=req.max_results)
    else:
        raise HTTPException(status_code=400, detail=f"不支持的检索源: {req.source}")

    return {
        "success": result.success,
        "data": result.data if result.success else None,
        "error": result.error if not result.success else None,
    }


@app.post("/api/sage/confirm-delete")
async def sage_confirm_delete(req: dict):
    """用户确认删除操作

    前端收到 delete_confirm_required SSE 事件后，弹出确认对话框，
    用户点击确认后调用此端点，传入 token 执行实际删除。
    """
    from sage.tools.file_ops import confirm_delete

    token = req.get("token", "")
    confirmed = req.get("confirmed", False)

    if not token:
        raise HTTPException(status_code=400, detail="缺少 token")

    if not confirmed:
        return {"success": False, "message": "用户取消删除"}

    success, message = confirm_delete(token)
    return {"success": success, "message": message}


@app.get("/api/sage/citation-styles")
async def sage_get_citation_styles():
    """获取支持的引用格式列表"""
    return {
        "styles": [
            {"code": "APA", "name": "APA", "description": "心理学/教育学/社会科学"},
            {"code": "MLA", "name": "MLA", "description": "人文学科/文学"},
            {"code": "GB-T7714", "name": "GB/T 7714", "description": "中文期刊国家标准"},
            {"code": "Vancouver", "name": "Vancouver", "description": "医学/生物"},
            {"code": "Chicago", "name": "Chicago", "description": "历史/艺术"},
            {"code": "IEEE", "name": "IEEE", "description": "工程/计算机"},
        ]
    }


# ──────────────────────────── 模型下载进度 SSE ────────────────────────────

# 版本检查缓存（避免检测更新时反复触发 GitHub API 速率限制）
# 结构: {"ts": timestamp, "data": result_dict, "current": version_str, "ttl": 缓存有效期秒数}
# - 成功(source!=none): ttl=3600 (1小时)
# - 速率限制: ttl=300 (5分钟)
# - 普通失败(source==none): 不缓存(=None)，允许用户立即重试
_version_cache: dict | None = None

# 全局进度队列: 每个 model_download 任务通过此队列推送进度事件
# key: session_id (str) → value: asyncio.Queue
_model_progress_queues: dict[str, asyncio.Queue] = {}
_model_progress_lock = asyncio.Lock()


class ModelLoadRequest(BaseModel):
    """模型加载请求"""
    session_id: str = Field(default="default", description="客户端生成的会话ID，用于 SSE 匹配")


@app.post("/api/model/preload")
async def model_preload(req: ModelLoadRequest):
    """触发 Embedding 模型预加载。

    返回 {"cached": true} 表示模型已在缓存，直接完成；
    返回 {"cached": false} 表示需要下载，请连接 SSE 端点查看进度。
    后端会异步启动下载任务并通过 SSE 队列推送进度。
    """
    from sage.context.index import LocalEmbedder
    from sage.config import get_config

    embedder = LocalEmbedder()

    # 检查是否已加载或已缓存
    if LocalEmbedder._model is not None:
        return {"cached": True, "message": "模型已在内存中"}

    if embedder._is_model_cached(get_config().llm_embedding_model):
        # 已缓存，同步加载
        try:
            embedder._ensure_model()
            return {"cached": True, "message": "模型从缓存加载完成"}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # 需要下载 → 启动异步下载任务
    sid = req.session_id
    async with _model_progress_lock:
        # 同一个 session 复用已有队列（避免重复启动）
        if sid in _model_progress_queues:
            return {"cached": False, "message": "下载已在进行中，请连接 SSE 端点"}

        q: asyncio.Queue = asyncio.Queue()
        _model_progress_queues[sid] = q

    # 在后台线程中执行下载（避免阻塞 asyncio 事件循环）
    async def _run_download():
        loop = asyncio.get_running_loop()

        def _progress_callback(stage: str, percent: int, message: str):
            """将进度事件推送到 asyncio 队列"""
            event = json.dumps({
                "stage": stage,
                "percent": percent,
                "message": message,
            })
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except Exception:
                pass

        def _do_download():
            try:
                embedder._ensure_model(progress_callback=_progress_callback)
            except Exception as e:
                loop.call_soon_threadsafe(
                    q.put_nowait,
                    json.dumps({"stage": "error", "percent": 0, "message": str(e)}),
                )

        await asyncio.to_thread(_do_download)

        # 发送结束信号
        await q.put(None)

    asyncio.create_task(_run_download())
    return {"cached": False, "message": "下载已启动"}


@app.get("/api/model/download-progress")
async def model_download_progress(request: Request, session_id: str = "default"):
    """SSE 端点：流式推送模型下载进度。

    连接后持续接收 JSON 格式的事件:
        {"stage": "checking"|"downloading"|"loading"|"ready"|"error",
         "percent": 0-100, "message": "..."}

    下载完成后流自动关闭。
    """
    async with _model_progress_lock:
        q = _model_progress_queues.get(session_id)
        if q is None:
            q = asyncio.Queue()
            _model_progress_queues[session_id] = q

    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                data = await asyncio.wait_for(q.get(), timeout=600)  # 10 分钟超时
                if data is None:
                    break
                yield f"data: {data}\n\n"
        except asyncio.TimeoutError:
            yield "data: {\"stage\":\"error\",\"percent\":0,\"message\":\"下载超时\"}\n\n"
        finally:
            async with _model_progress_lock:
                if session_id in _model_progress_queues:
                    del _model_progress_queues[session_id]

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
