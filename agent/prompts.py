# -*- coding: utf-8 -*-
"""系统提示词（人设）模板的加载与渲染。

人设是数据不是代码：放在 `prompts/*.md`，用 `{占位符}` 描述随环境变化的部分
（作物、数据库路径、表名、月份），启动时由 CLI 渲染后交给 Kernel。

渲染用字符串替换而不是 str.format：模板里出现 JSON 示例、`{tool_list_str}` 之类的
花括号时不会被当成格式串吃掉。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = [
    "PROMPTS_DIR",
    "DEFAULT_PERSONA",
    "load_persona",
    "render_prompt",
    "persona_context",
]

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
DEFAULT_PERSONA = PROMPTS_DIR / "agri_expert.md"

_ENV = {
    "crop": "AGENT_CROP",
    "planting_db": "AGENT_DB",
    "history_db": "AGENT_HISTORY_DB",
    "table": "AGENT_TABLE",
    "months": "AGENT_MONTHS",
}
_DEFAULTS = {
    "crop": "水稻",
    "planting_db": "data/agent.db",
    "history_db": "data/agent.db",
    "table": "cases",
    "months": "3",
}


def load_persona(path: Optional[Path] = None) -> str:
    """读人设模板；文件不存在返回空串（调用方回落到内置提示词）。"""
    target = Path(path) if path else DEFAULT_PERSONA
    if not str(target).strip() or str(target).lower() in {"none", "off", "-"}:
        return ""
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8").strip()


def render_prompt(template: str, values: Dict[str, Any]) -> str:
    """把 `{key}` 替换成 values[key]；没给的占位符原样保留。"""
    text = template
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def persona_context(
    *,
    crop: Optional[str] = None,
    planting_db: Optional[str] = None,
    history_db: Optional[str] = None,
    table: Optional[str] = None,
    months: Optional[str] = None,
) -> Dict[str, str]:
    """占位符取值：显式参数 > 环境变量 > 内置默认值。"""
    given = {
        "crop": crop,
        "planting_db": planting_db,
        "history_db": history_db,
        "table": table,
        "months": months,
    }
    values: Dict[str, str] = {}
    for key, env_name in _ENV.items():
        values[key] = str(given[key] or os.environ.get(env_name) or _DEFAULTS[key])
    if not given["history_db"] and not os.environ.get("AGENT_HISTORY_DB"):
        values["history_db"] = values["planting_db"]
    return values
