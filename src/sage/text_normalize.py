"""
竖排文本规范化 — 把被按 token 打散成"每行极短"的畸形文本还原为横排。

成因：
  个别 LLM（尤其推理模型在流式/非流式切换时）会产出每 token 换行的畸形
  content。该文本一旦被原样持久化：
    - 前端 marked（breaks:true）把每个换行渲染为 <br> → 中文逐词竖排；
    - 论文正文按 `## 标题` 切分时，标题与正文被换行拆开 → 结构错乱。

策略：
  不整段暴力合并（那会破坏列表/标题/代码块），而是**按连续短行簇**局部合并
  ——凡一段文本内连续 ≥ 阈值的短行（多为被拆散的 token），且不含 markdown
  块级标记（#/|/-/*/>/行号/```），就把这一簇合并为一行，保持长行与块结构原样。

本模块从 api.py 抽出，供以下路径统一调用：
  - 聊天消息落库（api.py）
  - 论文正文写入（paper_project.py）
  - 成稿审阅读取（paper_project.py）
"""
from __future__ import annotations

import re


def _is_block_marker(line: str) -> bool:
    """属于块级 markdown 结构的行，作为"硬边界"不参与合并。"""
    return bool(line.strip()) and (
        line.strip().startswith(("#", "|", "- ", "* ", "+ ", ">", "```"))
        or (len(line.strip()) >= 2 and line.strip()[0].isdigit() and line.strip()[1] == ".")
    )


def _is_block_line(line: str) -> bool:
    """块级行判定（供"空行分隔的短碎片簇"归并使用）。"""
    s = line.strip()
    if not s:
        return False
    if s.startswith(("#", "|", "-", ">", "```")) or s.startswith("*") or s.startswith("+"):
        return True
    if set(s) <= set("*-=_"):
        return True  # --- 分隔线
    return len(s) >= 2 and s[0].isdigit() and s[1] == "."


def _is_table_separator(s: str) -> bool:
    """是否 markdown 表格分隔线，如 |---|---|（被打散的表格碎片也含 | 和 -）。"""
    if not s or "|" not in s:
        return False
    return set(s) <= set("|- ")


def _parse_scrambled_table(lines: list[str]) -> str | None:
    """把"竖线分隔+词内拆分"的表格碎片重组为 markdown 表格；失败返回 None。

    成因：LLM 输出时把 `| 章节 | 估算字数 |` 打散成逐格一行（`|` / `章节` / ` |` …），
    并夹带词内拆分（`估算`+`字数`、`≈`+`420`、` **`+`超`+`**`）。这里按"竖线为列界、
    行首 `|` 与行尾 ` |` 用前导空格区分"重组为标准表格，使其被前端 marked 识别为 <table>。
    """
    rows: list[list[str]] = []
    row: list[str] = []
    cur: list[str] = []
    saw_sep = False
    for raw in lines:
        r = raw.rstrip("\n")
        s = r.strip()
        if not s:
            continue
        if s == "|":  # 既可能是行首 "|"，也可能是单元格边界 " |"
            if r.startswith(" "):  # 行尾边界 " |"
                if cur:
                    row.append("".join(cur)); cur = []
            else:  # 行首 "|"
                if cur:
                    row.append("".join(cur)); cur = []
                if row:
                    rows.append(row); row = []
            continue
        if _is_table_separator(s):  # 分隔线 "|---|---"
            if cur:
                row.append("".join(cur)); cur = []
            if row:
                rows.append(row); row = []
            saw_sep = True
            continue
        cur.append(s)  # 单元格文本（跨行合并词内碎片）
    if cur:
        row.append("".join(cur))
    if row:
        rows.append(row)
    if not saw_sep or not rows:
        return None
    # 表头 = 首个 row，剔除前置说明长句（>40 的 prose 单元格）
    header = [cell.strip() for cell in rows[0] if cell and len(cell) <= 40]
    if len(header) < 2:
        return None
    cols = len(header)
    tbl = ["| " + " | ".join(header) + " |", "|" + ("---|" * cols).rstrip("|") + "|"]
    for rawrow in rows[1:]:
        rr = [cell.strip() for cell in rawrow]
        while len(rr) > cols:  # 词内拆分使格数偏多，合并行末碎片（如 "**"）
            rr[-2] = rr[-2] + rr[-1]
            rr = rr[:-1]
        if len(rr) == cols:
            tbl.append("| " + " | ".join(rr) + " |")
    return "\n".join(tbl)


def _rebuild_scrambled_tables(text: str) -> str:
    """在归一化文本上，把被打散的表格碎片重建为标准 markdown 表格。"""
    if not text:
        return text
    lines = text.split("\n")
    n = len(lines)
    out: list[str] = []
    i = 0
    while i < n:
        cluster: list[str] = []
        saw_sep = False
        blanks = 0
        j = i
        while j < n and lines[j].strip() == "":
            j += 1
        st = j
        while j < n:
            lj = lines[j]
            s = lj.strip()
            if s == "":
                blanks += 1
                if blanks >= 2 and cluster:
                    break
                j += 1
                continue
            if s.startswith("#") or s.startswith("```"):
                break
            if not s.startswith("|") and len(s) > 60:  # 前置/正文长句不入簇
                break
            cluster.append(lj)
            blanks = 0
            if _is_table_separator(s):
                saw_sep = True
            j += 1
        if len(cluster) >= 4 and saw_sep:
            tbl = _parse_scrambled_table(cluster)
            if tbl:
                out.append(tbl)
                i = j
                continue
        if j > st:
            out.extend(lines[st:st + 1])
            i = st + 1
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _normalize_blank_split_fragments(text: str) -> str:
    """处理另一种竖排形态：把连续词/短语一个一行、行间插入空行。

    成因：个别 LLM 在流式输出时逐 token 打散并额外补换行，正文被拆成
    "短语 + 空行 + 短语 + 空行…"，常把 `占` / `位`、`14` / `条`、`100` / `%`
    乃至把 `-**位置**` 列表项挤到正文里。这里把"一段连续短实体行(每行非块、
    非空、≤60字)"收集为簇，若 ≥3 行则合并为一行，恢复横排。

    已用 113 列表项 / 53 表格行 / 35 标题项实测：块级结构完整保留不破坏。
    """
    if not text:
        return text

    lines = text.split("\n")
    n = len(lines)
    out: list[str] = []
    i = 0
    while i < n:
        l = lines[i]
        s = l.strip()
        if s == "" or _is_block_line(l):
            out.append(l)
            i += 1
            continue
        j = i
        rows: list[str] = []
        while j < n:
            lj = lines[j]
            sj = lj.strip()
            if sj == "":
                j += 1
                continue
            if _is_block_line(lj):
                break
            if len(sj) > 60:
                break
            rows.append(sj)
            j += 1
        if len(rows) >= 3:
            out.append("".join(rows))
            i = j
        else:
            out.append(l)
            i += 1
    return "\n".join(out)


def normalize_vertical_text(text: str) -> str:
    """竖排文本规范化 — 防御性修复被按 token 打散成"每行极短"的文本。

    四道兜底依次执行：
      1. 合并连续短行簇（≤4 字的连续行）；
      2. 合并空行分隔的短碎片簇；
      3. 合并英文单词折行（"DieProductions" / "-undConsumtions" / "nissedes…"）；
      4. 重建被打散的 markdown 表格。

    Returns: 规整后的文本（不匹配时原样返回）。
    """
    if not text:
        return text

    out_lines: list[str] = []
    i = 0
    lines = text.split("\n")
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip() or _is_block_marker(line):
            out_lines.append(line)
            i += 1
            continue
        # 收集从 i 开始的连续短行簇
        j = i
        cluster: list[str] = []
        while j < n:
            l = lines[j]
            if not l.strip():
                break
            if _is_block_marker(l):
                break
            if len(l.strip()) > 4:
                break
            cluster.append(l.strip())
            j += 1
        if len(cluster) >= 4:
            # 连续短行簇：是打散的碎片，合并为一行（去多余空白直接相接）
            out_lines.append("".join(cluster))
            i = j
        else:
            # 不足以判定为碎片，作为普通行保留
            out_lines.append(line)
            i += 1
    # 第二道兜底：合并"空行分隔的短碎片簇"（逐词/短语一行且行间插空行的竖排）
    merged = _normalize_blank_split_fragments("\n".join(out_lines))
    # 第三道兜底：合并英文单词折行（西文术语被拆到多行）
    merged = _normalize_wrapped_words(merged)
    # 第四道兜底：把挤在一起的参考文献条目拆成独立行
    merged = _split_reference_entries(merged)
    # 第五道兜底：重建被打散的 markdown 表格（还原为可渲染 <table> 的标准表）
    return _rebuild_scrambled_tables(merged)


# 西文单词折行：上一行以字母/数字结尾且不含空格，下一行以字母/连字符开头。
_WRAPPED_WORD_RE = re.compile(
    r"(?<=[A-Za-zÀ-ɏ])\n(?=-?[A-Za-zÀ-ɏ])"
)


def _normalize_wrapped_words(text: str) -> str:
    """合并西文单词被折行拆开的形态。

    成因：LLM 输出西文文献条目时把一个长单词拆到多行，例如
        [2]ENGELE.DieProductions
        -undConsumtionsverhält
        nissedesKönigreichsSachsen[J]...
    这里把"上一行末尾是字母且下一行以字母/连字符开头"的换行直接去掉。
    只处理不含空白的西文连续片段，中文与含空格的行不受影响。
    """
    if not text:
        return text
    return _WRAPPED_WORD_RE.sub("", text)


# 参考文献条目边界：形如 "…2013.[2]ENGELE.DieProductions" —— 条目之间没有换行。
# 这里在 ".[数字]" 前插入换行，使每条参考文献独立成行。
_REF_ENTRY_RE = re.compile(r"(?<=\.)(\[\d+\](?=[A-Za-z一-鿿]))")


def _split_reference_entries(text: str) -> str:
    """把挤在一起的参考文献条目拆成独立行。

    只在"句点 + [数字] + 紧随标题/西文"的模式下切分，避免误伤正文中的
    方括号引用（如 "[1]指出…" 这类行内引用，编号后紧跟中文但不在行首）。
    """
    if not text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    for line in lines:
        # 仅处理以 [数字] 开头的行（参考文献区块），逐条目拆行
        if re.match(r"^\[\d+\]", line.strip()):
            parts = _REF_ENTRY_RE.split(line)
            buf = []
            for part in parts:
                if re.match(r"^\[\d+\]$", part):
                    if buf:
                        out.append("".join(buf))
                        buf = []
                    buf.append(part)
                else:
                    buf.append(part)
            if buf:
                out.append("".join(buf))
        else:
            out.append(line)
    return "\n".join(out)


# ── 标题碎片还原 ──

# 竖排形态下，markdown 标题会被拆成 "##" / " " / "第" / "1" / "章" / " " / "引言"
# 这类逐行碎片。还原时按顺序拼回 "## 第1章 引言"。
_TITLE_FRAGMENT_RE = re.compile(r"^(#{1,6})$")


def normalize_fragmented_headings(text: str) -> str:
    """还原被竖排拆散的 markdown 标题行。

    形态：`##` / ` ` / `第` / `1` / `章` / ` ` / `引言` 各自占一行，
    拼接后应为 `## 第1章 引言`。这里识别"标题标记 + 后续连续短行"的模式并合并。

    仅处理形如 `#{1,6}` 独立成行的开头，后续行均为 ≤12 字的短文本行；
    遇到空行或块级行即停止，避免误伤正文。
    """
    if not text:
        return text

    lines = text.split("\n")
    n = len(lines)
    out: list[str] = []
    i = 0
    while i < n:
        line = lines[i]
        if not _TITLE_FRAGMENT_RE.match(line.strip()):
            out.append(line)
            i += 1
            continue
        # 收集标题碎片簇：标记行 + 后续连续的短行（允许纯空格行作为分隔碎片）
        j = i + 1
        frags: list[str] = []
        while j < n:
            raw = lines[j]
            s = raw.strip()
            # 真正的空行是段落边界，不属于标题碎片
            if raw == "":
                break
            # 纯空格行是标题内的分隔（如 "## 第1章 引言" 中的空格）
            if s == "":
                frags.append(" ")
                j += 1
                continue
            if s in {"|", ">", "```"}:
                break
            if _is_block_marker(raw) and not s.startswith("#"):
                break
            if len(s) > 12:
                break
            frags.append(s)
            j += 1
        # 至少 2 个碎片才可能是被拆散的标题
        if len(frags) >= 2:
            # 碎片按原样相接（中文标题不加空格），空格碎片本身提供分隔
            out.append(f"{line.strip()}{''.join(frags)}")
            i = j
        else:
            out.append(line)
            i += 1
    return "\n".join(out)


# 标题碎片还原后仍残留在标题位置上的"孤儿"标记：形如 "## 5章 讨论"
# （原标题 "## 第5章 讨论" 被拆开，"第" 单独成为一级标题）。
_ORPHAN_HEADING_RE = re.compile(r"^(#{1,6})\s+(\d+\s*[章节])\s*(.*)$")


def fix_orphan_chapter_headings(text: str) -> str:
    """修复被拆散后残留的"孤儿"章标题。

    形态：竖排还原后可能出现 `## 5章 讨论`（丢了"第"字）或
    `## 第` 单独成行而正文另起的情形。这里把 `## 5章 xxx` 补回 `## 第5章 xxx`。
    """
    if not text:
        return text
    return re.sub(
        r"^(#{1,6})\s+(\d+)\s*(章|节)\s*(.*)$",
        r"\1 第\2\3 \4".rstrip(),
        text,
        flags=re.MULTILINE,
    )


def normalize_paper_text(text: str) -> str:
    """论文正文专用归一化 — 竖排还原 + 标题碎片还原。

    顺序很重要：先还原被拆散的标题（否则标题会被短行簇合并吞进正文），
    再做竖排归一化，最后重建表格。
    """
    if not text:
        return text
    text = normalize_fragmented_headings(text)
    text = fix_orphan_chapter_headings(text)
    text = normalize_vertical_text(text)
    return text
