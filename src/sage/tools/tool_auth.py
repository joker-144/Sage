"""
工具按需授权 — Agent 必须先"申请"才能调用具体工具。

背景：
  原有实现把**全部 34 个工具**一次性塞进 LLM 的 function calling schema。
  后果：
    - 每次请求都携带全部工具定义（每个 schema 数十到数百 token），推高 prompt 成本；
    - LLM 面对庞大的工具集容易"看到就想用"，产生不必要的工具调用与 Token 浪费；
    - 与系统提示词里"高效工具使用""简单问答直接文本回复"的要求相矛盾。

机制：
  把工具按职责分为若干**工具组**（如「文件读写」「文献检索」「PDF解析」「联网搜索」…）。
  LLM 初始只能看到一个 `request_tools` 入口工具；调用它申请某个工具组后，
  该组的工具 schema 才会在**下一轮**进入 function calling 列表。

  - 未授权的工具调用会被拒绝，返回明确的"需先申请"提示，不产生真实副作用；
  - 授权在单轮对话内有效，避免每轮都要重新申请；
  - 简单问答（不申请任何工具）零工具 schema 开销。

这样 Agent 只在"确有必要"时才真正调用工具，符合"必要时才调用"的要求。
"""
from __future__ import annotations

from typing import Any

# 工具组定义：组名 → (中文描述, 该组包含的工具名)
# 工具名必须与 ToolEngine 中注册的名称一致；未列出的工具归入 "other" 组。
TOOL_GROUPS: dict[str, tuple[str, list[str]]] = {
    "file": (
        "读写工作空间文件（查看目录、读取/编辑/新建文档）",
        ["read_file", "write_file", "edit_file", "list_dir", "delete_file"],
    ),
    "literature": (
        "检索与索引本地文献库、插入引用、格式化参考文献",
        ["index_papers", "search_literature", "extract_references",
         "insert_citation", "format_references"],
    ),
    "document": (
        "解析 PDF / Word / LaTeX 文档、OCR 扫描件、提取元数据",
        ["parse_pdf", "parse_docx", "parse_latex", "extract_metadata",
         "ocr_document"],
    ),
    "writing": (
        "论文写作辅助（生成大纲、撰写段落、学术润色、逻辑检查、降AI痕迹、查重）",
        ["generate_outline", "write_paragraph", "polish_academic",
         "check_logic", "reduce_ai_pattern", "check_plagiarism"],
    ),
    "web": (
        "联网搜索与抓取网页、检索学术数据库（arXiv/Crossref/知网/语义学者）",
        ["web_search", "web_search_pro", "web_fetch", "search_scholar",
         "search_arxiv", "search_crossref", "search_semantic_scholar", "search_cnki"],
    ),
    "skill": (
        "查询与安装技能包",
        ["list_skills", "load_skill", "install_skill", "search_remote_skills"],
    ),
    "agent": (
        "创建自主子智能体",
        ["create_agent"],
    ),
}

# 申请工具的 schema（LLM 初始唯一可见的工具）
REQUEST_TOOLS_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "request_tools",
        "description": (
            "申请使用某组工具。当且仅当你确实需要该组能力时才调用——"
            "简单问答、知识解释、写作建议等不需要工具的任务请直接用文字回答，"
            "不要申请工具。调用后该组工具会在下一轮对你可用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "group": {
                    "type": "string",
                    "enum": list(TOOL_GROUPS.keys()),
                    "description": "要申请的工具组标识",
                },
                "reason": {
                    "type": "string",
                    "description": "申请理由（一句话说明为什么需要该组工具）",
                },
            },
            "required": ["group"],
        },
    },
}

# 未授权时调用工具的提示
NO_AUTH_HINT = (
    "工具「{name}」尚未授权。请先调用 request_tools 申请对应的工具组"
    "（{groups}），再调用该工具。确有必要才申请——不需要工具时请直接文字回答。"
)


def group_of(tool_name: str) -> str:
    """返回工具所属的组名；未登记的工具归入 'other'。"""
    for gid, (_desc, names) in TOOL_GROUPS.items():
        if tool_name in names:
            return gid
    return "other"


def describe_groups() -> str:
    """生成工具组清单（供 request_tools 的描述与系统提示词使用）。"""
    lines = []
    for gid, (desc, _names) in TOOL_GROUPS.items():
        lines.append(f"- `{gid}`：{desc}")
    return "\n".join(lines)
