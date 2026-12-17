"""一次性数据清洗脚本：修复历史成稿的竖排与过程性内容混入。

用法:
    python scripts/clean_draft.py <workspace_root> [conversation_id]

处理内容:
  1. 对每个章节正文做竖排归一化 + 元注释剔除；
  2. 剔除过程性章节（整合说明/本阶段总结/需要修改的章节/遗留风险…），
     并把残留的竖排残片标题（如 "第"）合并回完整标题；
  3. 重新渲染 paper.md。

原始文件会先备份为 *.bak_<时间戳>。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sage.paper_filter import is_agent_narrative, is_meaningless_title, strip_meta_comments
from sage.text_normalize import normalize_paper_text


def clean_project(papers_dir: Path) -> dict:
    """清洗单个对话的草稿目录，返回处理统计。"""
    meta_path = papers_dir / "paper_project.json"
    draft_path = papers_dir / "paper.md"
    stats = {"dir": str(papers_dir), "sections": 0, "removed_sections": 0, "repaired_titles": 0, "restored": 0}

    if meta_path.exists():
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        outline = payload.get("outline") or []
        material = payload.get("material") or {}

        cleaned_outline = []
        for sec in outline:
            key = str(sec.get("key", ""))
            title = str(sec.get("title", ""))
            content = str(sec.get("content", "") or "")
            new_content = strip_meta_comments(normalize_paper_text(content))

            # 残片标题修复："第" + 正文首行 "5章 讨论" → "第5章 讨论"
            if is_meaningless_title(title) and new_content:
                lines = new_content.split("\n")
                first = lines[0].strip() if lines else ""
                import re
                m = re.match(r"^(\d+\s*[章节])\s*(.*)$", first)
                if m:
                    merged = f"{title}{m.group(1)}".strip()
                    if m.group(2):
                        merged = f"{merged} {m.group(2)}"
                    title = merged
                    new_content = "\n".join(lines[1:]).strip()
                    stats["repaired_titles"] += 1

            # 过程性章节剔除
            is_proc = False
            if key == "_preamble":
                is_proc = is_agent_narrative(content)
            else:
                from sage.paper_project import _PROCEDURAL_TITLE_RE, _STRONG_PROCEDURAL_RE, _STD_OUTLINE_KEYS
                tw = int(sec.get("target_words", 0) or 0)
                if key not in _STD_OUTLINE_KEYS and tw <= 0:
                    t = title.strip()
                    is_proc = bool(_STRONG_PROCEDURAL_RE.match(t)) or bool(_PROCEDURAL_TITLE_RE.search(t))

            if is_proc:
                stats["removed_sections"] += 1
                continue

            if new_content != content:
                stats["sections"] += 1
            sec["title"] = title
            sec["content"] = new_content
            cleaned_outline.append(sec)

        # ── 第二步：从素材回填被工作说明覆盖成空白的标准章节 ──
        # 整理汇报员改写章题时，曾用"（原"第1章 绪论"，仅改章题…）"这类
        # 工作说明整体覆盖了「引言/相关工作/…」的正文，导致这些章节变空。
        # 素材（material.draft）里仍保留完整原文，这里据此回填。
        # 必须在净化之后执行——净化后空章节才暴露出来。
        restored = _restore_empty_sections_from_material(cleaned_outline, material)
        stats["restored"] = restored

        # ── 第三步：从素材补回完全缺失的章节 ──
        # 修订员改写章题时会覆盖部分章节（如 5.1—5.4 未落盘），
        # 素材（material.draft）里仍保留完整原文，这里按标题补回。
        restored_missing = _restore_missing_sections_from_material(cleaned_outline, material)
        stats["restored_missing"] = restored_missing

        # ── 第四步：用素材修正错位的章节边界 ──
        # 早期版本在「竖排未修复」时切分草稿，`### 1.4` 这类标题被拆成多行，
        # 切分点落在错误位置，导致「1.1 研究背景」里装着「1.4 技术路线」的正文。
        # 素材已横排、切分正确，这里按标题重新对齐内容。
        realigned = _realign_sections_from_material(cleaned_outline, material)
        stats["realigned"] = realigned

        # ── 第五步：按修正后的匹配逻辑重建章节内容 ──
        # 早期 _match_section_key 用「包含关系」匹配，会把
        # 「4.1 消费结构的现状描述」误配到「实验与结果」章，导致两者正文重复。
        # 这里用 PaperProject 的正确切分重新生成一遍章节正文。
        rebuilt = _rebuild_from_material(cleaned_outline, material)
        stats["rebuilt"] = rebuilt

        payload["outline"] = cleaned_outline

        # 备份后写回
        ts = time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(meta_path, meta_path.with_suffix(f".json.bak_{ts}"))
        meta_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 重新渲染 paper.md（与 PaperProject.read_draft 保持一致）
        parts = []
        for sec in cleaned_outline:
            c = str(sec.get("content", "") or "").strip()
            if not c:
                continue
            parts.append(f"## {sec.get('title', '')}\n\n{c}")
        draft = "\n\n".join(parts)
        if draft_path.exists():
            shutil.copy2(draft_path, draft_path.with_suffix(f".md.bak_{ts}"))
        draft_path.write_text(draft + "\n", encoding="utf-8")
        stats["draft_words"] = len(draft)

    return stats


def _material_sections(material: dict) -> dict[str, str]:
    """解析素材为 {标题: 正文}，标题同时登记去编号形式。"""
    source = material.get("draft") or ""
    if not source:
        return {}
    normalized = normalize_paper_text(source)

    import re
    blocks = re.split(r"(?m)^(#{2,4})\s+(.+?)\s*$", normalized)
    src_map: dict[str, str] = {}
    i = 1
    while i + 1 < len(blocks):
        title = blocks[i + 1].strip()
        body = blocks[i + 2].strip()
        i += 3
        if body:
            src_map.setdefault(title, body)
            # "第1章 引言" 同时登记为 "引言"，便于与标准大纲标题匹配
            stripped = re.sub(r"^第\s*[一二三四五六七八九十\d]+\s*章\s*", "", title)
            if stripped and stripped != title:
                src_map.setdefault(stripped, body)
    return src_map


def _rebuild_from_material(outline: list[dict], material: dict) -> int:
    """用 PaperProject 的正确切分逻辑重建章节正文。

    背景：早期 _match_section_key 用「包含关系」匹配，「4.1 消费结构的现状描述」
    会被误配到「实验与结果」章（因为该章标题被包含/包含它），导致章与节正文
    完全相同。现在匹配已改为「标题完全相同 → key 精确 → 包含关系」的优先级，
    这里用同一套逻辑重新切分素材，覆盖错配的正文。

    只覆盖「素材中存在同名章节」的正文，用户手写的新章节不受影响。

    Returns: 重建的章节数。
    """
    source = material.get("draft") or ""
    if not source or not outline:
        return 0

    import re
    import tempfile

    from sage.paper_project import PaperProject

    # 用现有 outline 的 key/title 构造一个临时 project（不含正文），
    # 让 PaperProject 用修正后的匹配逻辑切分素材
    tmp = Path(tempfile.mkdtemp())
    proj = PaperProject(workspace=tmp)

    from sage.paper_project import PaperSection
    proj.outline = [
        PaperSection(
            key=str(s.get("key", "")),
            title=str(s.get("title", "")),
            target_words=int(s.get("target_words", 0) or 0),
            content="",
        )
        for s in outline
    ]

    try:
        proj.parse_draft_to_sections(source)
    except Exception:
        return 0

    # 收集切分结果：key → 正文
    rebuilt = {s.key: s.content for s in proj.outline if s.content.strip()}

    fixed = 0
    for sec in outline:
        key = str(sec.get("key", ""))
        content = str(sec.get("content", "") or "")
        new_content = rebuilt.get(key)
        if new_content and new_content.strip() and new_content.strip() != content.strip():
            sec["content"] = new_content
            fixed += 1
    return fixed


def _realign_sections_from_material(outline: list[dict], material: dict) -> int:
    """用素材修正「章节边界错位」的章节。

    背景：早期版本在竖排未修复时切分草稿，`### 1.4` 这类标题被拆成多行，
    切分点落在错误位置——「1.1 研究背景」里装着「1.4 技术路线」的正文，
    章节首行残留 ".4技术路线" 之类的碎片。

    判据：章节正文首行形如 ".N" / ".N.M"（标题编号的残留片段）时，说明
    该章节的切分边界错了。用素材中同标题章节的正文替换。

    Returns: 修正的章节数。
    """
    src_map = _material_sections(material)
    if not src_map:
        return 0

    import re

    fixed = 0
    for sec in outline:
        content = str(sec.get("content", "") or "")
        if not content:
            continue
        first = content.split("\n")[0].strip()
        # 正文首行是残留的标题编号片段 → 边界错位
        if not re.match(r"^\.\d", first):
            continue
        title = str(sec.get("title", "")).strip()
        body = src_map.get(title)
        if body is None:
            # 去掉编号前缀再试
            stripped = re.sub(r"^\d+(?:\.\d+)*\s*[.、．\s]\s*", "", title)
            body = src_map.get(stripped)
        if body:
            sec["content"] = strip_meta_comments(body)
            fixed += 1
    return fixed


def _restore_missing_sections_from_material(outline: list[dict], material: dict) -> int:
    """从素材补回 outline 中完全缺失的章节（如 5.1—5.4 未落盘）。

    仅补「outline 里完全没有的编号型章节」（如 "5.1 消费结构差异的形成原因"），
    不动已存在的章节，避免覆盖用户后续编辑的内容。

    Returns: 补回的章节数。
    """
    src_map = _material_sections(material)
    if not src_map:
        return 0

    import re

    def _core(title: str) -> str:
        t = re.sub(r"^第\s*[一二三四五六七八九十\d]+\s*章\s*", "", title or "")
        t = re.sub(r"^\d+(?:\.\d+)*\s*[.、．\s]\s*", "", t)
        return t.strip()

    existing = {_core(s.get("title", "")) for s in outline}
    existing_keys = {s.get("key") for s in outline}
    restored = 0
    for title, body in src_map.items():
        core = _core(title)
        if not core or core in existing:
            continue
        # 只补编号型章节（N.M / N.M.K），不补普通段落标题
        if not re.match(r"^\d+(?:\.\d+)+", title):
            continue
        key = re.sub(r"[^a-zA-Z0-9_一-鿿]+", "_", title).strip("_")
        if not key or key in existing_keys:
            continue
        outline.append({
            "key": key,
            "title": title,
            "target_words": 0,
            "content": strip_meta_comments(body),
        })
        existing.add(core)
        existing_keys.add(key)
        restored += 1
    return restored


def _restore_empty_sections_from_material(outline: list[dict], material: dict) -> int:
    """用素材原文回填被覆盖成空白的章节，返回回填数量。

    场景：整理汇报员改写章题时用工作说明整体覆盖了「引言/相关工作/…」正文，
    素材（material.draft）里仍保留完整原文，这里按标题匹配回填。
    """
    src_map = _material_sections(material)
    if not src_map:
        return 0

    import re

    restored = 0
    for sec in outline:
        if (sec.get("content") or "").strip():
            continue
        title = str(sec.get("title", "")).strip()
        if not title:
            continue
        # 标题直接匹配，或去掉"第N章"前缀后匹配
        candidates = [title]
        stripped = re.sub(r"^第\s*[一二三四五六七八九十\d]+\s*章\s*", "", title)
        if stripped and stripped != title:
            candidates.append(stripped)
        for cand in candidates:
            body = src_map.get(cand)
            if body:
                sec["content"] = strip_meta_comments(body)
                restored += 1
                break
    return restored


def _clean_standalone_markdown(path: Path) -> dict:
    """清洗工作区根目录下的独立 markdown 成稿（如 论文定稿.md）。

    同样做竖排归一化 + 元注释剔除；文件名不含 paper/成稿/定稿 关键字时跳过，
    避免误改用户其他文档。
    """
    stats = {"file": path.name, "changed": False}
    if not path.exists():
        return stats
    if not any(k in path.name for k in ("paper", "成稿", "定稿")):
        return stats
    try:
        original = path.read_text(encoding="utf-8")
    except Exception:
        return stats
    cleaned = strip_meta_comments(normalize_paper_text(original))
    # 仅当有实质变化（剔除工作说明或还原竖排）才写回，
    # 避免只压缩空行这类无意义 diff
    if cleaned != original and not _only_blank_diff(original, cleaned):
        ts = time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, path.with_suffix(f"{path.suffix}.bak_{ts}"))
        path.write_text(cleaned, encoding="utf-8")
        stats["changed"] = True
    return stats


def _only_blank_diff(old: str, new: str) -> bool:
    """判断新旧文本的差异是否仅为空行增减。"""
    import re as _re
    a = _re.sub(r"\n+", "\n", old).strip()
    b = _re.sub(r"\n+", "\n", new).strip()
    return a == b


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0 if len(sys.argv) > 1 else 1
    ws = Path(sys.argv[1]).resolve()
    conv = sys.argv[2] if len(sys.argv) > 2 else None

    papers_root = ws / ".sage" / "papers"
    if not papers_root.exists():
        print(f"未找到草稿目录: {papers_root}")
        return 1

    targets = [papers_root / conv] if conv else sorted(
        [p for p in papers_root.iterdir() if p.is_dir()]
    )
    for d in targets:
        if not d.exists():
            print(f"跳过（不存在）: {d}")
            continue
        stats = clean_project(d)
        print(
            f"[{d.name}] 净化章节={stats['sections']} "
            f"剔除过程性章节={stats['removed_sections']} "
            f"修复残片标题={stats['repaired_titles']} "
            f"回填空章节={stats.get('restored', 0)} "
            f"成稿字数={stats.get('draft_words', 0)}"
        )

    # 工作区根目录下的独立成稿文件
    for name in ("论文定稿.md", "paper.md"):
        s = _clean_standalone_markdown(ws / name)
        if s["changed"]:
            print(f"[根目录] 已净化: {s['file']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
