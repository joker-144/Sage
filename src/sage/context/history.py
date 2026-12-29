"""
对话历史管理 — 多轮对话存储 + 摘要压缩

当对话历史超过 token 预算阈值时，自动触发 LLM 摘要压缩：
  - 保留最近 N 轮对话完整原文
  - 将较早的对话用 LLM 摘要为一段总结
  - 摘要后的历史以 system 消息形式注入上下文
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from sage.context.tokenizer import count_tokens, count_messages_tokens

# 多模态消息内容类型：str（纯文本）或 list[dict]（OpenAI 兼容的 content parts）
#   [{"type": "text", "text": "..."},
#    {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]
MessageContent = Union[str, list[dict]]


def content_text(content: MessageContent) -> str:
    """从消息内容中提取纯文本部分

    多模态 content 里可能混有 image_url 等非文本 part，
    摘要压缩、落库、标题生成等只需要文本，用这个函数统一提取。
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif part.get("type") == "image_url":
            parts.append("[图片]")
    return "\n".join(p for p in parts if p)


def count_image_parts(content: MessageContent) -> int:
    """统计消息内容里的图片数量"""
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")


def extract_attachments(content: MessageContent) -> list[dict]:
    """从多模态 content 中提取图片 part（用于落库与多轮恢复）

    返回 OpenAI 兼容的 image_url part 列表：
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]
    非多模态内容返回空列表。
    """
    if not isinstance(content, list):
        return []
    return [
        p for p in content
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]


@dataclass
class Message:
    """对话消息"""
    role: str  # "system" | "user" | "assistant" | "tool"
    # str = 纯文本；list[dict] = 多模态 content parts（OpenAI 兼容格式）
    content: MessageContent = ""
    tool_calls: list[dict] = field(default_factory=list)
    tool_call_id: str = ""  # role="tool" 时关联的 tool_call id
    name: str = ""  # role="tool" 时工具名

    def to_openai_dict(self) -> dict[str, Any]:
        """转为 OpenAI API 格式

        content 原样透传：纯文本传 str，多模态传 list[dict]，
        两种格式都是 OpenAI chat.completions 接受的标准形态。
        """
        msg: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = self.tool_calls
        if self.tool_call_id:
            msg["tool_call_id"] = self.tool_call_id
        if self.name:
            msg["name"] = self.name
        return msg

    @property
    def text(self) -> str:
        """消息的纯文本部分（多模态时为拼接后的文本）"""
        return content_text(self.content)


class ChatHistory:
    """对话历史 — 支持 token 预算管理和摘要压缩"""

    def __init__(
        self,
        max_tokens: int = 60000,
        summary_trigger_tokens: int = 45000,
        model: str = "deepseek-chat",
    ):
        self.max_tokens = max_tokens
        self.summary_trigger_tokens = summary_trigger_tokens
        self.model = model
        self._messages: list[Message] = []
        self._summary: str = ""  # 压缩后的历史摘要
        # token 增量计数缓存：#add 时累加新消息的 token，token_count() 免每轮全量重算
        # （长对话全量重算为 O(全部消息长度)，每轮循环多次调用时开销明显）
        self._cached_msg_tokens: Optional[int] = 0

    @property
    def messages(self) -> list[Message]:
        return self._messages

    def add(self, message: Message):
        """添加消息（增量累计 token 计数）"""
        self._messages.append(message)
        try:
            self._cached_msg_tokens += count_messages_tokens(
                [message.to_openai_dict()], self.model
            )
        except Exception:
            self._cached_msg_tokens = None  # 计数异常 → 后续 token_count 走全量兜底

    def add_user(self, content: MessageContent):
        """添加用户消息（支持多模态 content）"""
        self.add(Message(role="user", content=content))

    def add_assistant(self, content: str, tool_calls: Optional[list[dict]] = None):
        """添加助手消息（可能含工具调用）"""
        self.add(Message(role="assistant", content=content, tool_calls=tool_calls or []))

    def add_tool_result(self, tool_call_id: str, name: str, content: str):
        """添加工具执行结果"""
        self.add(Message(
            role="tool",
            content=content,
            tool_call_id=tool_call_id,
            name=name,
        ))

    def token_count(self) -> int:
        """当前历史的总 token 数（含摘要）

        优先使用增量缓存（O(1)）；缓存失效（计数异常/压缩后）时全量重算兜底。
        """
        summary_tokens = count_tokens(self._summary, self.model) if self._summary else 0
        if self._cached_msg_tokens is not None:
            return summary_tokens + self._cached_msg_tokens
        msg_tokens = count_messages_tokens(
            [m.to_openai_dict() for m in self._messages],
            self.model,
        )
        self._cached_msg_tokens = msg_tokens
        return summary_tokens + msg_tokens

    def needs_compression(self) -> bool:
        """是否需要触发摘要压缩"""
        return self.token_count() > self.summary_trigger_tokens

    async def compress(self, llm_client):
        """触发摘要压缩 — 将较早的对话用 LLM 摘要

        保留最近 10 条消息完整，更早的消息压缩为摘要。
        写作场景需保留更多上下文以确保论文连贯性。
        使用 asyncio.to_thread 避免阻塞事件循环。
        """
        if len(self._messages) <= 10:
            return  # 消息太少，无需压缩

        # 分割：较早的消息压缩，最近 10 条保留
        to_compress = self._messages[:-10]
        to_keep = self._messages[-10:]

        # 压缩后重新计算消息列表 token 计数（全量重算一次，避免缓存累积误差）
        self._cached_msg_tokens = None

        # 构建摘要请求（滚动摘要：纳入上一次摘要，避免历史摘要被永久覆盖丢失）
        # 注意用 m.text 而非 m.content —— 多模态消息的 content 是 list，
        # 直接切片会把 base64 图片数据塞进摘要里
        history_text = "\n\n".join(
            f"[{m.role}] {m.text[:500]}"
            for m in to_compress
            if m.text
        )

        summary_prompt = (
            "请将以下对话历史压缩为一段简洁的摘要，保留关键信息：\n"
            "- 用户的真实需求和目标\n"
            "- 已经做出的决策和原因\n"
            "- 已经完成的操作和结果\n"
            "- 待解决的问题\n\n"
        )
        # 已有历史摘要时合并更新，保证跨多次压缩的信息不丢失
        existing_summary = (self._summary or "").strip()
        if existing_summary:
            summary_prompt += (
                f"以下是之前对话的摘要（请与其合并更新，保留其中的关键信息，"
                f"而不是丢弃）：\n{existing_summary}\n\n"
            )
        summary_prompt += f"本次新增对话历史:\n{history_text}"

        try:
            # 使用 asyncio.to_thread 包装同步调用，避免阻塞事件循环
            new_summary = await asyncio.to_thread(
                llm_client.chat,
                [
                    {"role": "system", "content": "你是一个对话摘要助手，用中文简洁地总结对话。"},
                    {"role": "user", "content": summary_prompt},
                ],
                temperature=0.1,
                max_tokens=1024,
            )
            self._summary = new_summary
            self._messages = to_keep
        except Exception:
            # 摘要失败时保留原始消息，下次重试压缩
            pass

    def build_messages(self, system_prompt: str) -> list[dict[str, Any]]:
        """构建发送给 LLM 的完整消息列表

        结构: [system(含摘要)] + [历史消息]
        """
        messages: list[dict[str, Any]] = []

        # system prompt + 历史摘要
        full_system = system_prompt
        if self._summary:
            full_system += f"\n\n## 历史对话摘要\n{self._summary}"
        messages.append({"role": "system", "content": full_system})

        # 历史消息
        for m in self._messages:
            messages.append(m.to_openai_dict())

        return messages
