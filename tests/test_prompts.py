# -*- coding: utf-8 -*-
"""人设模板（系统提示词）的渲染与占位符行为。"""

from __future__ import annotations

import argparse

from agent.cli import _system_prompt
from agent.prompts import load_persona, persona_context, render_prompt
from agent.registry import Registry

TEMPLATE = "你是一个农业专家，现在的种植表是 {planting_db}。近三个月【{crop}】种植的情况在 {history_db} 的『{table}』表内。"


def test_render_fills_only_known_placeholders():
    text = render_prompt(TEMPLATE + " 共 {months} 个月，{tool_list_str}", {"crop": "水稻", "table": "cases"})

    assert "【水稻】" in text
    assert "『cases』" in text
    assert "{planting_db}" in text  # 没给值就原样保留
    assert "{tool_list_str}" in text


def test_persona_context_prefers_arguments_then_env(monkeypatch):
    monkeypatch.setenv("AGENT_CROP", "小麦")
    monkeypatch.setenv("AGENT_DB", "env.db")

    assert persona_context()["crop"] == "小麦"
    assert persona_context()["planting_db"] == "env.db"
    assert persona_context(crop="水稻")["crop"] == "水稻"


def test_persona_context_history_db_follows_planting_db():
    values = persona_context(planting_db="farm.db")
    assert values["history_db"] == "farm.db"

    explicit = persona_context(planting_db="farm.db", history_db="records.db")
    assert explicit["history_db"] == "records.db"


def test_load_persona_none_or_missing_returns_empty(tmp_path):
    assert load_persona("none") == ""
    assert load_persona(tmp_path / "missing.md") == ""
    assert load_persona().startswith("你是一个农业专家")


def test_tool_block_insert_keeps_json_braces():
    reg = Registry()
    out = reg.system_prompt('人设示例：tool: read_file({"filename": "a.py"})')

    assert '{"filename": "a.py"}' in out


def test_cli_renders_agri_persona_by_default():
    prompt = _system_prompt(argparse.Namespace())

    assert prompt.startswith("你是一个农业专家")
    assert "近三个月【水稻】" in prompt
    assert "data/agent.db" in prompt
    assert "『cases』" in prompt


def test_cli_flags_override_persona_slots():
    args = argparse.Namespace(crop="玉米", db="field.db", table="records", months="2")
    prompt = _system_prompt(args)

    assert "【玉米】" in prompt
    assert "field.db" in prompt
    assert "『records』" in prompt
    assert "按 2 个月的范围" in prompt
