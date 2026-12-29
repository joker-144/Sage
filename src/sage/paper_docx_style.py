"""Word 论文排版 — 让导出的 .docx 与页面「完整版论文」呈现一致

页面用的是：宋体正文、首行缩进 2 字符、两端对齐、标题分级（章/节/小节）、
【数据】占位符橙色高亮。而 python-docx 默认输出的是 Word 内置样式：
Calibri 正文、无缩进、蓝色 Heading 标题、占位符是普通文字 ——
两者观感差别很大。

本模块负责把这些样式落到 .docx 上：
  - 正文：中文宋体 + 西文 Times New Roman，小四(12pt)，行距 1.5，两端对齐，首行缩进 2 字符
  - 标题：中文黑体，按层级定字号（章16 / 节14 / 小节12），黑色加粗
  - 占位符：【数据】【指标N】等 → 橙色文字 + 浅橙底纹（与页面 data-mark 一致）
  - 表格：表头加粗 + 浅灰底 + 居中
  - 参考文献段落：悬挂缩进
"""
from __future__ import annotations

import re

# 与页面 .data-mark 样式一致：#f59e0b 文字 + rgba(245,158,11,.18) 底色
_MARK_TEXT = "F59E0B"
_MARK_FILL = "FEF3C7"

# 正文占位符：【数据】【指标1】【市州名称】等方括号占位
_PLACEHOLDER_RE = re.compile(r"(【[^】]{1,20}】|\[\s*数据\s*\]|\[\s*DATA\s*\])")

# 中文字体（正文 / 标题）
_BODY_CN_FONT = "宋体"
_BODY_EN_FONT = "Times New Roman"
_HEAD_CN_FONT = "黑体"
_HEAD_EN_FONT = "Times New Roman"

# 各级标题字号（pt）：H1=章 H2=节 H3=小节 H4+=更细
_HEAD_SIZES = {1: 16, 2: 14, 3: 12, 4: 12, 5: 12, 6: 12}
_BODY_SIZE = 12          # 小四
_LINE_SPACING = 1.5


def _set_run_font(run, cn_font: str, en_font: str, size_pt: float | None = None):
    """设置 run 的中西文字体

    python-docx 的 run.font.name 只设西文（w:ascii），中文需单独设
    w:eastAsia，否则 Word 里中文会回退到默认字体。
    """
    from docx.oxml.ns import qn

    run.font.name = en_font
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement

        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), en_font)
    rfonts.set(qn("w:hAnsi"), en_font)
    rfonts.set(qn("w:eastAsia"), cn_font)
    if size_pt:
        run.font.size = _pt(size_pt)


def _pt(value: float):
    from docx.shared import Pt

    return Pt(value)


def _shade_run(run, fill: str):
    """给 run 加底纹（Word 里 run 级底纹用 w:shd）"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    run._element.get_or_add_rPr().append(shd)


def _shade_cell(cell, fill: str):
    """给表格单元格加底纹"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    cell._tc.get_or_add_tcPr().append(shd)


def setup_page(doc):
    """设置页面为 A4 + 中文论文常用页边距

    python-docx 默认是 Letter(8.5×11 英寸)，中文论文规范要求 A4。
    页边距取上下 2.54cm、左右 3.17cm（Word 中文版默认值）。
    """
    from docx.shared import Cm

    for section in doc.sections:
        section.page_width = Cm(21.0)    # A4 宽
        section.page_height = Cm(29.7)   # A4 高
        section.top_margin = Cm(2.54)
        section.bottom_margin = Cm(2.54)
        section.left_margin = Cm(3.17)
        section.right_margin = Cm(3.17)


def setup_document_styles(doc):
    """设置文档默认样式（正文 Normal）"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    try:
        normal = doc.styles["Normal"]
    except KeyError:
        return
    normal.font.size = Pt(_BODY_SIZE)
    # 样式对象用 rPr 直接改（与 run 不同）
    rpr = normal.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), _BODY_EN_FONT)
    rfonts.set(qn("w:hAnsi"), _BODY_EN_FONT)
    rfonts.set(qn("w:eastAsia"), _BODY_CN_FONT)
    # 段落格式：1.5 倍行距、段前段后 0
    pf = normal.paragraph_format
    pf.line_spacing = _LINE_SPACING
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)


def style_paragraph(
    paragraph,
    *,
    indent_chars: float = 2.0,
    justify: bool = True,
    hanging: bool = False,
):
    """正文段落排版：首行缩进 2 字符 + 两端对齐"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    pf = paragraph.paragraph_format
    if hanging:
        # 参考文献：悬挂缩进（左缩进 2 字符，首行负缩进 2 字符）
        pf.left_indent = _pt(_BODY_SIZE * indent_chars)
        pf.first_line_indent = _pt(-_BODY_SIZE * indent_chars)
    else:
        pf.first_line_indent = _pt(_BODY_SIZE * indent_chars)
    if justify:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY


def style_heading(paragraph, level: int):
    """标题排版：黑体 + 分级字号 + 黑色（去掉 Word 默认的蓝色 Heading）"""
    size = _HEAD_SIZES.get(level, 12)
    for run in paragraph.runs:
        run.font.bold = True
        run.font.color.rgb = None
        from docx.shared import RGBColor

        run.font.color.rgb = RGBColor(0x00, 0x00, 0x00)
        _set_run_font(run, _HEAD_CN_FONT, _HEAD_EN_FONT, size)
    pf = paragraph.paragraph_format
    pf.space_before = _pt(12 if level <= 2 else 8)
    pf.space_after = _pt(6)
    pf.line_spacing = 1.4
    pf.first_line_indent = _pt(0)


def add_formatted_runs(paragraph, md: str, *, bold: bool = False, size_pt: float | None = None):
    """把 markdown 行内文本写入段落，处理加粗/占位符高亮

    - `**文字**` → 加粗
    - 【数据】等占位符 → 橙色文字 + 浅橙底纹（与页面一致）
    """
    from docx.shared import RGBColor

    text = str(md or "")
    # 先剥掉 markdown 标记，但保留分段边界以便还原加粗
    parts = re.split(r"(\*\*.+?\*\*)", text)
    for part in parts:
        if not part:
            continue
        is_bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        chunk = part[2:-2] if is_bold else part
        # 再按占位符切分
        for piece in _PLACEHOLDER_RE.split(chunk):
            if not piece:
                continue
            run = paragraph.add_run(piece)
            run.font.bold = bold or is_bold
            _set_run_font(run, _BODY_CN_FONT, _BODY_EN_FONT, size_pt)
            if _PLACEHOLDER_RE.fullmatch(piece):
                run.font.bold = True
                run.font.color.rgb = RGBColor(0xF5, 0x9E, 0x0B)
                _shade_run(run, _MARK_FILL)


def style_table(table):
    """表格排版：表头加粗 + 浅灰底 + 居中 + 中文字体"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    for r, row in enumerate(table.rows):
        for cell in row.cells:
            if r == 0:
                _shade_cell(cell, "F1F3F5")
            for para in cell.paragraphs:
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER if r == 0 else WD_ALIGN_PARAGRAPH.LEFT
                pf = para.paragraph_format
                pf.line_spacing = 1.2
                pf.space_before = _pt(1)
                pf.space_after = _pt(1)
                pf.first_line_indent = _pt(0)
                for run in para.runs:
                    run.font.bold = True if r == 0 else run.font.bold
                    _set_run_font(run, _BODY_CN_FONT, _BODY_EN_FONT, 10.5)
