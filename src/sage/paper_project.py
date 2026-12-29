"""
PaperProject — 论文写作共享草稿文档

解决多智能体协作中"前序产出被截断为 2000 字符残片"导致的全文一致性缺失问题。

设计目标:
  1. 大纲（章节树 + 各节目标字数）结构化持久化
  2. 每个角色 worker 的完整产出作为"素材"保存，不再截断
  3. 论文正文按大纲章节分节存储，下游可读全文或指定章节
  4. 最终渲染为工作空间根目录 paper.md，供用户查阅与导出

存储布局:
  - 运行态: 内存中的 outline / material / sections
  - 持久化: <workspace>/.sage/paper_project.json（结构化状态）
  - 成稿:   <workspace>/paper.md（最终渲染的 markdown）
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from sage.paper_filter import is_agent_narrative, is_meaningless_title, strip_meta_comments
from sage.text_normalize import normalize_paper_text

logger = logging.getLogger(__name__)

# 版本快照保留数量上限（超过自动淘汰最旧）
MAX_SNAPSHOTS = 20

# 大纲章节 key 与展示标题的规范映射（缺省 IMRaD 结构）
DEFAULT_OUTLINE = [
    {"key": "abstract", "title": "摘要", "target_words": 300},
    {"key": "introduction", "title": "引言", "target_words": 800},
    {"key": "related_work", "title": "相关工作", "target_words": 1000},
    {"key": "methodology", "title": "研究方法", "target_words": 1500},
    {"key": "experiment", "title": "实验与结果", "target_words": 2000},
    {"key": "discussion", "title": "讨论", "target_words": 1000},
    {"key": "conclusion", "title": "结论", "target_words": 500},
    {"key": "references", "title": "参考文献", "target_words": 0},
]

# 不同论文类型的差异化大纲（P2 研究类型识别）
OUTLINES_BY_TYPE = {
    "review": [
        {"key": "abstract", "title": "摘要", "target_words": 300},
        {"key": "introduction", "title": "引言", "target_words": 800},
        {"key": "progress", "title": "研究现状与进展", "target_words": 2500},
        {"key": "controversy", "title": "争议与挑战", "target_words": 1500},
        {"key": "future", "title": "总结与展望", "target_words": 800},
        {"key": "references", "title": "参考文献", "target_words": 0},
    ],
    "empirical": [
        {"key": "abstract", "title": "摘要", "target_words": 300},
        {"key": "introduction", "title": "引言", "target_words": 800},
        {"key": "literature", "title": "文献综述与假设提出", "target_words": 1200},
        {"key": "methodology", "title": "研究方法", "target_words": 1200},
        {"key": "data", "title": "数据与变量", "target_words": 800},
        {"key": "results", "title": "实证结果", "target_words": 1800},
        {"key": "discussion", "title": "讨论", "target_words": 1000},
        {"key": "conclusion", "title": "结论", "target_words": 500},
        {"key": "references", "title": "参考文献", "target_words": 0},
    ],
    "theoretical": [
        {"key": "abstract", "title": "摘要", "target_words": 300},
        {"key": "introduction", "title": "引言", "target_words": 800},
        {"key": "foundation", "title": "理论基础", "target_words": 1500},
        {"key": "model", "title": "理论模型", "target_words": 1500},
        {"key": "derivation", "title": "推导与证明", "target_words": 1500},
        {"key": "discussion", "title": "讨论", "target_words": 800},
        {"key": "conclusion", "title": "结论", "target_words": 500},
        {"key": "references", "title": "参考文献", "target_words": 0},
    ],
    "case": [
        {"key": "abstract", "title": "摘要", "target_words": 300},
        {"key": "introduction", "title": "引言", "target_words": 800},
        {"key": "background", "title": "案例背景", "target_words": 1000},
        {"key": "framework", "title": "分析框架", "target_words": 1000},
        {"key": "analysis", "title": "案例分析", "target_words": 2000},
        {"key": "discussion", "title": "讨论", "target_words": 1000},
        {"key": "conclusion", "title": "结论", "target_words": 500},
        {"key": "references", "title": "参考文献", "target_words": 0},
    ],
}


def get_outline_for_type(paper_type: str) -> list[dict]:
    """按论文类型返回默认大纲（未知类型回退 IMRaD）。"""
    return OUTLINES_BY_TYPE.get(paper_type, DEFAULT_OUTLINE)


# 全部标准大纲（默认 + 各论文类型）的 key 集合：用于在未持久化大纲设计信息时
# 识别正式论文章节（参考文献 target_words=0 也属于正式章节）。
_STD_OUTLINE_KEYS: set[str] = {s["key"] for s in DEFAULT_OUTLINE}
for _type_outline in OUTLINES_BY_TYPE.values():
    _STD_OUTLINE_KEYS.update(s["key"] for s in _type_outline)

# 过程性/元信息章节标题特征词：整理汇报员在整合时输出的「整合说明/交付说明/
# 成稿结构核查/合规要点/与旧版差异」等叙述不属于论文正文，审阅与导出时据此过滤。
#
# 注意：「差异」「记录」「说明」等词单独出现时极易误伤正常论文章节
# （如「消费结构差异的形成原因」「实验记录」「结果说明」），
# 因此这类宽泛词必须带上下文限定语（如"与旧版差异""修改说明"）才算命中；
# 只有明确的过程性短语才直接匹配。
_PROCEDURAL_TITLE_RE = re.compile(
    # 带上下文限定语的宽泛词
    r"(与旧版差异|新旧差异|版本差异|修订记录|修改记录|变更记录|差异说明"
    r"|记录说明|说明与|附注说明|整合说明|工作日志|流程说明|核查要点|合规要点"
    r"|结构核查|成稿核查|质量核查|自查结果|核查结论|核查报告"
    r"|交付说明|成稿说明|写作说明|修改说明|修订说明|审校报告|审校意见|审阅意见"
    r"|附录说明|图表清单|图表目录"
    # 明确的过程性短语
    r"|本阶段总结|本轮总结|阶段总结|需要修改|待修改|修改建议|修改的章节"
    r"|遗留风险|风险与下一步|下一步建议|后续建议|待办|待确认|存疑|尚待|遗留问题"
    # 写作流程产出的元文档（大纲规划说明、给后续修订的待办清单）
    r"|前置部分|后置部分|补充部分|写作提示|结构问题|定稿提示|供后续修订|供后续处理"
    r"|结构总览|章节总览|结构一览|章节一览"
    r"|致谢与声明)"
)

# 元文档内容特征：形如「**摘要**（约 400 字，含研究目的…）」的规划清单，
# 或「建议每章只保留一处导语」这类给后续修订的处置建议。
_PLANNING_CONTENT_RE = re.compile(
    r"(（约\s*\d+\s*字"        # 字数规划
    r"|建议每章|建议保留|建议删除|建议补充|处置建议|后续修订时"
    r"|本文档只用于|本节仅用于"
    r"|列出章节层级|标注该节承担|所辖表图)"
)

# 过程性章节的"强信号"：标题以这些词开头/结尾时，几乎必然是工作说明而非正文。
# 单独用上面的关键词表会误伤正常章节（如"研究风险与对策""实验记录"），
# 因此对这类易误判的标题额外要求：命中强信号词 且 不属于标准大纲章节。
_STRONG_PROCEDURAL_RE = re.compile(
    r"^(本阶段|本轮|需要修改|待修改|修改建议|遗留风险|风险与下一步|下一步建议"
    r"|后续建议|待办|待确认|存疑|尚待|遗留问题|交付说明|成稿说明|写作说明"
    r"|修改说明|修订说明|审校报告|审校意见|审阅意见|图表清单|图表目录)"
)

# 不参与「第 N 章」编号的独立章节：摘要置于正文之前，结论/参考文献置于之后，
# 它们不是「1.x / 2.x …」编号章节的父级。
_NON_NUMBERED_CHAPTER_KEYS = {"abstract", "conclusion", "references"}

# 论文前置/后置章节（摘要、参考文献、题目等）——它们排在正文之前或之后，
# 不参与「第 N 章」编号，也不能作为 1.x / 2.x 的父级。
_FRONT_BACK_TITLES = {
    "摘要", "abstract", "关键词", "keywords", "参考文献", "references",
    "致谢", "致谢与声明", "声明", "附录",
}

# 中文数字 → 阿拉伯数字（用于解析「第N章」）
_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
    "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12, "十三": 13,
    "十四": 14, "十五": 15, "十六": 16, "十七": 17, "十八": 18,
    "十九": 19, "二十": 20,
}


def _is_back_section(key: str, title: str) -> bool:
    """判断是否为论文后置章节（参考文献、致谢、附录等）——应排在正文之后"""
    k = (key or "").strip().lower()
    if k in ("references",):
        return True
    t = (title or "").strip().lower()
    for name in ("参考文献", "references", "致谢", "致谢与声明", "声明", "附录"):
        if t.startswith(name) and len(t) <= len(name) + 8:
            return True
    return False


def _parse_chapter_no(title: str) -> int | None:
    """从章节标题解析章序号

    支持「第3章 xxx」「第三章 xxx」「第 3 章」等写法，
    返回 None 表示标题里没有章序号。
    """
    if not title:
        return None
    m = re.search(r"第\s*([0-9]+|[零一二三四五六七八九十]+)\s*章", title)
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    # 中文数字（支持到「二十」级别）
    if raw in _CN_DIGITS:
        return _CN_DIGITS[raw]
    if raw.startswith("十"):
        rest = raw[1:]
        if len(rest) == 1 and rest in _CN_DIGITS:
            return 10 + _CN_DIGITS[rest]
    if len(raw) == 3 and raw[1] == "十":
        a, b = raw[0], raw[2]
        if a in _CN_DIGITS and b in _CN_DIGITS:
            return _CN_DIGITS[a] * 10 + _CN_DIGITS[b]
    return None


def _is_front_or_back_section(key: str, title: str) -> bool:
    """判断是否为论文前置/后置章节（摘要、参考文献、题目等）

    这些章节排在正文之前或之后，不参与「第 N 章」编号，
    也不能作为 1.x / 2.x 编号章节的父级。
    """
    k = (key or "").strip().lower()
    if k in ("_preamble", "abstract", "references"):
        return True
    t = (title or "").strip().lower()
    if t in _FRONT_BACK_TITLES:
        return True
    # 标题形如「摘要」「Abstract」带前后缀的（关键词/致谢等）
    for name in _FRONT_BACK_TITLES:
        if t.startswith(name) and len(t) <= len(name) + 8:
            return True
    return False

# 角色产出 → 素材 key（全文保存，供下游 worker 读取）
ROLE_MATERIAL_KEY = {
    "literature": "literature_review",
    "planner": "methodology_design",
    "coder": "draft",
    "consolidator": "draft",
    "debugger": "draft",
    "citation": "references",
    "reviewer": "review_report",
}


# 常见论文章节词表：用于判定竖排残片标题里"序号 + 章节名"的边界。
_COMMON_CHAPTER_NAMES = (
    "绪论", "引言", "前言", "概述", "绪论与文献综述",
    "文献综述", "相关工作", "研究现状", "国内外研究现状",
    "理论基础", "理论依据", "研究方法", "方法论", "研究设计",
    "数据与变量", "数据来源", "实证分析", "实验与结果", "实证研究",
    "结果与分析", "结果讨论", "讨论", "成因分析", "对策建议",
    "结论", "结论与展望", "总结", "总结与展望", "研究不足",
    "致谢", "参考文献", "附录",
)


def _split_chapter_name(text: str) -> tuple[str, str]:
    """把"N章 讨论正文段落。"拆成 ("讨论", "正文段落。")。

    以常见论文章节词表为边界：命中则该词为章节名，其后为正文；
    未命中则返回 ("", text) 表示不适用。
    """
    if not text:
        return "", ""
    for name in sorted(_COMMON_CHAPTER_NAMES, key=len, reverse=True):
        if text.startswith(name):
            return name, text[len(name):].lstrip()
    return "", text


def estimate_paper_cost(outline: list["PaperSection"]) -> dict:
    """根据大纲目标字数预估全文规模与 LLM 成本（生成前反馈给用户）。

    Returns:
        {"total_target_words", "section_count", "est_output_tokens", "est_llm_calls"}
    """
    total_words = sum(s.target_words for s in outline)
    section_count = len([s for s in outline if s.target_words > 0])
    # 中文场景粗估：生成侧约 1 字符 ≈ 1 token
    est_output_tokens = total_words
    # LLM 调用次数粗估：每章撰写 + 大纲/计划/整理/引用/审校/修订等固定开销
    est_llm_calls = section_count + 6
    return {
        "total_target_words": total_words,
        "section_count": section_count,
        "est_output_tokens": est_output_tokens,
        "est_llm_calls": est_llm_calls,
    }


@dataclass
class PaperSection:
    """论文大纲中的一个章节"""
    key: str                     # 稳定标识，如 "introduction"
    title: str                   # 展示标题，如 "引言"
    target_words: int = 0        # 目标字数预算（0 = 不限制）
    content: str = ""            # 本节草稿内容

    @property
    def word_count(self) -> int:
        return len(self.content)


class PaperProject:
    """共享草稿文档 — 编排器内部唯一事实来源"""

    def __init__(
        self,
        workspace: Path,
        meta_path: Optional[Path] = None,
        draft_path: Optional[Path] = None,
    ):
        self.workspace = Path(workspace)
        self.outline: list[PaperSection] = []
        self.material: dict[str, str] = {}
        # 已锁定章节的 key 集合（审阅视图中用户锁定后不再被修订/改写覆盖）
        self.locked_sections: set[str] = set()
        # 最近一次参考文献真实性验证报告（citation_verify.to_dict() 的结果）
        self.citation_report: dict = {}
        # 元数据与成稿路径可注入（默认 .sage/paper_project.json 与 paper.md）
        self._meta_path = Path(meta_path) if meta_path else self.workspace / ".sage" / "paper_project.json"
        self._draft_path = Path(draft_path) if draft_path else self.workspace / "paper.md"

    # ── 大纲 ──

    def set_outline(self, sections: list[dict]):
        """设置大纲。sections 为 [{"key","title","target_words"}]，缺省字段自动补。

        缺 key 时用 title 派生 key；缺 title 时用 key 兜底；重复 key 去重。
        """
        normalized = []
        seen = set()
        for s in sections:
            key = str(s.get("key", "")).strip()
            title = str(s.get("title", "")).strip()
            if not key:
                key = self._slugify(title) if title else ""
            if not key or key in seen:
                continue
            seen.add(key)
            normalized.append(PaperSection(
                key=key,
                title=title or key,
                target_words=int(s.get("target_words", 0) or 0),
                content="",
            ))
        # 保留已存在的章节内容（大纲重设时不清空正文）
        old_content = {sec.key: sec.content for sec in self.outline}
        self.outline = normalized
        for sec in self.outline:
            sec.content = old_content.get(sec.key, "")
        return self.outline

    def get_outline(self) -> list[PaperSection]:
        return self.outline

    def outline_text(self) -> str:
        """大纲的紧凑文本表示，用于注入 worker prompt"""
        if not self.outline:
            return ""
        lines = ["论文大纲:"]
        for sec in self.outline:
            wc = f"（约 {sec.target_words} 字）" if sec.target_words else ""
            status = "已写" if sec.content else "待写"
            lines.append(f"- {sec.title} [{sec.key}] {wc} — {status}")
        return "\n".join(lines)

    def outline_progress(self) -> str:
        """大纲完成度摘要（已写/待写）"""
        if not self.outline:
            return "（未设置大纲）"
        done = sum(1 for s in self.outline if s.content.strip())
        return f"大纲进度: {done}/{len(self.outline)} 个章节已写"

    def missing_sections(self) -> list["PaperSection"]:
        """返回尚未撰写（有字数预算但内容为空）的章节。"""
        return [s for s in self.outline if s.target_words > 0 and not s.content.strip()]

    def missing_sections_text(self) -> str:
        """未完成章节的文本表示，供续写 prompt 引用。"""
        missing = self.missing_sections()
        if not missing:
            return "（所有章节均已完成）"
        lines = []
        for s in missing:
            wc = f"（约 {s.target_words} 字）" if s.target_words else ""
            lines.append(f"- {s.title} {wc}")
        return "\n".join(lines)

    # ── 素材（角色完整产出） ──

    def store_material(self, role: str, content: str):
        """保存角色的完整产出（不截断）。"""
        key = ROLE_MATERIAL_KEY.get(role, role)
        self.material[key] = content or ""

    def get_material(self, role: str) -> str:
        key = ROLE_MATERIAL_KEY.get(role, role)
        return self.material.get(key, "")

    def material_for(self, roles: list[str]) -> str:
        """拼接多个角色的完整产出，供下游 worker 读取全文。"""
        parts = []
        for role in roles:
            content = self.get_material(role)
            if content:
                parts.append(f"## {role} 的完整产出\n{content}")
        return "\n\n".join(parts)

    # ── 章节正文 ──

    def fill_section(self, key: str, content: str):
        """按 key 写入章节正文（key 不存在于大纲时自动补一节）。

        写入前做两步净化：
          1. 竖排归一化：LLM 在流式输出时可能把正文打散成"每行极短"的碎片，
             若原样保存，前端 marked(breaks:true) 会渲染成逐词竖排；
          2. 元注释剔除：移除混入正文的"（原"第1章 绪论"，仅改章题…）"这类
             写给用户看的工作说明，它们不属于论文正文。
        """
        content = normalize_paper_text(content or "")
        content = strip_meta_comments(content)
        for sec in self.outline:
            if sec.key == key:
                sec.content = content
                return
        # 大纲外的 key → 追加
        self.outline.append(PaperSection(key=key, title=key, content=content))

    def get_section(self, key: str) -> str:
        for sec in self.outline:
            if sec.key == key:
                return sec.content
        return ""

    def parse_draft_to_sections(self, markdown: str):
        """把带 `## 标题` 的 markdown 草稿按标题拆分，填入匹配的大纲章节。

        匹配规则: 标题包含大纲章节的 title 或 key；无法匹配的内容保留为
        "正文其他部分" 章节。这样撰写员按大纲输出后，正文即被结构化存储。

        切分前先做竖排归一化：LLM 竖排输出时 `## 标题` 会被拆成多行碎片，
        直接切分会导致标题识别失败、正文结构错乱。
        """
        if not markdown:
            return
        markdown = normalize_paper_text(markdown)
        blocks = re.split(r"(?m)^(#{2,4})\s+(.+?)\s*$", markdown)
        # blocks[0] 是第一个标题之前的内容
        preamble = blocks[0].strip()
        if preamble:
            self.fill_section("_preamble", preamble)
        i = 1
        while i + 1 < len(blocks):
            title = blocks[i + 1].strip()
            body = blocks[i + 2].strip()
            i += 3
            # 竖排拆分残留的标题碎片（如 "## 第" + 正文首行 "5章 讨论"）：
            # 标题无实义而正文首行是章标题续写时，合并回完整标题。
            title, body = self._repair_fragmented_title(title, body)
            key = self._match_section_key(title)
            if key is None:
                key = self._slugify(title)
                self._ensure_section(key, title)
            self.fill_section(key, body)

    @staticmethod
    def _repair_fragmented_title(title: str, body: str) -> tuple[str, str]:
        """修复被竖排拆散的标题：把正文首行的标题续写合并回标题。

        形态：`## 第` 后紧跟 `5章 讨论`——原本应是 `## 第5章 讨论`。
        仅当标题无实义（见 is_meaningless_title）且正文首行形如
        "N章 xxx" / "N节 xxx" 时才合并，避免误伤正常正文。

        章节名的边界用「常见论文章节词表」判定：命中词表则该词即章节名，
        其余部分仍是正文；未命中则整行按正文处理。
        """
        if not is_meaningless_title(title) or not body:
            return title, body
        lines = body.split("\n")
        if not lines:
            return title, body
        first = lines[0].strip()
        m = re.match(r"^(\d+\s*[章节])\s*(.*)$", first)
        if not m:
            return title, body

        name = m.group(2)
        # 用章节词表切出"章节名"与"正文"两段
        sec_name, remainder = _split_chapter_name(name)
        if not sec_name:
            return title, body
        merged = f"{title}{m.group(1)} {sec_name}".strip()
        rest = "\n".join([remainder] + lines[1:]).strip()
        return merged, rest

    def _match_section_key(self, title: str) -> Optional[str]:
        t = title.lower()
        # 优先级 1：标题完全相同（去空白后）——避免「4.1 消费结构的现状描述」
        # 被包含关系误配到「实验与结果」章。
        norm_title = re.sub(r"\s+", "", title)
        for sec in self.outline:
            if sec.title and re.sub(r"\s+", "", sec.title) == norm_title:
                return sec.key
        # 优先级 2：key 精确对应（key 由标题派生，如 "1_1_研究背景"）
        for sec in self.outline:
            if sec.key and sec.key.lower() == re.sub(r"[^a-z0-9_一-鿿]+", "_", t).strip("_"):
                return sec.key
        # 优先级 3：包含关系匹配
        for sec in self.outline:
            if sec.title and (sec.title in title or title in sec.title):
                return sec.key
            if sec.key and sec.key.lower() in t:
                return sec.key
        # 剥离标题序号/类型前缀后再匹配（如 "1 引言"、"一、引言"、"标题：xxx"），
        # 使撰写员输出的序号章节能归并到大纲结构，避免生成若干无意义的数字章节。
        stripped = self._strip_heading_prefix(t)
        if stripped and stripped != t:
            for sec in self.outline:
                if sec.title and (sec.title.lower() in stripped or stripped in sec.title.lower()):
                    return sec.key
                if sec.key and sec.key.lower() in stripped:
                    return sec.key
        return None

    @staticmethod
    def _strip_heading_prefix(text: str) -> str:
        """剥离标题开头的序号/类型前缀，如 '1 '、'1.'、'一、'、'第X章'、'标题：'、'图1'、'表2'。"""
        return re.sub(
            r"^(?:\d{1,3}[.、．]?\s*"
            r"|[一二三四五六七八九十]{1,4}[、.．]\s*"
            r"|第\s*[一二三四五六七八九十\d]+\s*[章节]\s*"
            r"|标题\s*[:：]\s*"
            r"|(?:图|表)\s*\d{1,3}\s*)",
            "", text, flags=re.IGNORECASE,
        ).strip()

    @staticmethod
    def _slugify(title: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", "_", title).strip("_")
        return slug or "section"

    def _ensure_section(self, key: str, title: str):
        if not any(s.key == key for s in self.outline):
            self.outline.append(PaperSection(key=key, title=title, content=""))

    # ── 全文与成稿 ──

    def full_text_sections(self) -> list[dict]:
        """返回带层级信息的完整论文章节列表（供「完整版论文」视图使用）。

        与 review_tree() 一样只含论文正文，但额外给出每个章节的 level
        （1=章，2=节，3=小节）与 parent（所属章的 key），便于前端按论文章节
        层级渲染整篇论文，并把「1.1 研究背景」这类节归到「引言」章之下。

        层级判定依据标题编号：
          - 「第N章 X」「N. X」      → level 1（章）
          - 「N.M X」「N.M.K X」    → level 2 / 3（节 / 小节）
          - 其余（摘要/参考文献等）  → level 1（独立成章）

        Returns:
            [{"key","title","content","level","parent","word_count"}]
        """
        raw: list[dict] = []
        for sec in self.outline:
            if self._is_non_academic_section(sec):
                continue
            content = normalize_paper_text(sec.content or "")
            content = strip_meta_comments(content)
            title = sec.title
            if is_meaningless_title(title) and content:
                title, content = self._repair_fragmented_title(title, content)
            if not title.strip():
                continue
            raw.append({
                "key": sec.key,
                "title": title.strip(),
                "content": content,
                "level": self._section_level(title),
                "word_count": len(content),
            })

        # 先去重（竖排修复可能产生同名副本，如「讨论」与「第5章 讨论」），
        # 再归组——否则去重替换会丢失 parent，导致子节脱离所属章。
        deduped = self._dedupe_chapters(raw)

        # 章节归组：把「1.1 / 1.2 …」这类节挂到对应的章（引言/相关工作/…）之下。
        # 依据：节的编号首段（N）→ 大纲中第 N 个正文章节。
        parents = self._assign_parents(deduped)
        for item in deduped:
            item["parent"] = parents.get(item["key"])
        return self._order_as_tree(deduped)

    @staticmethod
    def _order_as_tree(sections: list[dict]) -> list[dict]:
        """把平铺章节列表重排为树序（父章节在前，子章节紧随其后）

        outline 的原始顺序是「先列完所有章，再列所有节」，直接按它导出
        会得到「章全在前、节全在末尾」的错乱结构，与页面「完整版论文」
        的呈现不一致。

        这里按 parent 关系重建层级顺序：
          引言 → 1.1 → 1.2 → 1.3 → 1.4 → 相关工作 → 2.1 → …
        同一父级下的兄弟保持原有相对顺序；无 parent 的作为顶层。
        """
        by_key = {s["key"]: s for s in sections if s.get("key")}
        children: dict[str, list[dict]] = {}
        child_keys: set[str] = set()
        for s in sections:
            p = s.get("parent")
            if p and p in by_key and p != s["key"]:
                children.setdefault(p, []).append(s)
                child_keys.add(s["key"])

        ordered: list[dict] = []
        visited: set[str] = set()

        def emit(node: dict):
            key = node.get("key")
            if key in visited:
                return
            visited.add(key)
            ordered.append(node)
            for child in children.get(key, []):
                emit(child)

        # 顶层：无 parent，或 parent 不在列表里，也不是任何节点的子级
        tops = [s for s in sections if s["key"] not in child_keys]
        # 论文前置章节（题目/摘要）应排在正文之前 —— 大纲里它们有时被排在
        # 章之后（写作流程追加所致），直接按原序输出会得到「摘要在结论后」
        # 这种不符合论文结构的顺序。
        # 注意先判后置（参考文献等），「参考文献」同时命中前后置词表。
        back = [
            s for s in tops
            if _is_back_section(s.get("key", ""), s.get("title", ""))
        ]
        front = [
            s for s in tops
            if s not in back
            and _is_front_or_back_section(s.get("key", ""), s.get("title", ""))
        ]
        middle = [s for s in tops if s not in front and s not in back]

        for s in front + middle + back:
            emit(s)
        # 兜底：孤儿节点（parent 指向已消失的章节）也要输出，别丢内容
        for s in sections:
            if s["key"] not in visited:
                emit(s)
        return ordered

    def _dedupe_chapters(self, sections: list[dict]) -> list[dict]:
        """合并重复章节：竖排修复可能产生同名副本（如「讨论」与「第5章 讨论」）。

        判定：标题去掉「第N章」「N.」等编号前缀后同名，且正文内容相同或其一为空
        ——视为同一章的重复记录，保留正文更完整的一份。
        """
        def _core(title: str) -> str:
            t = re.sub(r"^第\s*[一二三四五六七八九十\d]+\s*章\s*", "", title or "")
            t = re.sub(r"^\d+(?:\.\d+)*\s*[.、．\s]\s*", "", t)
            return t.strip()

        by_core: dict[str, dict] = {}
        out: list[dict] = []
        for item in sections:
            c = _core(item["title"])
            if not c:
                out.append(item)
                continue
            prev = by_core.get(c)
            if prev is None:
                by_core[c] = item
                out.append(item)
                continue
            # 同名：保留正文更长的一份，短的并入长的
            if len(item["content"]) > len(prev["content"]):
                merged = prev["content"] + "\n\n" + item["content"]
                item["content"] = merged
                item["word_count"] = len(merged)
                by_core[c] = item
                # 用新章节替换列表中的旧章节，保持原有位置
                idx = out.index(prev)
                out[idx] = item
            else:
                # 内容完全相同 → 不重复拼接；否则把较短的一段并入
                if item["content"] and item["content"] not in prev["content"]:
                    merged = prev["content"] + "\n\n" + item["content"]
                    prev["content"] = merged
                    prev["word_count"] = len(merged)
        return out

    def _assign_parents(self, sections: list[dict]) -> dict[str, str]:
        """为编号型章节（level>=2）找出所属章的 key。

        以**编号**为主规则：节的编号首段 N（如 "1.1" 的 1）对应大纲中第 N 个
        正文章（引言=1、相关工作=2、研究方法=3、实验与结果=4、讨论=5…）。
        摘要/参考文献等独立章不参与编号。

        章序号的确定**优先解析标题里的「第N章」**（含中文数字）——
        大纲的 key 是 LLM 自由生成的（可能是 literature_review、research_design
        等自定义值），依赖固定 key 白名单会让这些章「掉出」编号表，
        导致 2.x 之类的节被归到错误的章下。解析不到序号时才回退到位置序号。

        仅当编号超出大纲章节范围时，才用标题语义兜底匹配
        （如大纲只有 3 章但出现「4.1 现状描述」，按"现状"归到实验与结果）。
        """
        # 章序号表：key → 章序号
        chapter_by_no: dict[int, str] = {}
        # 有字数预算的顶层章节（摘要/参考文献等前后置章除外）
        chapters: list[dict] = []
        for sec in self.outline:
            if (sec.target_words or 0) <= 0:
                continue
            if _is_front_or_back_section(sec.key, sec.title):
                continue
            chapters.append({"key": sec.key, "title": sec.title or ""})
        if not chapters:
            return {}

        # 1) 优先用标题里的「第N章」确定序号（不依赖 key）
        for idx, ch in enumerate(chapters):
            no = _parse_chapter_no(ch["title"])
            if no and no not in chapter_by_no:
                chapter_by_no[no] = ch["key"]
        # 2) 未解析到序号的章，按位置补进尚未占用的序号
        used = set(chapter_by_no.values())
        next_no = 1
        for ch in chapters:
            if ch["key"] in used:
                continue
            while next_no in chapter_by_no:
                next_no += 1
            chapter_by_no[next_no] = ch["key"]
            used.add(ch["key"])

        # 标题语义 → 大纲章节 key（仅作编号越界时的兜底）
        _SEMANTIC_RULES = [
            (("研究背景", "问题提出", "研究意义", "研究内容", "论文结构", "技术路线"), "introduction"),
            (("文献", "综述", "切入点", "述评"), "related_work"),
            (("理论依据", "模型与步骤", "指标体系", "数据来源"), "methodology"),
            (("现状描述", "预处理", "适用性", "公共因子", "因子旋转", "因子得分",
              "聚类分档", "稳健性", "实证", "实验与结果"), "experiment"),
            (("形成原因", "成因", "对策", "研究不足"), "discussion"),
        ]

        parents: dict[str, str] = {}
        by_chapter_no: dict[int, list[dict]] = {}
        for item in sections:
            if item["level"] < 2:
                continue
            title = item["title"]
            m = re.match(r"^(\d+)\s*\.", title)
            if not m:
                continue
            chapter_no = int(m.group(1))

            # 主规则：编号
            parent_key = None
            if chapter_no in chapter_by_no:
                parent_key = chapter_by_no[chapter_no]
            else:
                # 兜底：编号越界时按标题语义匹配
                for keywords, target_key in _SEMANTIC_RULES:
                    if any(k in title for k in keywords):
                        if any(c["key"] == target_key for c in chapters):
                            parent_key = target_key
                            break

            if parent_key and parent_key != item["key"]:
                parents[item["key"]] = parent_key
                by_chapter_no.setdefault(chapter_no, []).append(item)

        # 再把 level>=3 的小节挂到同编号前缀的父节之下
        # （如 "4.1.1" 挂到 "4.1" 之下，而不是直接挂到章）
        for chapter_no, items in by_chapter_no.items():
            level2 = [i for i in items if i["level"] == 2]
            for item in items:
                if item["level"] < 3:
                    continue
                m = re.match(r"^(\d+\.\d+)\s*\.", item["title"])
                if not m:
                    continue
                prefix = m.group(1)
                parent = next((p for p in level2 if p["title"].startswith(prefix)), None)
                if parent and parent["key"] != item["key"]:
                    parents[item["key"]] = parent["key"]
        return parents

    @staticmethod
    def _section_level(title: str) -> int:
        """按标题编号判定章节层级：1=章，2=节，3=小节。"""
        t = (title or "").strip()
        # 「第N章 X」→ 章
        if re.match(r"^第\s*[一二三四五六七八九十\d]+\s*章", t):
            return 1
        # 「N.M.K X」→ 小节；「N.M X」→ 节
        m = re.match(r"^(\d+(?:\.\d+)*)\s*[.、．\s]", t)
        if m:
            depth = m.group(1).count(".") + 1
            return min(depth, 3)
        # 「一、X」→ 章
        if re.match(r"^[一二三四五六七八九十]{1,4}\s*[、.．]", t):
            return 1
        return 1

    def read_draft(self) -> str:
        """渲染当前完整草稿（大纲顺序 + 未匹配的附加章节）

        跳过过程性/非论文正文章节（如整理汇报员的「本阶段总结」「需要修改的
        章节」「遗留风险与下一步建议」），成稿 paper.md 与审阅内容保持一致，
        只包含论文本身。
        """
        parts = []
        for sec in self.outline:
            if not sec.content.strip():
                continue
            if self._is_non_academic_section(sec):
                continue
            parts.append(f"## {sec.title}\n\n{sec.content.strip()}")
        return "\n\n".join(parts)

    def draft_word_count(self) -> int:
        return sum(s.word_count for s in self.outline)

    # ── 章节锁定 / 字数统计 ──

    def lock_section(self, key: str) -> bool:
        """锁定章节：锁定后 AI 改写/数据回填/自动修订不再覆盖该节。"""
        if not any(s.key == key for s in self.outline):
            return False
        self.locked_sections.add(key)
        self.save()
        return True

    def unlock_section(self, key: str) -> bool:
        """解锁章节。"""
        if key in self.locked_sections:
            self.locked_sections.discard(key)
            self.save()
            return True
        return False

    def is_locked(self, key: str) -> bool:
        return key in self.locked_sections

    def _is_non_academic_section(self, sec: "PaperSection") -> bool:
        """判断章节是否属于非论文正文（审阅/导出时过滤）。

        - _preamble 特殊保留（前端聚合到首章，导出时再处理）——但若其内容
          只是 Agent 的操作叙述（如"我先查看工作空间的当前状态…"），
          则属于思考过程，不进入成稿。
        - 标准大纲 key（默认 + 各论文类型）或设有字数预算的章节视为论文正文
        - 其余动态追加章节，标题含过程性特征词（整合说明/核查/差异/本阶段总结/
          需要修改的章节/遗留风险…）的过滤，否则视为正文保留（避免误伤 worker
          动态产出的正式章节）
        """
        if sec.key == "_preamble":
            return is_agent_narrative(sec.content or "")
        if sec.key in _STD_OUTLINE_KEYS or (sec.target_words or 0) > 0:
            return False
        title = (sec.title or "").strip()
        # 自动生成的章节目录（写作流程的中间产物，不属于论文正文）
        if title.replace(" ", "") in ("目录", "目次", "TableofContents", "Contents"):
            return True
        # 强信号：以工作流程性词开头的标题，几乎必然是过程性叙述
        if _STRONG_PROCEDURAL_RE.match(title):
            return True
        if _PROCEDURAL_TITLE_RE.search(title):
            return True
        # 内容特征：元文档（大纲规划说明 / 给后续修订的待办清单）
        content = sec.content or ""
        if content and _PLANNING_CONTENT_RE.search(content[:2000]):
            return True
        return False

    def review_tree(self) -> list[dict]:
        """审阅视图的章节树：key/title/content/字数/目标字数/锁定/占位符数。

        供前端「成稿审阅」页面展示逐节字数进度与状态。
        只返回论文正文章节；动态追加的非论文章节（整理汇报员的「整合说明/
        交付说明」等过程性叙述）不进入审阅与导出。

        读取时再次做竖排归一化与元注释剔除——兼容早于净化逻辑写入的历史
        草稿，确保审阅界面显示的永远是横排的纯论文正文。
        """
        from sage.paper_data import find_data_placeholders  # 局部导入避免循环依赖
        tree = []
        for sec in self.outline:
            if self._is_non_academic_section(sec):
                continue
            content = normalize_paper_text(sec.content or "")
            content = strip_meta_comments(content)
            title = sec.title
            # 存量草稿里可能残留竖排拆分出的残片标题（如 "第"），
            # 其正文首行往往是完整标题的续写，这里合并回完整标题。
            if is_meaningless_title(title):
                title, content = self._repair_fragmented_title(title, content)
            # 正文被元注释清空后仍有章节骨架（如"引言"只剩工作说明），
            # 保留条目让用户看到"本章待补"，而不是让章节凭空消失。
            placeholders = list(find_data_placeholders(content)) if content else []
            tree.append({
                "key": sec.key,
                "title": title,
                "content": content,
                "word_count": len(content),
                "target_words": sec.target_words,
                "locked": self.is_locked(sec.key),
                "data_placeholders": [
                    {"index": i, "context": p.context, "section_hint": p.section}
                    for i, p in enumerate(placeholders)
                ],
            })
        return tree

    # ── 持久化 ──

    def save(self):
        """保存结构化状态到 .sage/paper_project.json（失败不影响流程）"""
        try:
            self._meta_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "outline": [asdict(s) for s in self.outline],
                "material": self.material,
                "locked_sections": sorted(self.locked_sections),
                "citation_report": self.citation_report,
            }
            self._meta_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            logger.warning("PaperProject 状态保存失败: %s", e)

    def finalize(self) -> Path:
        """渲染最终草稿到 workspace/paper.md 并返回路径"""
        draft = self.read_draft()
        try:
            self._draft_path.write_text(draft + "\n", encoding="utf-8")
        except Exception as e:
            logger.warning("paper.md 写入失败: %s", e)
        self.save()
        return self._draft_path

    # ── 版本快照（修订/改写前自动存档，支持回滚） ──

    def _versions_dir(self) -> Path:
        """版本快照目录：与成稿同目录下的 versions/"""
        return self._draft_path.parent / "versions"

    def snapshot(self, reason: str = "") -> Optional[Path]:
        """把当前草稿完整状态存为一份版本快照（修订/改写前自动调用）。

        快照为结构化 JSON（含 outline 正文 / 素材 / 锁定 / 引用报告），
        恢复时能完整还原而不只是替换正文。超过 MAX_SNAPSHOTS 自动淘汰最旧。

        Returns:
            快照文件路径；失败（通常为写权限问题）返回 None，不影响主流程。
        """
        try:
            versions_dir = self._versions_dir()
            versions_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            # 同一秒内可能多次快照（如连续修订），追加毫秒序避免覆盖
            path = versions_dir / f"{ts}_{int(time.time() * 1000) % 1000}.json"
            payload = {
                "reason": reason,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "word_count": self.draft_word_count(),
                "outline": [asdict(s) for s in self.outline],
                "material": self.material,
                "locked_sections": sorted(self.locked_sections),
                "citation_report": self.citation_report,
            }
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self._prune_versions(versions_dir)
            return path
        except Exception as e:
            logger.warning("保存版本快照失败: %s", e)
            return None

    def _prune_versions(self, versions_dir: Path, keep: int = MAX_SNAPSHOTS):
        """保留最近 keep 个快照，淘汰更旧的"""
        try:
            files = sorted(versions_dir.glob("*.json"))
            for f in files[:-keep]:
                f.unlink()
        except Exception as e:
            logger.warning("清理旧版本快照失败: %s", e)

    def list_snapshots(self) -> list[dict]:
        """列出全部版本快照的元数据（新→旧），供「版本历史」面板展示。"""
        versions_dir = self._versions_dir()
        result: list[dict] = []
        if not versions_dir.exists():
            return result
        for f in sorted(versions_dir.glob("*.json"), reverse=True):
            try:
                payload = json.loads(f.read_text(encoding="utf-8"))
                result.append({
                    "id": f.stem,
                    "reason": payload.get("reason", ""),
                    "created_at": payload.get("created_at", ""),
                    "word_count": payload.get("word_count", 0),
                })
            except Exception:
                continue
        return result

    def restore_snapshot(self, version_id: str) -> bool:
        """恢复到指定版本快照（覆盖当前草稿并落盘）。

        带路径穿越防护：version_id 只接受 versions/ 目录内的合法文件名。

        Returns:
            True 表示恢复成功，False 表示快照不存在或损坏。
        """
        if not version_id or "/" in version_id or "\\" in version_id or ".." in version_id:
            return False
        versions_dir = self._versions_dir()
        path = versions_dir / f"{version_id}.json"
        if not path.exists() or not path.is_file():
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("读取版本快照失败: %s", e)
            return False
        outline_raw = payload.get("outline") or []
        self.outline = [
            PaperSection(
                key=str(s.get("key", "")),
                title=str(s.get("title", "")),
                target_words=int(s.get("target_words", 0) or 0),
                content=str(s.get("content", "") or ""),
            )
            for s in outline_raw
            if isinstance(s, dict) and (s.get("key") or s.get("title"))
        ]
        self.material = dict(payload.get("material") or {})
        self.locked_sections = set(payload.get("locked_sections") or [])
        self.citation_report = dict(payload.get("citation_report") or {})
        self.save()
        self.finalize()
        return True

    def export_latex(self, out_path=None, title: str = "") -> Path:
        """把当前草稿导出为 LaTeX 文件，返回路径。

        默认与草稿同目录（.sage/papers/{conversation_id}/paper.tex）——
        若写到工作空间根目录，下一轮对话的 Agent 用 list_dir/read_file
        就会把上一轮的论文当成素材读进去，干扰新对话。
        """
        from sage.paper_export import to_latex
        latex = to_latex(self.read_draft(), title=title or self._draft_path.stem)
        out = Path(out_path) if out_path else self._draft_path.parent / "paper.tex"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(latex, encoding="utf-8")
        return out

    def clear(self):
        self.outline = []
        self.material = {}

    def load(self) -> bool:
        """从磁盘加载上次草稿状态（跨会话持久草稿）。

        优先读结构化状态 .sage/paper_project.json；缺失或损坏时回退到解析
        paper.md（把带 `## 标题` 的正文按章节拆分）。

        Returns:
            True 表示成功加载到历史草稿，False 表示无历史可加载。
        """
        if self._meta_path.exists():
            try:
                payload = json.loads(self._meta_path.read_text(encoding="utf-8"))
                outline_raw = payload.get("outline") or []
                self.outline = [
                    PaperSection(
                        key=str(s.get("key", "")),
                        title=str(s.get("title", "")),
                        target_words=int(s.get("target_words", 0) or 0),
                        content=str(s.get("content", "") or ""),
                    )
                    for s in outline_raw
                    if isinstance(s, dict) and (s.get("key") or s.get("title"))
                ]
                self.material = dict(payload.get("material") or {})
                self.locked_sections = set(payload.get("locked_sections") or [])
                self.citation_report = dict(payload.get("citation_report") or {})
                if self.outline or self.material:
                    return True
            except Exception as e:
                logger.warning("PaperProject 状态加载失败，尝试从 paper.md 回退: %s", e)

        # 回退：无结构化状态时，从 paper.md 解析正文
        if self._draft_path.exists():
            try:
                md = self._draft_path.read_text(encoding="utf-8")
                if md.strip():
                    self.parse_draft_to_sections(md)
                    return True
            except Exception as e:
                logger.warning("从 paper.md 回退加载失败: %s", e)
        return False
