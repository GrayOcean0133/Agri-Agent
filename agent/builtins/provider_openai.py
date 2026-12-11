# -*- coding: utf-8 -*-
"""模型接口插件：OpenAI 格式（POST /chat/completions），端点按 DeepSeek 官方文档配置。

换供应商只要换这个插件：内核只调用 `Provider.complete(messages) -> str`。
客户端是懒加载的，所以 import 本模块不需要 API key（方便跑测试）。
"""

from __future__ import annotations

import os
from typing import List, Optional

from openai import OpenAI

from ..contracts import Provider
from ..registry import provider

__all__ = ["OpenAIProvider", "build_client", "DEFAULT_BASE_URL", "DEFAULT_MODEL"]

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"


def build_client() -> OpenAI:
    """按 DeepSeek 官方文档建客户端：base_url + Bearer 鉴权，失败不重试便于排查。"""
    return OpenAI(
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL),
        timeout=float(os.environ.get("AGENT_TIMEOUT", "60")),
        max_retries=0,
    )


@provider("openai")
class OpenAIProvider(Provider):
    """把 messages 转成一次 /chat/completions 调用，返回纯文本。"""

    name = "openai"

    def __init__(
        self,
        client: Optional[OpenAI] = None,
        model: Optional[str] = None,
        max_tokens: int = 5000,
        thinking: str = "disabled",
    ) -> None:
        self._client = client
        self._model = model
        self.max_tokens = max_tokens
        self.thinking = thinking

    @property
    def client(self) -> OpenAI:
        if self._client is None:
            self._client = build_client()
        return self._client

    @property
    def model(self) -> str:
        return self._model or os.environ.get("DEEPSEEK_MODEL", DEFAULT_MODEL)

    def complete(self, messages: List[dict]) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,  # type: ignore[arg-type]
            max_tokens=self.max_tokens,
            extra_body={"thinking": {"type": self.thinking}},
        )
        return response.choices[0].message.content or ""
