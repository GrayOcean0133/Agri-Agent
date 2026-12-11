# -*- coding: utf-8 -*-
"""内置插件集合。

`register_all()` 幂等：重复调用不会重复注册，也不会因为重名报错。
"""

from __future__ import annotations

__all__ = ["register_all"]

_initialized = False


def register_all() -> None:
    """导入并注册全部内置插件（Provider / 工具 / 中间件 / 记忆）。"""
    global _initialized
    if _initialized:
        return

    from . import memory, middleware, provider_openai, tools, ui_http  # noqa: F401

    _initialized = True
