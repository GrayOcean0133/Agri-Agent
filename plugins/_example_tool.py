# -*- coding: utf-8 -*-
"""插件模板：改名去掉开头的下划线（*.py）就会被自动加载。

加载路径（任选其一）：./plugins/ 目录、$AGENT_PLUGIN_PATH（多目录用 os.pathsep 分隔）。
`python -m agent plugins` 可以确认它进了注册表。

可用装饰器（from agent import ...）：
    @tool("名字")               工具：描述默认取 docstring，参数默认按签名生成 JSON Schema
    @provider("名字")           模型接口：实现 complete(messages) -> str
    @memory("名字")             记忆：实现 prepare(history, system_prompt) -> messages
    @middleware(priority=10)    中间件：继承 Middleware，按需覆盖钩子
    @ui("名字")                 界面：实现 mount(**kwargs)
"""

from typing import Any, Dict

from agent import Middleware, middleware, tool


@tool("echo_text")
def echo_text(text: str) -> Dict[str, Any]:
    """Echo the given text back unchanged."""
    return {"echo": text}


@middleware(priority=50)
class AuditedMiddleware(Middleware):
    """给每次工具结果打个标记，演示回填前的改写。"""

    name = "audited"
    priority = 50

    def after_tool(self, name: str, args: Any, result: Dict[str, Any], ctx) -> Dict[str, Any]:
        return {**result, "_tool": name} if isinstance(result, dict) else result
