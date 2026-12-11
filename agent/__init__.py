# -*- coding: utf-8 -*-
"""插件化 Agent 内核。

    from agent import bootstrap, Kernel

    bootstrap()                 # 注册内置插件 + 扫描 ./plugins
    print(Kernel().run_turn("列出当前目录").final)

五类扩展点全部在 `agent.contracts` 里定义，注册方式见 `agent.registry`。
"""

from __future__ import annotations

from .contracts import (
    Event,
    Memory,
    Middleware,
    PluginError,
    Provider,
    RunContext,
    ToolSpec,
    TurnResult,
    UIPlugin,
)
from .kernel import Kernel, SYSTEM_PROMPT
from .protocol import bind_arguments, parse_tool_calls, strip_tool_lines
from .registry import (
    Page,
    Registry,
    Request,
    bootstrap,
    load_plugin_dir,
    load_plugins,
    memory,
    middleware,
    page,
    provider,
    registry,
    tool,
    ui,
)

__all__ = [
    "Kernel",
    "SYSTEM_PROMPT",
    "Registry",
    "Page",
    "Request",
    "registry",
    "bootstrap",
    "load_plugin_dir",
    "load_plugins",
    "tool",
    "provider",
    "memory",
    "middleware",
    "ui",
    "page",
    "ToolSpec",
    "Provider",
    "Memory",
    "Middleware",
    "UIPlugin",
    "RunContext",
    "TurnResult",
    "Event",
    "PluginError",
    "parse_tool_calls",
    "bind_arguments",
    "strip_tool_lines",
]

__version__ = "0.1.0"
