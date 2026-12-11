# -*- coding: utf-8 -*-
"""插件2：JSON 解包。

模型读到嵌套报文（土壤报告、接口返回、生成样本）时，直接看原文最容易漏字段。
本插件把嵌套结构摊平成 `a.b[0].c` 形式的路径表，也支持按路径取单个值：
路径写法与解包结果完全一致，取到的位置可回溯。

工具：json_unpack / json_get
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agent import tool

__all__ = ["json_unpack", "json_get", "flatten_json"]

MAX_LIST_ITEMS = 5
MAX_INLINE_CHARS = 2_000_000


def _load_payload(payload: str) -> Tuple[Any, str]:
    """payload 可以是 JSON 文本，也可以是 JSON 文件路径。"""
    text = str(payload or "").strip()
    if not text:
        raise ValueError("payload 为空")
    if text[0] in "{[":
        if len(text) > MAX_INLINE_CHARS:
            raise ValueError("payload 过长，请改传文件路径")
        return json.loads(text), "inline"

    path = Path(text).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return json.loads(path.read_text(encoding="utf-8")), f"file:{path}"


def flatten_json(data: Any, max_items: int = 80, max_depth: int = 6) -> Tuple[Dict[str, Any], bool]:
    """递归摊平：字典用 `.`，列表用 `[i]`；返回 (路径表, 是否被截断)。"""
    flat: Dict[str, Any] = {}
    truncated = False

    def walk(node: Any, prefix: str, depth: int) -> None:
        nonlocal truncated
        if len(flat) >= max_items:
            truncated = True
            return
        if depth > max_depth:
            flat[prefix or "$"] = "…（层级过深，已折叠）"
            truncated = True
            return

        if isinstance(node, dict):
            if not node:
                flat[prefix or "$"] = {}
                return
            for key, value in node.items():
                walk(value, f"{prefix}.{key}" if prefix else str(key), depth + 1)
            return

        if isinstance(node, list):
            if not node:
                flat[prefix or "$"] = []
                return
            for index, value in enumerate(node):
                if index >= MAX_LIST_ITEMS:
                    flat[f"{prefix}[+{len(node) - MAX_LIST_ITEMS}]"] = f"…还有 {len(node) - MAX_LIST_ITEMS} 项"
                    truncated = True
                    break
                walk(value, f"{prefix}[{index}]", depth + 1)
            return

        flat[prefix or "$"] = node

    walk(data, "", 0)
    return flat, truncated


def _parse_path(path: str) -> List[Any]:
    """`a.b[0].c` → ["a", "b", 0, "c"]。"""
    tokens: List[Any] = []
    for chunk in str(path).strip().lstrip("$.").split("."):
        if not chunk:
            continue
        head, _, rest = chunk.partition("[")
        if head:
            tokens.append(head)
        while rest:
            index_text, _, rest = rest.partition("]")
            if not index_text:
                break
            tokens.append(int(index_text))
            rest = rest.lstrip("[")
    return tokens


@tool("json_unpack")
def json_unpack(payload: str, max_items: int = 80, max_depth: int = 6) -> Dict[str, Any]:
    """把嵌套 JSON（文本或文件路径）摊平成「路径 → 值」清单，长列表只展开前 5 项并标注剩余数量。"""
    try:
        data, source = _load_payload(payload)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        limit = max(1, min(int(max_items), 500))
        depth = max(1, min(int(max_depth), 12))
    except (TypeError, ValueError):
        limit, depth = 80, 6

    flat, truncated = flatten_json(data, max_items=limit, max_depth=depth)
    return {
        "ok": True,
        "source": source,
        "key_count": len(flat),
        "truncated": truncated,
        "hint": "值里的 … 表示被截断；用 json_get(path) 取具体项",
        "flat": flat,
    }


@tool("json_get")
def json_get(payload: str, path: str) -> Dict[str, Any]:
    """按 json_unpack 里出现的路径（如 readings.ph、issues[0].parameter）取单个值。"""
    try:
        data, source = _load_payload(payload)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    node = data
    walked: List[str] = []
    try:
        for token in _parse_path(path):
            node = node[token]
            walked.append(str(token))
    except (KeyError, IndexError, TypeError):
        return {
            "ok": False,
            "error": f"路径不存在：{path}（已走到 {'.'.join(walked) or '$'}）",
            "source": source,
        }

    return {"ok": True, "source": source, "path": str(path), "value": node}
