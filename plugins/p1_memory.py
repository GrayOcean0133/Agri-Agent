# -*- coding: utf-8 -*-
"""插件1：长期记忆的写入与更新。

记忆插件（Memory）只管「这一轮带哪几条消息」，跨轮次的事实要另外落盘。
本插件把事实写进 `.agent/state/memory.json`，用 key 去重：**同一个 key 再写就是更新**，
所以入库的永远是当前值，不会堆一堆过期的旧值。

工具：memory_write / memory_get / memory_search / memory_delete
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

from agent import tool

__all__ = [
    "STORE_REL",
    "memory_write",
    "memory_get",
    "memory_search",
    "memory_delete",
    "load_entries",
]

STORE_REL = Path(".agent/state/memory.json")
MAX_ENTRIES = 500
MAX_KEY_CHARS = 64
MAX_VALUE_CHARS = 4000


def _store_path() -> Path:
    return Path.cwd() / STORE_REL


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def load_entries() -> List[Dict[str, Any]]:
    path = _store_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return [e for e in (entries or []) if isinstance(e, dict) and e.get("key")]


def _save_entries(entries: List[Dict[str, Any]]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated_at": _now(), "entries": entries}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _split_tags(tags: str) -> List[str]:
    return [t.strip() for t in str(tags or "").replace("，", ",").split(",") if t.strip()]


@tool("memory_write")
def memory_write(key: str, value: str, tags: str = "") -> Dict[str, Any]:
    """写入一条长期记忆；key 已存在则更新它的 value 与 tags（不是追加新条目）。key 例：田块-3A-土壤-pH；tags 用逗号分隔。"""
    clean_key = str(key).strip()
    clean_value = str(value).strip()
    if not clean_key:
        return {"ok": False, "error": "key 不能为空"}
    if len(clean_key) > MAX_KEY_CHARS:
        return {"ok": False, "error": f"key 超过 {MAX_KEY_CHARS} 字符"}
    if not clean_value:
        return {"ok": False, "error": "value 不能为空"}
    if len(clean_value) > MAX_VALUE_CHARS:
        return {"ok": False, "error": f"value 超过 {MAX_VALUE_CHARS} 字符，请拆成多条或改存文件"}

    entries = load_entries()
    tag_list = _split_tags(tags)
    for entry in entries:
        if entry["key"] == clean_key:
            entry.update({"value": clean_value, "tags": tag_list or entry.get("tags", []), "updated_at": _now()})
            _save_entries(entries)
            return {"ok": True, "action": "updated", "key": clean_key, "entry": entry, "total": len(entries)}

    if len(entries) >= MAX_ENTRIES:
        return {"ok": False, "error": f"记忆条目已达上限 {MAX_ENTRIES} 条，先用 memory_delete 清理"}

    entry = {"key": clean_key, "value": clean_value, "tags": tag_list, "created_at": _now(), "updated_at": _now()}
    entries.append(entry)
    _save_entries(entries)
    return {"ok": True, "action": "created", "key": clean_key, "entry": entry, "total": len(entries)}


@tool("memory_get")
def memory_get(key: str) -> Dict[str, Any]:
    """按 key 读取一条长期记忆（取当前值）。"""
    clean_key = str(key).strip()
    for entry in load_entries():
        if entry["key"] == clean_key:
            return {"ok": True, "found": True, "key": clean_key, "entry": entry}
    return {"ok": True, "found": False, "key": clean_key}


@tool("memory_search")
def memory_search(query: str = "", tag: str = "", limit: int = 20) -> Dict[str, Any]:
    """按关键词或标签检索长期记忆；query 同时匹配 key 与 value，tag 精确匹配。"""
    text = str(query).strip().lower()
    tag_text = str(tag).strip()
    try:
        size = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        size = 20

    hits: List[Dict[str, Any]] = []
    for entry in load_entries():
        if tag_text and tag_text not in (entry.get("tags") or []):
            continue
        haystack = f"{entry['key']} {entry.get('value', '')} {' '.join(entry.get('tags') or [])}".lower()
        if text and text not in haystack:
            continue
        hits.append(entry)

    hits.sort(key=lambda e: str(e.get("updated_at", "")), reverse=True)
    return {"ok": True, "count": len(hits), "returned": len(hits[:size]), "entries": hits[:size]}


@tool("memory_delete")
def memory_delete(key: str) -> Dict[str, Any]:
    """按 key 删除一条长期记忆。"""
    clean_key = str(key).strip()
    entries = load_entries()
    kept = [e for e in entries if e["key"] != clean_key]
    if len(kept) == len(entries):
        return {"ok": False, "error": f"没有 key={clean_key!r} 的记忆", "total": len(entries)}
    _save_entries(kept)
    return {"ok": True, "deleted": clean_key, "total": len(kept)}
