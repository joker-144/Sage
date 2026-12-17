"""
论文正文元注释过滤 — 把混入正文的"工作说明/操作备注"剔除。

背景：
  多智能体协作时，整理汇报员/修订员常在正文里留下过程性说明，例如：
    （原"第1章 绪论"，仅改章题；1.1—1.4 及正文不变。）
    （原"第2章 文献综述"，仅改章题；2.1—2.3 不变。）
    **此条为本次唯一尚未落盘的改动**，需补改
  这些是写给用户看的操作备注，不是论文正文，进入成稿审阅会污染阅读与导出。

本模块只处理**明确可判定**的形态，避免误伤论文中合法的引用、括注与
"研究风险""实验记录"等正常表述。
"""
from __future__ import annotations

import re

# ── 形态一：整段括注式工作说明 ──
# 形如：（原"第1章 绪论"，仅改章题；1.1—1.4 及正文不变。）
# 特征：以（原 / （原 开头，内容含"仅改""不变""已归位""待补""需补""落盘"
#       等操作动词，且不含论文性表述。
_META_PAREN_RE = re.compile(
    r"（\s*原\s*[“\"'‘][^）]{0,80}[”\"'’][^）]*"
    r"(?:仅改|不改|不变|已归位|待补|需补|未落盘|尚未落盘|落盘|保持原样|正文不变)"
    r"[^）]*）"
)

# ── 形态二：操作动词式独立备注句 ──
# 形如：**此条为本次唯一尚未落盘的改动**，需补改；5.1—5.4 不变。
_META_SENTENCE_RE = re.compile(
    r"^\s*(?:[-*>]\s*)?(?:\*\*)?"
    r"(?:此条|本条|该条|上一条|上一轮|本轮|以下|下列|以上)"
    r"[^。；\n]{0,60}?"
    r"(?:尚未落盘|未落盘|待补|需补|需改|待改|需同步改|需同步检查|请补|请改"
    r"|已列入并已处理|不得再出现|已被处理|仅保留|全部移出正文)"
    r"[^。\n]{0,60}[。；]?"
)

# ── 形态三：章节改名对照表式的括注 ──
# 形如：（"绪论"→"引言"）
_RENAME_PAREN_RE = re.compile(
    r"（\s*[“\"'‘][^”\"'’]{1,20}[”\"'’]\s*[→=＝>-]+\s*[“\"'‘][^”\"'’]{1,20}[”\"'’]\s*）"
)


def strip_meta_comments(text: str) -> str:
    """剔除正文中的工作说明/操作备注，返回净化后的正文。

    只处理明确可判定的形态；不匹配时原样返回。
    """
    if not text:
        return text

    lines = text.split("\n")
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue

        # 形态一 / 形态三：整行就是括注式工作说明 → 整行丢弃
        if _META_PAREN_RE.search(stripped) or _RENAME_PAREN_RE.search(stripped):
            # 但行内还夹着正常正文时，只摘掉括注本身，保留其余文字
            cleaned = _META_PAREN_RE.sub("", line)
            cleaned = _RENAME_PAREN_RE.sub("", cleaned)
            if cleaned.strip():
                out.append(cleaned)
            continue

        # 形态二：整行是操作备注句 → 整行丢弃
        if _META_SENTENCE_RE.match(stripped):
            continue

        # 行内嵌的形态一（正文中间夹带工作说明）→ 只摘掉括注本身
        cleaned = _META_PAREN_RE.sub("", line)
        if cleaned != line:
            line = cleaned

        out.append(line)

    result = "\n".join(out)
    # 清理因丢弃整行而留下的连续空行（最多压缩为 1 个空行）
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


# ── AI 叙述文本检测 ──
# 形如："我先查看工作空间的当前状态，并找到论文成稿文件。我先比对开题报告…"
# 这是 Agent 在调用工具前说的操作说明，属于思考过程而非论文正文。
_NARRATIVE_RE = re.compile(
    r"^\s*(?:我先|我接下来|我接着|我需要|我准备|我打算|让我|现在我|首先我|我将|我来"
    r"|我改为|我重建|我重新|我以|我根据|我按|我据此)"
)


def is_agent_narrative(text: str) -> bool:
    """判断文本是否为 Agent 的操作叙述（思考过程）而非论文正文。

    判据：多句以"我先/我接下来/让我/我将…"等第一人称操作动词开头，
    且全文不含论文结构特征（markdown 标题、列表、表格）。
    """
    if not text:
        return False
    s = text.strip()
    if not s:
        return False
    # 含明确的论文结构特征 → 是正文
    if re.search(r"(?m)^#{1,6}\s+", s):
        return False
    if re.search(r"(?m)^\s*([-*+]|\d+[.)])\s+", s):
        return False
    if "|" in s and re.search(r"(?m)^\s*\|", s):
        return False

    # 逐句检查：以第一人称操作动词开头的句子占比
    sentences = [x for x in re.split(r"[。！？；\n]", s) if x.strip()]
    if not sentences:
        return False
    narrative_count = sum(1 for x in sentences if _NARRATIVE_RE.match(x.strip()))
    # 叙述句占多数 → 判定为 Agent 思考过程
    return narrative_count >= 2 and narrative_count * 2 >= len(sentences)


# ── 标题残片检测 ──
# 竖排拆散标题后，若 `## 第` 与后续正文被切分到不同章节，会留下 title="第"
# 这类无意义章节。判据：标题过短且不含任何实义字符（仅剩序号/连接词）。
_MEANINGLESS_TITLE_RE = re.compile(r"^[\s第章节部分一二三四五六七八九十0-9.、（）()第]*$")


def is_meaningless_title(title: str) -> bool:
    """判断章节标题是否为竖排拆分留下的无意义残片（如 "第"、"5"、""）。"""
    if title is None:
        return True
    s = title.strip()
    if not s:
        return True
    if len(s) > 8:
        return False
    return bool(_MEANINGLESS_TITLE_RE.match(s))
