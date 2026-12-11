# -*- coding: utf-8 -*-
"""插件0：系统提示词注入。

对话里说过一次的规矩，下一轮就滑出窗口了；把它们写进系统提示词才留得住。
本插件把运行时规则存到 `.agent/state/system_prompt.json`，再由中间件在**发给模型的副本**上
合并成一段「运行时规则」——不回写对话历史，也不改 Kernel。

工具：inject_system_prompt / list_system_prompts / remove_system_prompt
中间件：prompt-injector（priority=5，早于路径边界以外的其他处理）
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

from agent import Middleware, middleware, tool

__all__ = [
    "STATE_REL",
    "inject_system_prompt",
    "list_system_prompts",
    "remove_system_prompt",
    "SystemPromptInjector",
    "load_rules",
    "rules_block",
]

STATE_REL = Path(".agent/state/system_prompt.json")
MAX_RULES = 20
MAX_RULE_CHARS = 400


def _state_path() -> Path:
    return Path.cwd() / STATE_REL


def load_rules() -> List[Dict[str, Any]]:
    """读规则清单；文件缺失或损坏都当作「还没有规则」。"""
    path = _state_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rules = data.get("rules") if isinstance(data, dict) else None
    return [r for r in (rules or []) if isinstance(r, dict) and str(r.get("text", "")).strip()]


def _save_rules(rules: List[Dict[str, Any]]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "rules": rules}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def rules_block(rules: List[Dict[str, Any]]) -> str:
    """把规则渲染成可以拼在 system 消息末尾的一段文本。"""
    if not rules:
        return ""
    lines = ["", "", "## 运行时规则（由 inject_system_prompt 写入，优先于默认行为）"]
    for index, rule in enumerate(rules, 1):
        lines.append(f"{index}. {str(rule['text']).strip()}")
    return "\n".join(lines)


@tool("inject_system_prompt")
def inject_system_prompt(rule: str, tag: str = "") -> Dict[str, Any]:
    """追加一条运行时规则到系统提示词，下一次模型请求立即生效。rule 写成一句可执行的约束，例如「判定缺素时必须引用实测值与本底阈值」；tag 用于分组。"""
    text = " ".join(str(rule).split())
    if not text:
        return {"ok": False, "error": "rule 不能为空"}
    if len(text) > MAX_RULE_CHARS:
        return {"ok": False, "error": f"rule 超过 {MAX_RULE_CHARS} 字，请拆成多条"}

    rules = load_rules()
    for existing in rules:
        if str(existing.get("text", "")).strip() == text:
            return {
                "ok": True,
                "action": "duplicated",
                "rule_id": existing.get("id"),
                "count": len(rules),
                "rule": text,
            }

    if len(rules) >= MAX_RULES:
        return {"ok": False, "error": f"规则已达上限 {MAX_RULES} 条，先用 remove_system_prompt 清理"}

    next_id = max((int(r.get("id", 0)) for r in rules), default=0) + 1
    rules.append(
        {
            "id": next_id,
            "text": text,
            "tag": str(tag).strip(),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    )
    _save_rules(rules)
    return {
        "ok": True,
        "action": "injected",
        "rule_id": next_id,
        "count": len(rules),
        "rule": text,
        "state_file": str(_state_path()),
    }


@tool("list_system_prompts")
def list_system_prompts() -> Dict[str, Any]:
    """列出当前注入的运行时规则（含 id、tag 与生效位置），用于确认注入是否成功。"""
    rules = load_rules()
    return {
        "ok": True,
        "count": len(rules),
        "rules": rules,
        "max_rules": MAX_RULES,
        "state_file": str(_state_path()),
    }


@tool("remove_system_prompt")
def remove_system_prompt(rule_id: str) -> Dict[str, Any]:
    """按 id 删除一条运行时规则；rule_id 传 all 表示全部清空。"""
    rules = load_rules()
    key = str(rule_id).strip()

    if key.lower() == "all":
        _save_rules([])
        return {"ok": True, "action": "cleared", "removed": len(rules), "count": 0}

    try:
        wanted = int(key)
    except ValueError:
        return {"ok": False, "error": f"rule_id 需要是数字或 all，收到 {rule_id!r}"}

    kept = [r for r in rules if int(r.get("id", 0)) != wanted]
    if len(kept) == len(rules):
        return {"ok": False, "error": f"没有 id={wanted} 的规则", "count": len(rules)}

    _save_rules(kept)
    return {"ok": True, "action": "removed", "rule_id": wanted, "count": len(kept)}


@middleware(priority=5)
class SystemPromptInjector(Middleware):
    """把注入的规则合并进 system 消息；只改发给模型的副本。"""

    name = "prompt-injector"
    priority = 5

    def before_model_call(
        self, messages: List[Dict[str, str]], ctx: Any
    ) -> List[Dict[str, str]]:
        rules = load_rules()
        block = rules_block(rules)
        if not block:
            return messages

        ctx.state["prompt_rules"] = len(rules)
        if messages and messages[0].get("role") == "system":
            head = {**messages[0], "content": str(messages[0].get("content", "")) + block}
            return [head, *messages[1:]]
        return [{"role": "system", "content": block.strip()}, *messages]
