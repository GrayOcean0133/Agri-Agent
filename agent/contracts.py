# -*- coding: utf-8 -*-
"""插件化 Agent 内核的公共接口。

这个模块只定义「契约」，不含任何实现细节：内核、内置插件、外部插件都只依赖这里的类型。
五步骨架与钩子的对应关系：

    请求  Provider.complete            → Middleware.before/after_model_call
    解析  parse_tool_call（tools.py）    → 无
    校验  Registry.resolve_tool + Middleware.before_tool
    回填  Event.tool / conversation.append
    停止  无 tool: 行 / 达到步数上限     → Middleware.on_step_limit
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

__all__ = [
    "PluginError",
    "ToolSpec",
    "Provider",
    "Memory",
    "Middleware",
    "UIPlugin",
    "RunContext",
    "TurnResult",
    "Event",
    "schema_from_signature",
]


class PluginError(RuntimeError):
    """插件注册、解析或加载失败。"""


_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", Path: "string"}


def schema_from_signature(func: Callable[..., Any]) -> Dict[str, Any]:
    """把函数签名转成 JSON Schema：没有默认值的参数算必填。"""
    properties: Dict[str, Any] = {}
    required: List[str] = []

    for name, param in inspect.signature(func).parameters.items():
        annotation = param.annotation
        json_type = _JSON_TYPES.get(annotation, "string") if isinstance(annotation, type) else "string"
        properties[name] = {"type": json_type}
        if param.default is inspect.Parameter.empty:
            required.append(name)

    schema: Dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


@dataclass(frozen=True)
class ToolSpec:
    """一个工具的完整描述：提示词、参数校验、界面展示都从这里取。"""

    name: str
    func: Callable[..., Dict[str, Any]]
    description: str = ""
    parameters: Dict[str, Any] = field(default_factory=dict)

    @property
    def signature(self) -> str:
        return str(inspect.signature(self.func))

    def payload(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "signature": self.signature,
            "parameters": self.parameters,
        }

    def as_prompt_block(self) -> str:
        return f"""
    Name: {self.name}
    Description: {self.description}
    Signature: {self.signature}
    """


class Provider(ABC):
    """模型接口：把 messages 变成一段纯文本。"""

    name = "provider"

    @abstractmethod
    def complete(self, messages: List[Dict[str, str]]) -> str:
        """发一次请求并返回模型输出。"""


class Memory(ABC):
    """记忆：决定哪段历史进入下一次请求。"""

    name = "memory"
    max_messages = 40

    @abstractmethod
    def prepare(self, history: Optional[Sequence[Dict[str, str]]], system_prompt: str) -> List[Dict[str, str]]:
        """整理客户端历史，保证首条是 system。"""

    def append(self, conversation: List[Dict[str, str]], role: str, content: str) -> None:
        conversation.append({"role": role, "content": content})

    def trim(self, conversation: List[Dict[str, str]], limit: int) -> List[Dict[str, str]]:
        """保留 system + 最近 limit-1 条。"""
        if limit <= 0 or len(conversation) <= limit:
            return conversation
        return conversation[:1] + conversation[-(limit - 1):]


class Middleware:
    """中间件：钩子返回 None 表示拦下本步，返回入参表示放行。"""

    name = "middleware"
    priority = 100

    def before_input(self, text: str, ctx: "RunContext") -> Optional[str]:
        return text

    def before_model_call(
        self, messages: List[Dict[str, str]], ctx: "RunContext"
    ) -> List[Dict[str, str]]:
        return messages

    def after_model_call(self, text: str, ctx: "RunContext") -> str:
        return text

    def before_tool(self, name: str, args: Any, ctx: "RunContext") -> Optional[Dict[str, Any]]:
        """返回 dict 表示拦下这次调用，dict 会作为拦截事件的数据。"""
        return None

    def after_tool(
        self, name: str, args: Any, result: Dict[str, Any], ctx: "RunContext"
    ) -> Dict[str, Any]:
        return result

    def on_step_limit(self, ctx: "RunContext") -> Optional[Dict[str, Any]]:
        """返回 {"message": ...} 可覆盖默认的步数上限提示。"""
        return None


class UIPlugin(ABC):
    """界面：把已经装配好的内核挂到某种前端上。"""

    name = "ui"

    @abstractmethod
    def mount(self, **kwargs: Any) -> None:
        """启动界面并阻塞到退出。"""


@dataclass
class RunContext:
    """一次轮次的共享状态，中间件与内核都读写它。"""

    workspace: Path
    max_steps: int = 6
    step: int = 0
    events: List[Dict[str, Any]] = field(default_factory=list)
    state: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnResult:
    """一轮的完整结果。事件类型稳定，界面可以直接按 kind 渲染。"""

    events: List[Dict[str, Any]]
    history: List[Dict[str, str]]
    steps: int
    final: str
    stopped_by: str  # "final" | "boundary" | "limit" | "error"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "events": self.events,
            "history": self.history,
            "steps": self.steps,
            "final": self.final,
            "stopped_by": self.stopped_by,
        }


class Event:
    """事件工厂：事件格式是内核和界面之间的唯一约定。"""

    @staticmethod
    def user(text: str) -> Dict[str, Any]:
        return {"kind": "user", "content": text}

    @staticmethod
    def assistant(text: str, final: bool) -> Dict[str, Any]:
        return {"kind": "assistant", "content": text, "final": final}

    @staticmethod
    def tool(name: str, args: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"kind": "tool", "name": name, "args": args, "result": result}

    @staticmethod
    def boundary(payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"kind": "boundary", **payload}

    @staticmethod
    def limit(message: str) -> Dict[str, Any]:
        return {"kind": "limit", "message": message}

    @staticmethod
    def error(message: str) -> Dict[str, Any]:
        return {"kind": "error", "message": message}
