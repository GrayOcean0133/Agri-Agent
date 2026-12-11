# -*- coding: utf-8 -*-
"""内置记忆插件：把客户端传来的历史整理成合法 messages。

规则：只保留 system / user / assistant 三种角色，最多留最近 N 条，首条必须是 system。
换成「摘要式记忆」只要再写一个 Memory 子类并注册。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from ..contracts import Memory
from ..registry import memory

__all__ = ["ConversationMemory"]


@memory("conversation")
class ConversationMemory(Memory):
    """滑动窗口式记忆：system 常驻 + 最近 max_messages 条对话。"""

    name = "conversation"
    max_messages = 40

    def prepare(
        self,
        history: Optional[Sequence[Dict[str, str]]],
        system_prompt: str,
    ) -> List[Dict[str, str]]:
        safe: List[Dict[str, str]] = []

        if history:
            for message in list(history)[-self.max_messages:]:
                if (
                    isinstance(message, dict)
                    and message.get("role") in {"system", "user", "assistant"}
                    and isinstance(message.get("content"), str)
                ):
                    safe.append({"role": str(message["role"]), "content": message["content"]})

        if not safe or safe[0].get("role") != "system":
            safe.insert(0, {"role": "system", "content": system_prompt})
        return safe
