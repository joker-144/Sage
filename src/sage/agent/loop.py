"""
AgentLoop — 核心智能体循环

2026 增强版 — 集成反思、可观测性、弹性重试、MCP 支持

工作循环:
  1. 构建 LLM 输入（system prompt + 上下文 + 工具定义）
  2. 调用 LLM（支持 function calling，异步不阻塞，带重试）
  3. 若 LLM 请求工具调用 → 执行工具 → 反思结果 → 必要时修正 → 加入上下文 → 继续循环
  4. 若 LLM 返回纯文本 → 任务完成，结束循环

LLM 自主决定：是否需要读文件？是否需要搜索代码？是否需要运行测试？
何时认为任务完成？这些决策不再是 Python 硬编码的 if/elif，而是 LLM 的推理结果。

v0.5.0 增强:
  - 反思机制：工具失败后自动分析原因并修正
  - 可观测性：完整的 Trace、Token 统计、工具调用记录
  - 弹性重试：LLM 调用失败自动指数退避重试
  - MCP 支持：通过 MCP 协议注册外部工具
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Optional

from sage.agent.system_prompt import build_tools_catalog, get_system_prompt
from sage.agents.reflection import ReflectionContext, create_reflection_engine
from sage.config import get_config
from sage.context.manager import ContextManager
from sage.context.model_limits import COMPRESSION_TRIGGER_RATIO, get_context_window
from sage.context.history import MessageContent, content_text, extract_attachments
from sage.core.observability import get_observability
from sage.core.resilience import (
    CircuitBreaker,
    RetryConfig,
    RetryExhaustedError,
    classify_error,
    ErrorSeverity,
    get_resilience_tracker,
)
from sage.llm.client import LLMClient
from sage.memory.store import get_store
from sage.tools.engine import ToolEngine
from sage.tools.types import ToolResult

logger = logging.getLogger(__name__)

# 模块级断路器注册表：按 LLM base_url 共享
# 同一服务商的一个 Agent 抖动 = 该服务商所有 Agent 都被限流保护，
# 避免实例级断路器互不感知导致的级联失败（每个实例各记 5 次失败才熔断）。
_CIRCUIT_BREAKERS: dict[str, CircuitBreaker] = {}


def _get_shared_circuit_breaker(base_url: str = "") -> CircuitBreaker:
    """按 base_url 获取共享断路器（不存在则创建）"""
    key = base_url or "default"
    cb = _CIRCUIT_BREAKERS.get(key)
    if cb is None:
        cb = CircuitBreaker(failure_threshold=5, recovery_timeout=60.0)
        _CIRCUIT_BREAKERS[key] = cb
    return cb


# P1-1：只读、无副作用、无进度上报的工具白名单 —— 同一批次内可安全并行执行。
# 判定原则（宁可漏并，不可误并）：
#   ✓ 纳入：本地读（read_file/list_dir）、本地检索/解析（search_literature/
#     extract_references/format_references/list_skills）、联网只读检索
#     （web_search/web_fetch/search_scholar/search_arxiv/search_crossref/
#     search_semantic_scholar）—— 均无文件/状态副作用、不声明 progress 参数。
#   ✗ 排除：写类（write_file/edit_file/delete_file/insert_citation/create_agent/
#     install_skill/load_skill）；重任务且带进度（index_papers/ocr_document/
#     check_plagiarism/parse_pdf 等，进度队列是引擎级单例，并行会串扰）；
#     LLM 生成类（generate_outline/write_paragraph/polish_academic/check_logic/
#     reduce_ai_pattern，并行放大 Provider 限流风险且结果可能有先后依赖）。
_PARALLELIZABLE_TOOLS = frozenset({
    "read_file", "list_dir",
    "search_literature", "extract_references", "format_references",
    "list_skills",
    "web_search", "web_fetch",
    "search_scholar", "search_arxiv", "search_crossref", "search_semantic_scholar",
})


# P3-1：写类工具（成功后触发去重缓存的精细化失效）——与 run() 串行写分支一致。
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})

# 增删文件、可能改变父目录列表的写工具 → 额外失效所有 list_dir 缓存。
# （list_dir 重跑成本低，宁可多清，规避"新建父目录波及祖先列表"的漏判；
#   edit_file 仅改文件内容、不增删条目，不动目录列表，故不在此集。）
_DIR_AFFECTING_WRITE_TOOLS = frozenset({"write_file", "delete_file"})

# 读取本地文件内容的工具（path/file_path 参数指向文件）→ 仅当缓存路径 == 写入路径时失效。
_FILE_CONTENT_READ_TOOLS = frozenset({
    "read_file", "extract_references", "extract_metadata",
    "parse_pdf", "parse_docx", "parse_latex",
})


@dataclass
class LoopEvent:
    """AgentLoop 产生的事件（供 CLI/API 展示）"""
    type: str  # "tool_start" | "tool_result" | "text" | "reasoning" | "retry" | "progress" | "error" | "done"
    content: str = ""
    tool_name: str = ""
    tool_args: dict = None
    tokens: dict = None      # 该轮 LLM 调用的 token 用量 {prompt, completion, total}
    skill_name: str = ""     # 当工具为技能调用时，记录使用的技能名

    def __post_init__(self):
        if self.tool_args is None:
            self.tool_args = {}
        if self.tokens is None:
            self.tokens = {}


class AgentLoop:
    """核心 Agent 循环 — LLM 自主决策执行路径 (v0.5.0 增强)

    每个实例维护独立的对话上下文，支持多轮对话。
    对话历史持久化到 SQLite（通过 MemoryStore）。

    v0.5.0 新增:
      - 反思引擎：工具执行后自动反思，失败自动修正
      - 可观测性：Trace + Token 统计 + 工具调用记录
      - 弹性重试：LLM 调用失败自动指数退避重试
      - 断路器：防止级联失败
    """

    def __init__(
        self,
        workspace: Optional[Path] = None,
        llm: Optional[LLMClient] = None,
        tools: Optional[ToolEngine] = None,
        context: Optional[ContextManager] = None,
        system_prompt: Optional[str] = None,
        conversation_id: Optional[str] = None,
        enable_reflection: bool = True,
        enable_observability: bool = True,
        writing_mode: bool = False,
        persist: bool = True,
        persist_token_usage: Optional[bool] = None,
        tool_auth_mode: bool = False,
    ):
        """AgentLoop

        Args:
            workspace: 工作空间根目录（文件操作的基准路径）。默认取配置。
            llm: LLM 客户端实例。默认新建 LLMClient。
            tools: 工具引擎实例。默认基于 workspace 新建 ToolEngine。
            context: 上下文管理器。默认基于 workspace + system_prompt 新建。
            system_prompt: 显式系统提示（如写作模式 worker 的角色 prompt）。
                传入时不强制追加通用工具清单；为空则使用通用 prompt + 动态工具目录。
            conversation_id: 对话 ID。默认运行时自动生成。
            enable_reflection: 是否启用工具执行后的反思修正。
            enable_observability: 是否启用可观测性统计（Token/Trace/工具记录）。
            writing_mode: 写作模式（多智能体协作）。开启时将 LLM 最大输出提升至 16384。
            persist: 是否持久化对话到 SQLite。写作模式内部的 worker 子 Agent
                设置为 False，避免产生一堆无意义的历史对话记录污染对话列表。
            persist_token_usage: 是否记录 Token 用量到 SQLite（仪表盘统计）。
                默认跟随 persist，但可独立开启——多智能体协作的 worker 虽然
                persist=False（不写对话历史），其 Token 消耗仍应计入统计。
            tool_auth_mode: 是否启用工具按需授权。开启后 LLM 初始只能看到
                request_tools 入口，调用它申请工具组后才解锁该组的具体工具，
                避免把几十个工具一次性塞进 schema 造成浪费与多余调用。
        """
        self.persist = persist
        # Token 统计与对话历史持久化解耦：worker 不写历史，但必须记 Token
        self.persist_token_usage = persist if persist_token_usage is None else persist_token_usage
        # 工具按需授权模式
        self.tool_auth_mode = tool_auth_mode
        # 本批次待执行的授权申请（request_tools）——用于识别"申请+使用"的组合意图
        self._pending_auth_request: Optional[object] = None
        # 因等待授权而挂起的工具调用（授权完成后重试）
        self._deferred_auth_calls: list = []
        config = get_config()
        self.workspace = workspace or config.workspace
        self.llm = llm or LLMClient()
        # 对话 id 需在创建工具引擎前就确定 —— 工具引擎据此隔离
        # 其他对话的论文产物目录（.sage/papers/{其他对话}/）
        self.conversation_id = conversation_id
        # 写作模式（多智能体协作）需要更长的输出以撰写论文段落/章节
        # 单 Agent 模式沿用配置默认值（8192），写作模式提升至 16384
        if writing_mode:
            self.llm.max_tokens = 16384
        self.tools = tools or ToolEngine(self.workspace, conversation_id=self.conversation_id or "")
        # 按需授权：引擎侧同步开关，使 is_authorized / get_schemas 行为一致
        self.tools.auth_enabled = tool_auth_mode
        if system_prompt:
            # 显式传入的（如写作模式 worker 的 agent.json 角色 prompt）原样使用，
            # 不强制追加通用工具清单，避免引入与角色无关的工具
            self.system_prompt = system_prompt
            if tool_auth_mode:
                # 按需授权模式：告知 worker 工具需申请，并列出可申请的组
                from sage.tools.tool_auth import describe_groups

                self.system_prompt += (
                    "\n\n## 工具使用方式（按需申请）\n"
                    "工具不会一次性全部可用。需要时先调用 `request_tools` 申请工具组，"
                    "申请后该组工具在下一轮才可调用。\n"
                    "写作、润色、改写等纯文本产出通常**不需要工具**，直接输出即可；"
                    "确需读文件、查文献、解析文档或联网检索时才申请对应组。\n"
                    "可申请的组：\n" + describe_groups()
                )
        elif tool_auth_mode:
            # 按需授权模式：只列出「工具组」而非全部工具——
            # 未授权的工具对 LLM 不可见，避免它看到就想用。
            from sage.tools.tool_auth import describe_groups

            self.system_prompt = (
                get_system_prompt()
                + "\n\n## 可申请的工具组\n"
                "工具需要申请后才能使用。可申请的组：\n"
                + describe_groups()
            )
        else:
            # 默认通用 prompt：动态追加 ToolEngine 注册表生成的工具清单，
            # 消灭手工清单与注册表不同步（新增/改名工具自动跟进）
            self.system_prompt = get_system_prompt() + "\n\n" + build_tools_catalog(
                self.tools.get_schemas()
            )

        # 注入当前工作空间路径，让 Agent 明确知道文件操作的实际位置
        self.system_prompt += (
            f"\n\n## 当前工作空间\n"
            f"路径: {self.workspace}\n"
            f"所有文件操作（read_file/write_file/list_dir 等）均基于此路径。\n"
            f"**输出约束**：回复用户时，禁止输出工作空间的底层目录结构（如 .sage/、drafts/、papers/ 等目录列表）。"
            f"用户只需知道论文分析结果，不需要知道文件系统结构。"
        )

        # 注入已安装技能信息
        try:
            from sage.skill_system import SkillLoader
            skill_text = SkillLoader().format_for_prompt()
            if skill_text:
                self.system_prompt += skill_text
        except Exception as e:
            logger.warning("注入技能信息到 system prompt 失败: %s", e)

        # v0.6.0 三层记忆注入
        try:
            from sage.memory.memory_orch import MemoryOrchestrator
            self._memory_orch = MemoryOrchestrator(enable_semantic=True)
        except Exception as e:
            logger.warning("初始化记忆编排器失败: %s", e)
            self._memory_orch = None

        # 对话隔离：新对话不预加载跨会话长期记忆摘要到 system prompt，
        # 避免旧对话内容污染新对话（LLM 引用/复述历史摘要）。
        # 语义记忆仍会在 run() 中基于当前问题精准召回相关历史片段。
        # 恢复历史对话时通过 _restore_agent_context 还原该对话自身的工作记忆。

        self.context = context or ContextManager(
            workspace=self.workspace,
            system_prompt=self.system_prompt,
        )
        self.max_tool_rounds = config.llm_chat_max_tool_rounds

        # v0.5.0 新增：反思引擎
        self.enable_reflection = enable_reflection
        self.reflection_engine = create_reflection_engine(max_retries=2) if enable_reflection else None

        # v0.5.0 新增：可观测性
        self.enable_observability = enable_observability
        self.observability = get_observability() if enable_observability else None

        # v0.5.0 新增：弹性重试
        # 断路器按 LLM base_url 共享（模块级注册表）：同一服务商的所有 Agent
        # 共用一个断路器，避免实例级断路器互不感知导致的级联失败
        self.circuit_breaker = _get_shared_circuit_breaker(
            getattr(self.llm, "_base_url", "") or ""
        )
        self.resilience_tracker = get_resilience_tracker()

        # 初始化对话持久化
        self._init_conversation()

    def _init_conversation(self):
        """初始化对话记录到 SQLite"""
        if not self.persist:
            # 内部 worker：不产生独立的对话记录，避免污染对话列表
            if not self.conversation_id:
                self.conversation_id = str(uuid.uuid4())
            return
        try:
            store = get_store()
            # 防御：conversation_id 可能为 None 或空字符串（如测试入口传入 ""）
            # 空字符串会绕过 is None 判断导致写入 id='' 的脏数据
            if not self.conversation_id:
                self.conversation_id = str(uuid.uuid4())
            store.create_conversation(self.conversation_id)
        except Exception as e:
            # 持久化失败不影响核心功能
            logger.warning("初始化对话记录失败: %s", e)

    def _context_usage_event(self, just_compressed: bool = False) -> LoopEvent:
        """构建上下文用量事件（供前端环形指示器展示）

        负载通过 tool_args 字典携带（不改变 LoopEvent 结构）：
          current_tokens: 当前上下文 token 数（含 system prompt）
          trigger_tokens: 压缩触发阈值
          max_tokens: 当前模型的完整上下文窗口（环形以满窗口为满环）
          percent: 使用百分比 0-100（按完整窗口计算）
          compressed_rounds: 累计压缩轮数
          saved_tokens: 累计节省 token
          just_compressed: 本次是否刚发生压缩
        """
        current = self.context.token_count()
        trigger = self.context.history.summary_trigger_tokens or 1
        stats = getattr(self.context, "compression_stats", {}) or {}
        # 完整窗口优先取模型映射表，未命中时按阈值/0.8 反推
        window = get_context_window(self.context.history.model) or int(trigger / COMPRESSION_TRIGGER_RATIO)
        percent = round(current * 100 / window, 1) if window else 0
        return LoopEvent(
            type="context_usage",
            content="上下文用量更新",
            tool_args={
                "current_tokens": current,
                "trigger_tokens": self.context.history.summary_trigger_tokens,
                "max_tokens": window,
                "percent": percent,
                "compressed_rounds": stats.get("rounds", 0),
                "saved_tokens": stats.get("saved_tokens", 0),
                "just_compressed": just_compressed,
            },
        )

    def _persist_context_usage(self):
        """持久化上下文压缩统计到 SQLite（与对话记录关联）

        删除对话时 conversations 行随 delete_conversation 删除，统计一并清空。
        """
        if not self.persist:
            return
        try:
            stats = getattr(self.context, "compression_stats", {}) or {}
            get_store().update_context_stats(
                self.conversation_id,
                stats.get("rounds", 0),
                stats.get("saved_tokens", 0),
            )
        except Exception as e:
            logger.warning("持久化上下文压缩统计失败: %s", e)

    async def run(self, user_input: "MessageContent") -> AsyncIterator[LoopEvent]:
        """运行 Agent 循环，流式输出事件 (v0.5.0 增强)

        增强: LLM 调用失败自动重试、工具执行后反思、可观测性统计

        Args:
            user_input: 用户输入。str = 纯文本；list[dict] = 多模态 content parts
                （OpenAI 兼容格式，含 image_url 时模型可直接看图）

        Yields:
            LoopEvent: 工具调用、工具结果、文本回复等事件
        """
        session_id = self.conversation_id or str(uuid.uuid4())[:8]
        request_start = time.time()

        # 可观测性：初始化会话
        if self.observability:
            self.observability.init_session(session_id)

        self.context.add_user_message(user_input)
        self._persist_message("user", user_input)

        # v0.6.0 语义记忆注入：基于当前用户问题召回相关历史片段
        # 注意：只注入语义记忆（精准召回），不注入跨会话长期记忆摘要，
        # 避免旧对话全量摘要污染新对话（对话隔离）。
        # 使用 asyncio.to_thread 包装，避免模型加载/encode 阻塞事件循环导致 SSE 心跳超时
        if self._memory_orch and self._memory_orch.semantic:
            try:
                sem_text = await asyncio.to_thread(
                    self._memory_orch.semantic.format_for_prompt, user_input, 3
                )
                if sem_text:
                    # 将语义记忆追加到 system prompt 中，重新构建上下文
                    self.context.system_prompt = self.system_prompt + sem_text
            except Exception as e:
                logger.warning("语义记忆召回失败: %s", e)

        # 上下文用量上报（首条消息即展示当前对话的上下文占用）
        try:
            yield self._context_usage_event()
        except Exception:
            pass

        # 重置反思状态（新任务开始）
        if self.reflection_engine:
            self.reflection_engine.reset()

        rounds = 0
        total_tool_calls = 0
        # P2-1：本次对话（单次 run 调用）累计 token 用量，供 done 事件汇总上报
        turn_tokens = {"prompt": 0, "completion": 0, "total": 0}
        # 工具调用去重缓存：同一轮对话中，相同工具+相同参数只执行一次
        # key: "tool_name:args_json", value: 工具执行结果摘要
        _dedup_cache: dict[str, str] = {}

        while rounds < self.max_tool_rounds:
            rounds += 1

            # 1. 检查 token 预算，必要时压缩
            _rounds_before = self.context.compression_stats.get("rounds", 0)
            await self.context.maybe_compress(self.llm)
            # 压缩检查后上报上下文用量（压缩发生时环形会明显回落）
            try:
                yield self._context_usage_event(
                    just_compressed=self.context.compression_stats.get("rounds", 0) > _rounds_before
                )
            except Exception:
                pass

            # 2. 构建 LLM 输入
            messages = self.context.build_messages()
            if self.tool_auth_mode:
                # 按需授权：初始只暴露 request_tools 入口，
                # 申请过的工具组才会带上具体 schema —— 避免几十个工具
                # 全塞进 prompt 造成浪费，也避免 LLM 见到就想用。
                tool_schemas = self._authorized_tool_schemas()
            else:
                tool_schemas = self.tools.get_schemas()

            # 3. 调用 LLM（流式 + 弹性重试）— 实时逐字输出文本/思考内容
            llm_start = time.time()
            streamed_text = False       # 是否已通过流式 delta 输出过文本
            streamed_reasoning = False  # 是否已通过流式 delta 输出过思考
            response = None
            try:
                async for item in self._call_llm_stream_with_retry(
                    messages=messages,
                    tools=tool_schemas,
                    session_id=session_id,
                ):
                    if isinstance(item, dict):
                        _itype = item.get("type")
                        if _itype == "text_delta":
                            streamed_text = True
                            yield LoopEvent(type="text", content=item.get("content", ""))
                        elif _itype == "reasoning_delta":
                            streamed_reasoning = True
                            yield LoopEvent(type="reasoning", content=item.get("content", ""))
                        elif _itype == "retry":
                            # LLM 调用失败即将重试 — 通知前端展示 "重试中 (1/3)..."
                            yield LoopEvent(
                                type="retry",
                                content=f"LLM 调用失败，{item.get('delay', 0)}秒后重试（{item.get('attempt', 0)}/{item.get('max_retries', 0)}）",
                                tool_args={
                                    "attempt": item.get("attempt", 0),
                                    "max_retries": item.get("max_retries", 0),
                                    "delay": item.get("delay", 0),
                                    "error": item.get("error", ""),
                                },
                            )
                    else:
                        # 流结束，收到完整 ChatMessage（含累积的 tool_calls/usage）
                        response = item
            except RetryExhaustedError as e:
                yield LoopEvent(type="error", content=f"LLM 调用重试耗尽: {e}")
                if self.observability:
                    self.observability.record_request(session_id, time.time() - request_start, error=True)
                return
            except Exception as e:
                yield LoopEvent(type="error", content=f"LLM 调用失败: {e}")
                if self.observability:
                    self.observability.record_request(session_id, time.time() - request_start, error=True)
                return

            # 极端兜底：流式调用未返回完整 ChatMessage
            if response is None:
                yield LoopEvent(type="error", content="LLM 流式调用未返回完整响应")
                if self.observability:
                    self.observability.record_request(session_id, time.time() - request_start, error=True)
                return

            llm_duration = (time.time() - llm_start) * 1000
            # 该轮 LLM 调用的 token 用量（供 tool_start 事件携带 + 持久化）
            round_usage = response.usage or {}
            # P2-1：累计到本次对话总量（每轮只累加一次，避免 tool_start 多次携带导致重复计数）
            self._accumulate_tokens(turn_tokens, round_usage)
            # 可观测性：记录 LLM 调用
            if self.observability and round_usage:
                self.observability.record_llm_call(
                    session_id,
                    tokens_in=round_usage.get("prompt_tokens", 0),
                    tokens_out=round_usage.get("completion_tokens", 0),
                    duration_ms=llm_duration,
                )
            # 持久化 token 用量到 SQLite（供仪表盘统计）
            self._persist_token_usage(round_usage, session_id)

            # 4. 兜底：非流式 Provider 未通过 delta 输出 reasoning，补发完整思考内容
            #    （流式 Provider 的思考已通过 reasoning_delta 逐字 yield）
            if response.reasoning_content and not streamed_reasoning:
                yield LoopEvent(type="reasoning", content=response.reasoning_content)

            # 5. 判断 LLM 是否要调用工具
            if response.has_tool_calls:
                # 记录助手消息（含 tool_calls）
                tool_calls_openai = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in response.tool_calls
                ]
                self.context.add_assistant_message(response.content, tool_calls_openai)
                # 完整持久化：含 reasoning 思考内容 + 该轮 token 用量
                _round_total = round_usage.get("prompt_tokens", 0) + round_usage.get("completion_tokens", 0)
                self._persist_message(
                    "assistant", response.content, tool_calls_openai,
                    reasoning=response.reasoning_content or "",
                    tokens=_round_total,
                )

                # 该轮 token 用量（同一轮多个工具调用共享）
                round_tokens = {
                    "prompt": round_usage.get("prompt_tokens", 0),
                    "completion": round_usage.get("completion_tokens", 0),
                    "total": round_usage.get("prompt_tokens", 0)
                             + round_usage.get("completion_tokens", 0),
                }

                # 5. 执行工具（带反思修正）
                #    P1-1：本批次 >=2 个调用且全部为只读工具时并行执行（省时）；
                #    否则（单个调用 / 含写类或重任务）走原串行路径，行为完全不变。
                _calls = response.tool_calls
                if self._should_run_parallel(_calls):
                    # 预判去重命中数（仅用于 total_tool_calls 计数，与串行路径口径一致：
                    # 命中缓存的跳过执行不计数）
                    _pre_cached = sum(
                        1 for c in _calls if self._dedup_key(c) in _dedup_cache
                    )
                    async for _ev in self._run_tools_parallel(
                        _calls, round_tokens, _dedup_cache, session_id
                    ):
                        yield _ev
                    total_tool_calls += (len(_calls) - _pre_cached)
                    continue

                # 逐个执行工具（带反思修正）
                # 注意：不能重排调用顺序——add_tool_result 必须与 response.tool_calls
                # 同序，否则 tool_call_id→结果 乱序会让 LLM 报 400。
                # 授权时序问题由 _execute_tool_with_reflection 内的兜底处理。
                for call in response.tool_calls:
                    # 技能调用识别：load_skill 代表 AI 决定使用某个技能
                    skill_name = ""
                    if call.name == "load_skill":
                        skill_name = call.arguments.get("name", "")

                    yield LoopEvent(
                        type="tool_start",
                        tool_name=call.name,
                        tool_args=call.arguments,
                        content=self._format_tool_call(call.name, call.arguments),
                        tokens=round_tokens,
                        skill_name=skill_name,
                    )

                    # 去重检查：同一轮对话中，相同工具+相同参数只执行一次
                    args_key = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
                    dedup_key = f"{call.name}:{args_key}"
                    if dedup_key in _dedup_cache:
                        cached = _dedup_cache[dedup_key]
                        self.context.add_tool_result(call.id, call.name, cached)
                        self._persist_message(
                            "tool", cached,
                            tool_call_id=call.id,
                            tool_name=call.name,
                        )
                        yield LoopEvent(
                            type="tool_result",
                            tool_name=call.name,
                            content=f"[跳过重复调用] {cached}",
                        )
                        continue

                    # 工具执行期间挂接进度队列：长任务（索引/OCR/查重等）
                    # 通过 progress 参数上报进度，实时透传给前端
                    self._progress_queue = asyncio.Queue()
                    self.tools.set_progress_queue(self._progress_queue)
                    exec_task = asyncio.create_task(
                        self._execute_tool_with_reflection(call=call, session_id=session_id)
                    )
                    try:
                        while not exec_task.done():
                            try:
                                prog = await asyncio.wait_for(
                                    self._progress_queue.get(), timeout=0.5
                                )
                            except asyncio.TimeoutError:
                                continue
                            yield LoopEvent(
                                type="progress",
                                content=prog.get("message", ""),
                                tool_args={
                                    "tool": prog.get("tool", ""),
                                    "current": prog.get("current"),
                                    "total": prog.get("total"),
                                },
                            )
                        result = await exec_task
                    except asyncio.CancelledError:
                        # 客户端断开 → 取消仍在执行的工具，避免后台残留任务
                        if not exec_task.done():
                            exec_task.cancel()
                        raise
                    finally:
                        self.tools.set_progress_queue(None)
                        self._progress_queue = None

                    # 缓存成功的工具调用结果（使用完整 output，非截断 summary）
                    if result.success:
                        # 写类工具（写/编辑/删除文件）会改变后续读取结果：
                        # P3-1 精细化失效——仅清除与写入路径相关的缓存键，保留无关的
                        # 昂贵只读结果（其它文件的 read_file/parse_pdf、联网检索等）
                        if call.name in _WRITE_TOOLS:
                            self._invalidate_cache_for_write(
                                _dedup_cache, call.name, call.arguments
                            )
                        else:
                            _dedup_cache[dedup_key] = self._tool_result_text(result)

                    # 将完整结果加入 LLM 上下文（summary 会截断到 200 字符，导致 LLM 只能看到部分结果）
                    # FileOps 类工具把结果放在 data 字段（output 为空），需兜底取 data，
                    # 否则 LLM 收到空结果，表现为"看不见"工作空间内容
                    tool_output = self._tool_result_text(result) if result.success else f"错误: {result.error}"
                    self.context.add_tool_result(call.id, call.name, tool_output)
                    self._persist_message(
                        "tool", tool_output,
                        tool_call_id=call.id,
                        tool_name=call.name,
                    )

                    yield LoopEvent(
                        type="tool_result",
                        tool_name=call.name,
                        content=tool_output,
                    )
                    total_tool_calls += 1

                # 授权后重试：同批次"申请+使用"组合中被挂起的工具，
                # 此时授权已生效，真正执行一次并把结果补进上下文。
                for _dcall, _dres in await self._retry_deferred_auth_calls(session_id):
                    if _dres is None:
                        continue
                    _dtool_output = (
                        self._tool_result_text(_dres) if _dres.success
                        else f"错误: {_dres.error}"
                    )
                    self.context.add_tool_result(
                        _dcall.id, _dcall.name, _dtool_output
                    )
                    self._persist_message(
                        "tool", _dtool_output,
                        tool_call_id=_dcall.id, tool_name=_dcall.name,
                    )
                    yield LoopEvent(
                        type="tool_result",
                        tool_name=_dcall.name,
                        content=_dtool_output,
                    )
                    total_tool_calls += 1

                continue
            else:
                # 6. LLM 返回最终文本回复，循环结束
                self.context.add_assistant_message(response.content)
                # 完整持久化：含 reasoning 思考内容 + 该轮 token 用量
                _final_total = round_usage.get("prompt_tokens", 0) + round_usage.get("completion_tokens", 0)
                self._persist_message(
                    "assistant", response.content,
                    reasoning=response.reasoning_content or "",
                    tokens=_final_total,
                )
                # 兜底：非流式 Provider 未通过 delta 输出文本，补发完整回复
                # （流式 Provider 的文本已通过 text_delta 逐字 yield，此处不重复发送）
                if response.content and not streamed_text:
                    yield LoopEvent(type="text", content=response.content)

                # 可观测性：记录请求（在 done 之前完成，确保 done 后流可立即关闭）
                if self.observability:
                    self.observability.record_request(
                        session_id,
                        time.time() - request_start,
                    )
                    self.observability.record_tool_metrics(session_id, total_tool_calls)

                # v0.6.0 对话结束，保存会话摘要到长期记忆（在 done 之前完成，
                # 避免 done 事件后流关闭导致收尾任务被取消）
                # 会话摘要含 LLM 调用与向量化，放线程池避免阻塞事件循环
                try:
                    await asyncio.to_thread(self._save_session_memory)
                except Exception as e:
                    logger.warning("保存会话记忆失败: %s", e)

                # 最终上下文用量上报（含本轮助手回复）
                try:
                    yield self._context_usage_event()
                except Exception:
                    pass

                self._persist_context_usage()
                yield LoopEvent(type="done", tokens=turn_tokens)
                return

        # 超过最大轮数 — 不直接报错，让 LLM 基于已有上下文生成一条总结性回复
        summary = await self._generate_limit_summary(session_id, request_start)
        if summary:
            self.context.add_assistant_message(summary)
            self._persist_message("assistant", summary)
            yield LoopEvent(type="text", content=summary)
        else:
            # LLM 总结失败时降级为友好提示（非 error，避免前端显示为报错）
            fallback = (
                f"已达到最大工具调用轮数（{self.max_tool_rounds} 轮），"
                "我已完成大部分工作但未能完全收尾。"
                "请告诉我是否需要继续，或检查上方已完成的工具调用结果。"
            )
            yield LoopEvent(type="text", content=fallback)

        # 可观测性 + 记忆保存（在 done 之前完成，确保 done 后流可立即关闭）
        if self.observability:
            self.observability.record_request(session_id, time.time() - request_start)
        # 会话摘要含 LLM 调用与向量化，放线程池避免阻塞事件循环
        try:
            await asyncio.to_thread(self._save_session_memory)
        except Exception as e:
            logger.warning("保存会话记忆失败: %s", e)

        # 最终上下文用量上报（超轮数总结路径）
        try:
            yield self._context_usage_event()
        except Exception:
            pass

        self._persist_context_usage()
        yield LoopEvent(type="done", tokens=turn_tokens)

    async def _generate_limit_summary(self, session_id: str, request_start: float) -> str:
        """达到工具调用上限时，调用 LLM（不带工具）生成总结性回复

        让 AI 基于已完成的工具调用结果，给用户一个阶段性总结，
        而不是直接抛出"已达最大轮数"的报错。

        轻量重试 2 次（临时性错误如网络抖动时不至于直接降级为固定提示）。
        """
        messages = None
        last_error = None
        for attempt in range(1, 4):  # 首次 + 2 次重试
            try:
                if messages is None:
                    messages = self.context.build_messages()
                    # 追加一条提示，引导 LLM 收尾
                    messages.append({
                        "role": "user",
                        "content": (
                            "（系统提示：已达到工具调用轮数上限，无法再调用工具。）"
                            "请基于已完成的操作和已获取的信息，给出当前阶段的总结与下一步建议。"
                        ),
                    })
                response = await self.llm.achat_with_tools(messages=messages, tools=[])
                # 持久化这次总结调用的 token
                if response.usage:
                    self._persist_token_usage(response.usage, session_id)
                return response.content or ""
            except Exception as e:
                last_error = e
                logger.warning("生成轮数上限总结失败（第 %d 次尝试）: %s", attempt, e)
                if attempt < 3:
                    await asyncio.sleep(1.0 * (2 ** (attempt - 1)))
        logger.warning("生成轮数上限总结重试耗尽: %s", last_error)
        return ""

    def _authorized_tool_schemas(self) -> list[dict]:
        """按需授权模式下返回本轮可用的工具 schema。

        - `request_tools` 入口始终可见（否则无法申请任何工具）
        - 已授权工具组的具体工具 schema 才加入
        - 未授权的工具不出现在 schema 里 —— LLM 看不见，就不会误调
        """
        from sage.tools.tool_auth import REQUEST_TOOLS_SCHEMA, group_of

        schemas: list[dict] = [REQUEST_TOOLS_SCHEMA]
        authorized = self.tools.authorized_groups
        for tool in self.tools._tools.values():
            if tool.name == "request_tools":
                continue
            if group_of(tool.name) in authorized:
                schemas.append(tool.schema)
        return schemas

    def _persist_token_usage(self, usage: dict, session_id: str):
        """持久化 LLM 调用的 token 用量到 SQLite（供仪表盘统计）

        与 persist（对话历史持久化）解耦：多智能体协作的 worker 虽然
        persist=False（不写对话历史），其 Token 消耗仍需计入统计。
        """
        if not self.persist_token_usage or not usage:
            return
        try:
            store = get_store()
            store.record_token_usage(
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                conversation_id=self.conversation_id or "",
                session_id=session_id,
                model=getattr(self.llm, "model", ""),
            )
        except Exception as e:
            logger.warning("持久化 token 用量失败: %s", e)

    def _save_session_memory(self):
        """保存当前对话到长期记忆（会话摘要 + 语义索引）"""
        if not self.persist or not self._memory_orch:
            return
        try:
            msgs = []
            for m in self.context.history.messages:
                msgs.append({
                    "role": m.role,
                    "content": m.content,
                    "tool_name": m.name if hasattr(m, "name") else "",
                })
            self._memory_orch.on_conversation_end(
                conversation_id=self.conversation_id,
                messages=msgs,
            )
        except Exception as e:
            logger.warning("保存会话记忆失败: %s", e)

    async def _call_llm_stream_with_retry(
        self,
        messages: list,
        tools: list,
        session_id: str,
    ):
        """带弹性重试的流式 LLM 调用

        流式路径是 run() 中唯一的 LLM 调用入口：
          - 连接建立阶段（尚未产出任何 chunk）失败 → 指数退避重试
          - 已开始流式输出后失败 → 不重试（已 yield 的内容无法收回），直接抛出

        Yields:
            dict: {"type": "text_delta"|"reasoning_delta", "content": "..."}
            dict: {"type": "retry", "attempt": 当前重试次数, "max_retries": 最大重试次数,
                   "delay": 等待秒数, "error": 错误信息}  — 重试前通知调用方展示给用户
            ChatMessage: 流结束后的完整消息（最后产出）
        """
        retry_cfg = RetryConfig(max_retries=3, base_delay=1.0, max_delay=30.0)
        last_error = None
        started_streaming = False

        for attempt in range(retry_cfg.max_retries + 1):
            if self.circuit_breaker.is_open:
                raise RetryExhaustedError("断路器开启，拒绝 LLM 调用")

            try:
                async for item in self.llm.achat_with_tools_stream(
                    messages=messages,
                    tools=tools,
                ):
                    # 首次产出片段即标记已开始流式（后续失败不再重试）
                    if isinstance(item, dict):
                        started_streaming = True
                    yield item

                self.circuit_breaker.record_success()
                self.resilience_tracker.record("llm_call", success=True)
                return

            except Exception as e:
                last_error = e

                # 已开始流式输出 → 无法重试（内容已发往客户端），记一次失败并抛出
                if started_streaming:
                    self.circuit_breaker.record_failure()
                    self.resilience_tracker.record("llm_call", success=False)
                    raise

                severity = classify_error(e)
                # 一次完整调用只在最终失败时记一次失败（而非每次重试尝试都记），
                # 避免单次调用内的 3 次重试就把断路器计数打满导致过早熔断
                if attempt >= retry_cfg.max_retries or severity in (ErrorSeverity.PERMANENT, ErrorSeverity.FATAL):
                    self.circuit_breaker.record_failure()
                    self.resilience_tracker.record("llm_call", success=False)
                    raise RetryExhaustedError(
                        f"LLM 调用重试 {retry_cfg.max_retries} 次后仍失败: {e}"
                    ) from e

                delay = min(
                    retry_cfg.base_delay * (retry_cfg.backoff_multiplier ** attempt),
                    retry_cfg.max_delay,
                )
                if retry_cfg.jitter:
                    import random
                    delay *= (0.5 + random.random())
                # 通知调用方即将重试（供前端展示 "重试中 (1/3)..."）
                yield {
                    "type": "retry",
                    "attempt": attempt + 1,
                    "max_retries": retry_cfg.max_retries,
                    "delay": round(delay, 1),
                    "error": str(e)[:200],
                }
                await asyncio.sleep(delay)

        raise RetryExhaustedError(f"LLM 调用异常: {last_error}") from last_error

    async def _retry_deferred_auth_calls(self, session_id: str) -> list[tuple]:
        """重试因等待授权而挂起的工具调用。

        场景：LLM 在同一批 tool_calls 里既调用 request_tools 又调用某个工具
        （"申请 + 使用"的组合意图）。执行顺序上未授权工具可能先被检查，
        此时挂起它；等授权申请执行完、授权生效后再真正执行一次。
        """
        pending = getattr(self, "_deferred_auth_calls", None)
        if not pending:
            return []
        self._deferred_auth_calls = []
        results: list[tuple] = []
        for call in pending:
            if not self.tools.is_authorized(call.name):
                # 仍未授权（申请失败或组名不对）→ 保持拦截提示
                results.append((call, None))
                continue
            try:
                r = await self._execute_tool_with_reflection(call=call, session_id=session_id)
                results.append((call, r))
            except Exception as e:
                logger.warning("授权后重试工具异常（已隔离）: %s", e)
                results.append((call, None))
        return results

    async def _execute_tool_with_reflection(self, call, session_id: str):
        """执行工具并触发反思修正（v0.5.0 新增）

        流程:
          1. 执行工具
          2. 记录结果到反思引擎
          3. 分析结果 → 决定是否需要修正
          4. 如需要且未超过重试上限 → 重新执行
        """
        tool_start = time.time()

        # 按需授权拦截：未授权的工具不允许执行（防止 LLM 幻觉调用未申请的工具）
        # request_tools 是授权入口本身，永远放行（否则无法申请任何工具）
        if (
            self.tool_auth_mode
            and call.name != "request_tools"
            and not self.tools.is_authorized(call.name)
        ):
            from sage.tools.tool_auth import NO_AUTH_HINT, TOOL_GROUPS

            # 同批次里若 LLM 同时申请了工具组（request_tools），本次调用是
            # "申请 + 使用"的组合意图——等授权申请执行完再放行本工具，
            # 否则会被拦成"未授权"，导致 LLM 反复重试申请（纯浪费）。
            pending = getattr(self, "_pending_auth_request", None)
            if pending is not None and pending is not call:
                if not hasattr(self, "_deferred_auth_calls"):
                    self._deferred_auth_calls = []
                self._deferred_auth_calls.append(call)
                result = ToolResult(
                    success=False,
                    output=(
                        "已收到同批次的工具授权申请，本调用将在授权完成后自动重试。"
                    ),
                    error="待授权",
                    metadata={"deferred": True},
                )
                return result

            groups = "、".join(
                f"{gid}({desc})" for gid, (desc, _n) in TOOL_GROUPS.items()
            )
            result = ToolResult(
                success=False,
                output=NO_AUTH_HINT.format(name=call.name, groups=groups),
                error=f"工具「{call.name}」未授权，需先调用 request_tools 申请",
            )
            if self.observability:
                self.observability.record_tool_call(
                    tool_name=call.name,
                    args=call.arguments,
                    duration_ms=0,
                    success=False,
                    result_summary="",
                    error=result.error,
                )
            return result

        # 首次执行
        if call.name == "request_tools":
            # 标记本批次的授权申请——同批次里"申请+使用"的其他工具据此延后放行
            self._pending_auth_request = call
        result = await self.tools.execute(call)
        if call.name == "request_tools":
            self._pending_auth_request = None
        tool_duration = (time.time() - tool_start) * 1000

        # 可观测性：记录工具调用
        if self.observability:
            self.observability.record_tool_call(
                tool_name=call.name,
                args=call.arguments,
                duration_ms=tool_duration,
                success=result.success,
                result_summary=result.summary if result.success else "",
                error=result.error if not result.success else "",
            )

        # 无反思引擎或结果成功 → 直接返回
        if not self.reflection_engine:
            return result

        # 授权类调用不进反思流程：
        # - request_tools 申请成功无需"反思修正"，失败重试也只是重复申请，纯浪费
        # - 未授权拦截是策略性拒绝，重试无意义
        if call.name == "request_tools" or not result.success and "未授权" in (result.error or ""):
            return result

        # 记录上下文
        self.reflection_engine.record(ReflectionContext(
            step=len(self.reflection_engine._contexts) + 1,
            tool_name=call.name,
            tool_args=call.arguments,
            result=result.summary,
            success=result.success,
            error=result.error,
            timestamp=time.time(),
        ))

        # 反思分析
        reflection = self.reflection_engine.reflect(
            tool_name=call.name,
            result=result.summary,
            success=result.success,
            error=result.error,
        )

        if not reflection.needs_correction:
            # 如果不需修正但有建议，将建议附加到工具结果中
            # （不能单独添加 assistant 消息，否则在多 tool_calls 场景下会破坏
            #   tool_calls → tool results 的消息顺序，导致 LLM 400 错误）
            if reflection.suggestion and result.success:
                result.output = f"{result.output}\n\n[反思建议] {reflection.suggestion}"
            return result

        # 需要修正 → 最多重试 2 次
        for retry_idx in range(2):
            await asyncio.sleep(0.5 * (retry_idx + 1))  # 短暂等待

            retry_start = time.time()
            retry_result = await self.tools.execute(call)
            retry_duration = (time.time() - retry_start) * 1000

            if self.observability:
                self.observability.record_tool_call(
                    tool_name=f"{call.name}(retry{retry_idx + 1})",
                    args=call.arguments,
                    duration_ms=retry_duration,
                    success=retry_result.success,
                )

            if retry_result.success:
                return retry_result

        return result  # 返回最后一次结果

    async def _run_tools_parallel(self, calls, round_tokens, dedup_cache, session_id):
        """并行执行一批只读工具调用（P1-1）。

        调用方保证：len(calls) >= 2 且全部命中 _PARALLELIZABLE_TOOLS（只读、无副作用、
        无进度上报）。设计要点：

          - 并发执行：asyncio.gather 同时跑所有未命中缓存的调用，墙钟时间从"求和"
            降为"取最大"（如并行读 3 个文件 / 3 个联网检索）。
          - 事件顺序：先静默并发执行，全部完成后按【原序】成对发 tool_start→tool_result。
            前端 useChat.js 把 tool_result 附加到"最后一个 tool 卡片"（位置配对），
            严格交替的 start→result 保证配对正确，无需改动前端。
          - 上下文顺序：add_tool_result 按原序调用，与 response.tool_calls 一致，
            避免 tool_call_id→结果 乱序导致 LLM 400（见 _execute_tool_with_reflection 注释）。
          - 去重：命中 dedup_cache 的直接复用；执行成功的只读结果写回缓存
            （只读工具不清空缓存 —— 写类工具不会进入并行批次）。
          - 容错：单个工具异常经 gather(return_exceptions=True) 隔离，
            仍为其 tool_call_id 生成错误结果，保证每个调用都有响应。
          - 持久化在主协程按序串行执行（_execute_tool_with_reflection 内无 SQLite 写），
            避免并发写库。

        Yields:
            LoopEvent: 与串行路径一致的 tool_start / tool_result 事件（按原序成对）。
        """
        # 1) 去重分流：命中缓存的复用，其余待并发执行
        cached_by_idx: dict[int, str] = {}
        to_run: list[tuple[int, object, str]] = []
        for idx, call in enumerate(calls):
            dedup_key = self._dedup_key(call)
            if dedup_key in dedup_cache:
                cached_by_idx[idx] = dedup_cache[dedup_key]
            else:
                to_run.append((idx, call, dedup_key))

        # 2) 并发执行未命中缓存的调用（无进度队列：白名单工具均不声明 progress 参数）
        #    按需授权模式下的两阶段执行：先把 request_tools 串行跑完完成授权，
        #    再并发跑其余工具——否则同一批里的其他工具可能先于授权完成而被拦截。
        exec_by_idx: dict[int, tuple] = {}
        if to_run:
            auth_calls = []
            other_calls = []
            for item in to_run:
                (auth_calls if item[1].name == "request_tools" else other_calls).append(item)

            async def _run_one(idx, call, dedup_key):
                r = await self._execute_tool_with_reflection(call=call, session_id=session_id)
                return idx, dedup_key, r

            # 阶段一：授权申请（串行，保证后续工具有效授权）
            if auth_calls:
                for idx, call, dedup_key in auth_calls:
                    try:
                        r = await self._execute_tool_with_reflection(call=call, session_id=session_id)
                        exec_by_idx[idx] = (r, dedup_key)
                    except Exception as e:
                        logger.warning("工具授权申请异常（已隔离）: %s", e)

            # 阶段二：其余工具并发执行
            if other_calls:
                gathered = await asyncio.gather(
                    *[_run_one(i, c, dk) for (i, c, dk) in other_calls],
                    return_exceptions=True,
                )
                for item in gathered:
                    if isinstance(item, BaseException):
                        logger.warning("并行工具执行异常（已隔离）: %s", item)
                        continue
                    idx, dedup_key, r = item
                    exec_by_idx[idx] = (r, dedup_key)

        # 2.5) 授权后重试：同批次"申请+使用"中被挂起的工具，
        #      此时授权已生效，重新执行并写回结果
        for _dcall, _dres in await self._retry_deferred_auth_calls(session_id):
            if _dres is None:
                continue
            _dkey = self._dedup_key(_dcall)
            for _i, (_ci, _cc, _ck) in enumerate(to_run):
                if _ci is _dcall:
                    exec_by_idx[_i] = (_dres, _dkey)
                    break

        # 3) 按原序成对发事件 + 写上下文 + 持久化 + 回填缓存
        for idx, call in enumerate(calls):
            yield LoopEvent(
                type="tool_start",
                tool_name=call.name,
                tool_args=call.arguments,
                content=self._format_tool_call(call.name, call.arguments),
                tokens=round_tokens,
                skill_name="",  # 白名单不含 load_skill
            )

            if idx in cached_by_idx:
                cached = cached_by_idx[idx]
                self.context.add_tool_result(call.id, call.name, cached)
                self._persist_message(
                    "tool", cached, tool_call_id=call.id, tool_name=call.name,
                )
                yield LoopEvent(
                    type="tool_result",
                    tool_name=call.name,
                    content=f"[跳过重复调用] {cached}",
                )
                continue

            entry = exec_by_idx.get(idx)
            if entry is None:
                # gather 中该任务抛异常的兜底：仍需为该 tool_call_id 生成响应
                tool_output = "错误: 工具并行执行异常"
                self.context.add_tool_result(call.id, call.name, tool_output)
                self._persist_message(
                    "tool", tool_output, tool_call_id=call.id, tool_name=call.name,
                )
                yield LoopEvent(
                    type="tool_result", tool_name=call.name, content=tool_output,
                )
                continue

            result, dedup_key = entry
            if result.success:
                dedup_cache[dedup_key] = self._tool_result_text(result)
            tool_output = (
                self._tool_result_text(result) if result.success
                else f"错误: {result.error}"
            )
            self.context.add_tool_result(call.id, call.name, tool_output)
            self._persist_message(
                "tool", tool_output, tool_call_id=call.id, tool_name=call.name,
            )
            yield LoopEvent(
                type="tool_result", tool_name=call.name, content=tool_output,
            )

    def _persist_message(
        self,
        role: str,
        content: "MessageContent",
        tool_calls: list[dict] = None,
        tool_call_id: str = "",
        tool_name: str = "",
        reasoning: str = "",
        tokens: int = 0,
    ):
        """持久化消息到 SQLite（失败不影响主流程）

        Args:
            content: 消息内容。多模态 content（list[dict]）只落库文本部分，
                图片以 [图片] 占位，避免把 base64 塞进数据库
            reasoning: 模型思考内容（reasoning_content），完整持久化 agent 回复
            tokens: 该消息对应的 token 用量（prompt+completion 总和）
        """
        if not self.persist:
            return
        try:
            store = get_store()
            tool_args = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else ""
            text_content = content_text(content)
            # 多模态消息：图片单独存 attachments 列，文本存 content
            attachments = ""
            img_parts = extract_attachments(content)
            if img_parts:
                attachments = json.dumps(img_parts, ensure_ascii=False)
            store.add_message(
                conversation_id=self.conversation_id,
                role=role,
                content=text_content,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_args=tool_args,
                tokens=tokens,
                reasoning=reasoning,
                attachments=attachments,
            )
            # 用首条用户消息自动设置对话标题
            if role == "user":
                store.update_conversation_title(self.conversation_id, text_content)
        except Exception as e:
            logger.warning("持久化消息失败 (role=%s): %s", role, e)

    def _format_tool_call(self, name: str, args: dict) -> str:
        """格式化工具调用用于展示"""
        args_str = ", ".join(f"{k}={v!r}" for k, v in args.items())
        return f"[工具 {name}]({args_str})"

    def restore_history_from_db(self):
        """从 SQLite 恢复历史消息到当前上下文（避免 AI 失忆）

        带 token 预算控制：从最新消息往前累计，超出预算（压缩触发阈值）
        的更早消息被丢弃，并在上下文开头插入系统提示。
        供多轮对话恢复（API 层与编排器 worker 共用）。
        """
        try:
            from sage.memory.store import get_store
            from sage.context.tokenizer import count_tokens
            store = get_store()
            msgs = store.get_messages(self.conversation_id, limit=500)
            if not msgs:
                return

            # 预算使用 Agent 已按当前模型动态计算的压缩触发阈值，
            # 与后续压缩触发逻辑保持一致，避免不同来源导致历史恢复上限漂移。
            budget = int(self.context.history.summary_trigger_tokens or 45000)

            # 从最新往前选，控制总 token 数在预算内
            selected: list[dict] = []
            used = 0
            omitted = 0
            for msg in reversed(msgs):
                content = msg.get("content") or ""
                tool_args_raw = msg.get("tool_args") or ""
                est = count_tokens(content) + count_tokens(tool_args_raw) + 4
                if used + est > budget and selected:
                    omitted += 1
                    continue
                selected.append(msg)
                used += est

            if omitted:
                self.context.add_user_message(
                    f"（系统提示：更早的 {omitted} 条历史消息因上下文长度限制未加载，"
                    "如需回顾请直接提问。）"
                )

            for msg in reversed(selected):  # 恢复为时间顺序
                role = msg.get("role")
                content = msg.get("content") or ""
                tool_name = msg.get("tool_name")
                tool_args_raw = msg.get("tool_args")
                tool_call_id = msg.get("tool_call_id")

                if role == "user":
                    # 多模态消息：把落库的 attachments（图片 part）重新挂回，
                    # 否则用户上一轮发过的图在这一轮就"失明"了
                    attachments_raw = msg.get("attachments") or ""
                    img_parts: list[dict] = []
                    if attachments_raw:
                        try:
                            parsed = json.loads(attachments_raw)
                            if isinstance(parsed, list):
                                img_parts = [p for p in parsed if isinstance(p, dict)]
                        except Exception:
                            img_parts = []
                    if img_parts:
                        parts: list[dict] = []
                        if content and "[图片]" not in content:
                            parts.append({"type": "text", "text": content})
                        parts.extend(img_parts)
                        self.context.add_user_message(parts)
                    else:
                        self.context.add_user_message(content)
                elif role == "assistant":
                    tool_calls = []
                    if tool_args_raw:
                        try:
                            tool_calls = json.loads(tool_args_raw)
                        except Exception:
                            pass
                    self.context.add_assistant_message(content, tool_calls if tool_calls else None)
                elif role == "tool":
                    self.context.add_tool_result(
                        tool_call_id=tool_call_id or "",
                        tool_name=tool_name or "",
                        result=content,
                    )
        except Exception as e:
            logger.warning("恢复历史消息失败 (conversation_id=%s): %s", self.conversation_id, e)

    @staticmethod
    def _tool_result_text(result) -> str:
        """提取工具结果的完整文本，供 LLM 上下文与去重缓存使用

        不同工具族返回字段约定不同：
          - paper_ops 等使用 output（可读文本）
          - file_ops 等使用 data（字符串）
        优先 output，为空时兜底取 data（与 ToolResult.summary 的取值逻辑对齐，
        但不截断），保证 LLM 能拿到完整结果。
        """
        if result.output:
            return result.output
        if isinstance(result.data, str) and result.data:
            return result.data
        if result.data not in ("", None, [], {}):
            try:
                return json.dumps(result.data, ensure_ascii=False)
            except (TypeError, ValueError):
                return str(result.data)
        return ""

    @staticmethod
    def _dedup_key(call) -> str:
        """构造工具调用去重键 "tool_name:args_json"（与 run() 串行去重逻辑一致）"""
        args_key = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
        return f"{call.name}:{args_key}"

    @staticmethod
    def _should_run_parallel(calls) -> bool:
        """P1-1 判定：本批次工具调用是否可并行执行。

        条件：>=2 个调用，且全部命中 _PARALLELIZABLE_TOOLS 只读白名单。
        混合批次（含写类/重任务/LLM 生成类）或单个调用 → False（走串行路径）。
        """
        return len(calls) >= 2 and all(
            c.name in _PARALLELIZABLE_TOOLS for c in calls
        )

    @staticmethod
    def _accumulate_tokens(acc: dict, usage: dict) -> None:
        """P2-1：把一轮 LLM 调用的 usage 累加到本次对话总量 acc（就地修改）。

        usage 形如 {"prompt_tokens": int, "completion_tokens": int}（OpenAI 口径）；
        acc 形如 {"prompt": int, "completion": int, "total": int}。缺失字段按 0 计。
        """
        p = usage.get("prompt_tokens", 0) or 0
        c = usage.get("completion_tokens", 0) or 0
        acc["prompt"] = acc.get("prompt", 0) + p
        acc["completion"] = acc.get("completion", 0) + c
        acc["total"] = acc.get("total", 0) + p + c

    def _normalize_cache_path(self, raw) -> str:
        """把工具路径参数归一化为可比较的绝对路径字符串（P3-1）。

        相对路径按 workspace 解析，再用 os.path.normpath 折叠 ../. 与冗余分隔符、
        os.path.normcase 统一大小写（Windows 路径大小写不敏感）。不触碰文件系统。
        """
        p = Path(str(raw))
        if not p.is_absolute():
            p = self.workspace / p
        return os.path.normcase(os.path.normpath(str(p)))

    def _invalidate_cache_for_write(self, cache: dict, tool_name: str, args: dict) -> None:
        """P3-1：写类工具成功后，精细化失效去重缓存（替代旧的 _dedup_cache.clear()）。

        仅失效真正可能被本次写入影响的条目，保留无关的昂贵只读结果：
          - 读文件内容类（read_file/parse_*/extract_*）：仅当缓存路径 == 写入路径时失效
          - list_dir：write_file(可能新建)/delete_file(删除)会改变目录列表 → 全部失效；
                     edit_file 仅改内容不动列表 → 不失效
          - 联网检索 / 纯文本类（search_*/web_*/format_references 等）：不读本地文件内容 → 保留
        任何解析异常都回退为全清（等同旧行为，安全兜底）。
        """
        try:
            raw = args.get("path") or args.get("file_path")
            written = self._normalize_cache_path(raw) if raw else None
            drop_list_dir = tool_name in _DIR_AFFECTING_WRITE_TOOLS
            for key in list(cache.keys()):
                name, sep, args_json = key.partition(":")
                if not sep:
                    continue
                if name == "list_dir":
                    if drop_list_dir:
                        del cache[key]
                    continue
                if name not in _FILE_CONTENT_READ_TOOLS:
                    continue
                if written is None:
                    # 写入路径未知（异常入参）→ 保守失效所有文件内容读取缓存
                    del cache[key]
                    continue
                try:
                    cached_args = json.loads(args_json)
                except (ValueError, TypeError):
                    continue
                if not isinstance(cached_args, dict):
                    continue
                cached_raw = cached_args.get("path") or cached_args.get("file_path")
                if cached_raw and self._normalize_cache_path(cached_raw) == written:
                    del cache[key]
        except Exception:
            cache.clear()


def create_agent(
    workspace: Optional[Path] = None,
    conversation_id: Optional[str] = None,
) -> AgentLoop:
    """创建 Agent 实例（工厂函数）

    所有 LLM 配置从 .env 读取（通过 config.get_config()）。
    默认启用工具按需授权（tool_auth_mode=True）——工具不一次性全给，
    由 Agent 按需申请工具组，避免不必要的调用与 Token 浪费。
    """
    return AgentLoop(
        workspace=workspace,
        conversation_id=conversation_id,
        tool_auth_mode=True,
    )
