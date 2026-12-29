"""
Token 计数器 — 基于 tiktoken 精确计数

不同模型使用不同的 tokenizer:
  - DeepSeek / Qwen: 近似使用 cl100k_base（OpenAI 系）
  - OpenAI gpt-4o: o200k_base
  - 无 tiktoken 时降级为字符数估算（4 字符 ≈ 1 token）
"""
from __future__ import annotations

import json
from functools import lru_cache


@lru_cache(maxsize=4)
def _get_encoder(model: str):
    """获取 tiktoken 编码器（带缓存）

    DeepSeek / Qwen 兼容 OpenAI 协议，近似使用 cl100k_base。
    """
    try:
        import tiktoken
        if "gpt-4o" in model or "o1" in model:
            return tiktoken.get_encoding("o200k_base")
        return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def count_tokens(text: str, model: str = "deepseek-chat") -> int:
    """精确计算文本的 token 数

    优先使用 tiktoken，不可用时降级为字符数估算。
    降级估算对中文加权：纯中文在 cl100k 中每字约 0.6~0.7 token，
    统一按 len//4 会严重低估中文文本（导致压缩触发过晚、真实上下文撞上限），
    因此按 CJK 字符 0.7 token/字、其余字符 0.25 token/字符（4 字符≈1 token）估算。
    """
    if not text:
        return 0
    encoder = _get_encoder(model)
    if encoder is not None:
        return len(encoder.encode(text))
    # 降级估算（中文加权）
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    non_cjk = len(text) - cjk
    return max(1, int(cjk * 0.7 + non_cjk * 0.25))


def _image_token_cost(image_url: str) -> int:
    """估算一张图片的视觉 token 成本

    视觉模型按「图像块」计费而非按 base64 字符数计费。
    直接用 base64 长度估算会严重高估（一张 200KB 的图 base64 约 27 万字符，
    按字符算要 6 万多 token，实际视觉成本通常只有几百到一千多），
    会导致上下文预算被误判为已满、过早触发摘要压缩。

    这里按 OpenAI 的通用做法估算：先把图缩放到约 1568×1568 的上限，
    再按 85×85 的 patch 数折算（约 85 token / patch），
    不同厂商口径有差异，这里取一个偏保守的中间值。
    """
    if not image_url:
        return 0
    # 粗略按 base64 长度推断像素规模（仅用于分档估算，不追求精确）
    b64_len = len(image_url)
    if b64_len < 200:          # 极小图（缩略图级别）
        return 85
    if b64_len < 20000:        # 小图
        return 200
    if b64_len < 200000:       # 中等图
        return 600
    return 1200


def count_messages_tokens(messages: list[dict], model: str = "deepseek-chat") -> int:
    """计算消息列表的总 token 数（含每条消息的固定开销）

    OpenAI 协议中每条消息有约 4 token 的固定开销
    """
    total = 0
    for msg in messages:
        # 每条消息固定开销: role + 结构约 4 token
        total += 4
        content = msg.get("content")
        # 多模态 content：按 part 分别计费，图片走视觉成本估算
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    total += count_tokens(part.get("text", ""), model)
                elif ptype == "image_url":
                    url = ""
                    iu = part.get("image_url")
                    if isinstance(iu, dict):
                        url = iu.get("url", "")
                    elif isinstance(iu, str):
                        url = iu
                    total += _image_token_cost(url)
                else:
                    total += count_tokens(json.dumps(part, ensure_ascii=False), model)
            continue
        for key, value in msg.items():
            if key == "content":
                if isinstance(value, str):
                    total += count_tokens(value, model)
                elif isinstance(value, list):
                    total += count_tokens(json.dumps(value, ensure_ascii=False), model)
            elif isinstance(value, str):
                total += count_tokens(value, model)
            elif isinstance(value, list):
                # tool_calls 等结构
                total += count_tokens(json.dumps(value, ensure_ascii=False), model)
    total += 2  # 结尾辅助 token
    return total
