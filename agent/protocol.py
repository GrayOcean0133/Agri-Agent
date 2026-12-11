# -*- coding: utf-8 -*-
"""工具调用的文本协议。

模型不通过 OpenAI 原生 function_call 请求工具，而是在回复里写一行：

    tool: read_file({"filename": "a.py"})

有些模型会自作主张改用自家的原生调用标记（DeepSeek 的 <｜｜DSML｜｜ invoke …），
这里一并解析，免得整轮对话卡在「模型写了工具调用、内核没看懂」上。

这一层只做「解析 + 绑定参数」，不执行任何工具，方便单独测试。
"""

from __future__ import annotations

import inspect
import json
import re
from typing import Any, Dict, List, Tuple

from .contracts import ToolSpec

__all__ = ["TOOL_CALL_PREFIX", "parse_tool_calls", "parse_block_calls", "bind_arguments", "strip_tool_lines"]

TOOL_CALL_PREFIX = "tool:"

_TOOL_LINE = re.compile(r"^\s*tool:\s*(?P<name>[A-Za-z_][\w.]*)\s*\(", re.IGNORECASE)
_BLOCK_INVOKE = re.compile(r"<[^>]*invoke\s+name=[\"'](?P<name>[A-Za-z_][\w.]*)[\"'][^>]*>(?P<body>.*?)</[^>]*invoke>", re.DOTALL)
_BLOCK_PARAM = re.compile(r"<[^>]*parameter\s+name=[\"'](?P<key>[^\"']+)[\"'][^>]*>(?P<value>.*?)</[^>]*parameter>", re.DOTALL)


def _coerce(value: str) -> Any:
    """把标记里的字符串还原成数字/布尔，其它按原样。"""
    text = value.strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    return text


def parse_block_calls(text: str) -> List[Tuple[str, Dict[str, Any]]]:
    """解析「invoke/parameter」式的原生调用标记（如 <｜｜DSML｜｜ invoke name="x">…）。"""
    invocations: List[Tuple[str, Dict[str, Any]]] = []
    for invoke in _BLOCK_INVOKE.finditer(text or ""):
        args: Dict[str, Any] = {}
        for param in _BLOCK_PARAM.finditer(invoke.group("body")):
            args[param.group("key")] = _coerce(param.group("value"))
        invocations.append((invoke.group("name"), args))
    return invocations


def parse_tool_calls(text: str) -> List[Tuple[str, Dict[str, Any]]]:
    """逐行扫描，返回 [(工具名, 参数字典)]；解析失败的行跳过而不中断整轮。"""
    invocations: List[Tuple[str, Dict[str, Any]]] = []
    decoder = json.JSONDecoder()

    for line in (text or "").splitlines():
        match = _TOOL_LINE.match(line)
        if match is None:
            continue

        rest = line[match.end():]
        try:
            args, _ = decoder.raw_decode(rest)
        except ValueError:
            continue

        if isinstance(args, dict):
            invocations.append((match.group("name"), args))

    if invocations:
        return invocations
    return parse_block_calls(text)


def bind_arguments(spec: ToolSpec, args: Dict[str, Any]) -> Dict[str, Any]:
    """按签名取参：缺的参数有默认值就用默认值，没有就补空串，多余参数丢弃。"""
    kwargs: Dict[str, Any] = {}

    for name, param in inspect.signature(spec.func).parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if name in args:
            kwargs[name] = args[name]
        elif param.default is not inspect.Parameter.empty:
            kwargs[name] = param.default
        else:
            kwargs[name] = ""

    return kwargs


def strip_tool_lines(text: str) -> str:
    """去掉回复里的 tool: 行与原生调用标记，用于只想展示自然语言的地方。"""
    lines = [line for line in (text or "").splitlines() if not _TOOL_LINE.match(line)]
    return _BLOCK_INVOKE.sub("", "\n".join(lines)).strip()
