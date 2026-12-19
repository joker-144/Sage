"""
工具按需授权的 A/B 实测：同一篇论文、同一模型、同一任务，
对比「改动前（全量工具）」与「改动后（按需授权）」的 Token 消耗与工具调用。

用法:
    python scripts/ab_tool_auth.py <workspace> <paper_md> "<任务>"
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sage.agent.loop import AgentLoop  # noqa: E402
from sage.tools.engine import ToolEngine  # noqa: E402


async def run_once(workspace: Path, task: str, auth_mode: bool, label: str) -> dict:
    """跑一轮对话，返回 token / 工具调用统计。"""
    tools = ToolEngine(workspace)
    agent = AgentLoop(
        workspace=workspace,
        tools=tools,
        tool_auth_mode=auth_mode,
        persist=False,
        persist_token_usage=False,   # 本脚本自己统计，不写库
    )

    stats = {
        "label": label,
        "auth_mode": auth_mode,
        "rounds": 0,
        "tool_calls": [],          # (工具名, 是否成功)
        "tool_calls_total": 0,
        "tool_calls_failed": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "llm_calls": 0,
        "elapsed": 0.0,
        "final_text": "",
        "error": "",
    }

    t0 = time.time()
    try:
        async for ev in agent.run(task):
            if ev.type == "text":
                stats["final_text"] += ev.content or ""
            elif ev.type == "tool_start":
                stats["tool_calls_total"] += 1
                stats["tool_calls"].append([ev.content or ev.tool_name or "?", None])
            elif ev.type == "tool_result":
                # 找到最近一条未标记的调用，补上结果
                for item in reversed(stats["tool_calls"]):
                    if item[1] is None:
                        item[1] = "成功" if (ev.content or "").startswith("成功") else "见内容"
                        break
    except Exception as e:
        stats["error"] = f"{type(e).__name__}: {e}"
    stats["elapsed"] = time.time() - t0

    # 从 observability 拿准确的 token 统计（按会话聚合）
    session_id = agent.conversation_id or "abtest"
    try:
        obs = agent.observability
        if obs is not None:
            rep = obs.get_session_report(session_id)
            stats.update({
                "prompt_tokens": rep.get("tokens_in", 0),
                "completion_tokens": rep.get("tokens_out", 0),
                "total_tokens": rep.get("total_tokens", 0),
                "llm_calls": rep.get("llm_calls", 0),
                "tool_calls_observed": rep.get("tool_calls", 0),
                "tool_success_rate": rep.get("tool_success_rate", 0),
            })
    except Exception as e:
        stats["obs_error"] = str(e)

    return stats


async def run_multi(workspace: Path, tasks: list[str], auth_mode: bool, label: str) -> dict:
    """连续跑多个任务，模拟多轮论文写作场景（工具授权状态在轮间保留）。"""
    tools = ToolEngine(workspace)
    agent = AgentLoop(
        workspace=workspace, tools=tools,
        tool_auth_mode=auth_mode, persist=False, persist_token_usage=False,
    )
    stats = {
        "label": label, "auth_mode": auth_mode, "rounds": 0,
        "tool_calls": [], "tool_calls_total": 0, "tool_calls_failed": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        "llm_calls": 0, "elapsed": 0.0, "final_text": "", "error": "",
    }
    t0 = time.time()
    session_id = agent.conversation_id or "abtest"
    try:
        for task in tasks:
            stats["rounds"] += 1
            async for ev in agent.run(task):
                if ev.type == "text":
                    stats["final_text"] += ev.content or ""
                elif ev.type == "tool_start":
                    stats["tool_calls_total"] += 1
                    stats["tool_calls"].append([ev.content or ev.tool_name or "?", None])
    except Exception as e:
        stats["error"] = f"{type(e).__name__}: {e}"
    stats["elapsed"] = time.time() - t0
    try:
        obs = agent.observability
        if obs is not None:
            rep = obs.get_session_report(session_id)
            stats.update({
                "prompt_tokens": rep.get("tokens_in", 0),
                "completion_tokens": rep.get("tokens_out", 0),
                "total_tokens": rep.get("total_tokens", 0),
                "llm_calls": rep.get("llm_calls", 0),
                "tool_calls_observed": rep.get("tool_calls", 0),
            })
    except Exception as e:
        stats["obs_error"] = str(e)
    return stats


def report(a: dict, b: dict) -> None:
    print()
    print("=" * 74)
    print(f"{'指标':<24}{'改动前(全量工具)':>20}{'改动后(按需授权)':>20}")
    print("-" * 74)
    rows = [
        ("LLM 调用次数", "llm_calls", "%d"),
        ("prompt tokens", "prompt_tokens", "%d"),
        ("completion tokens", "completion_tokens", "%d"),
        ("总 tokens", "total_tokens", "%d"),
        ("工具调用次数", "tool_calls_total", "%d"),
        ("失败/被拒调用", "tool_calls_failed", "%d"),
        ("耗时(秒)", "elapsed", "%.1f"),
    ]
    for name, key, fmt in rows:
        va, vb = a.get(key, 0), b.get(key, 0)
        print(f"{name:<24}{fmt % va:>20}{fmt % vb:>20}")
    print("-" * 74)
    if a.get("total_tokens"):
        saved = (a["total_tokens"] - b["total_tokens"]) / a["total_tokens"] * 100
        print(f"总 token 节省: {saved:.1f}%")
    if a.get("prompt_tokens"):
        saved = (a["prompt_tokens"] - b["prompt_tokens"]) / a["prompt_tokens"] * 100
        print(f"prompt token 节省: {saved:.1f}%")
    print("=" * 74)


def main() -> int:
    if len(sys.argv) < 4:
        print(__doc__)
        return 1
    workspace = Path(sys.argv[1]).resolve()
    paper = Path(sys.argv[2]).resolve()
    task = sys.argv[3]

    # 构造任务：让 Agent 真实读文件 + 分析
    full_task = (
        f"请阅读工作空间的论文定稿文件「{paper.name}」，"
        "然后完成以下任务：\n"
        "1. 概括这篇论文的研究主题与主要结论；\n"
        "2. 指出正文中【数据】占位符的大致数量；\n"
        "3. 用一段话评价其结构是否完整。\n"
        "请直接给出结论，不要把全文复制一遍。"
    )
    # 场景选择：tools=需要工具的多轮任务；writing=纯写作（不需工具）
    scene = task
    if scene == "writing":
        # 纯写作/润色任务：按需授权应该一次工具都不调
        followups = [
            "帮我把下面这句话改写得更学术：\n"
            "我们发现这个因素挺重要的，所以它对结果有很大影响。",
            "再改一句：这个方法挺好的，用起来很方便。",
            "最后给这段写个学术开头：研究表明，消费结构存在明显差异。",
        ]
    else:
        # 多轮场景：连续 3 个需要工具的任务（论文写作的常态）
        followups = [
            full_task,
            "再补充：论文里有哪些章节标题？只列标题，不要正文。",
            "最后：正文里【数据】占位符出现在哪些章节？按章节列出来。",
        ]

    print(f"工作区: {workspace}")
    print(f"论文:   {paper.name} ({paper.stat().st_size} 字节)")
    print(f"任务:   {task}")
    print()
    print("▶ 跑 A 组：改动前（全量工具直接可见）...")
    a = asyncio.run(run_multi(workspace, followups, False, "改动前"))
    print(f"   完成：{a['llm_calls']} 次 LLM 调用，{a['tool_calls_total']} 次工具调用，"
          f"{a['total_tokens']} tokens，{a['elapsed']:.1f}s")
    if a.get("error"):
        print(f"   错误: {a['error']}")

    print()
    print("▶ 跑 B 组：改动后（按需授权）...")
    b = asyncio.run(run_multi(workspace, followups, True, "改动后"))
    print(f"   完成：{b['llm_calls']} 次 LLM 调用，{b['tool_calls_total']} 次工具调用，"
          f"{b['total_tokens']} tokens，{b['elapsed']:.1f}s")
    if b.get("error"):
        print(f"   错误: {b['error']}")

    print()
    print("工具调用明细:")
    print(f"  改动前: {a['tool_calls']}")
    print(f"  改动后: {b['tool_calls']}")

    report(a, b)

    out = Path(__file__).resolve().parent.parent / "ab_result.json"
    out.write_text(json.dumps({"before": a, "after": b}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n明细已写入: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
