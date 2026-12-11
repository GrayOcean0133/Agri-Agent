# -*- coding: utf-8 -*-
"""LLM 对话窗口：整页入口、可嵌入脚本、页面挂载点。"""

from __future__ import annotations

import threading
import urllib.request
from pathlib import Path

import pytest

from agent import Kernel
from agent.builtins import register_all
from agent.builtins.ui_http import build_server
from agent.contracts import Memory, Provider
from agent.registry import Registry, load_plugin_dir, registry as global_registry

REPO = Path(__file__).resolve().parents[1]

register_all()
load_plugin_dir(REPO / "plugins")


class FakeProvider(Provider):
    name = "fake"

    def complete(self, messages):
        return "ok"


class SimpleMemory(Memory):
    name = "simple"

    def prepare(self, history, system_prompt):
        safe = [dict(m) for m in (history or []) if isinstance(m, dict)]
        if not safe or safe[0].get("role") != "system":
            safe.insert(0, {"role": "system", "content": system_prompt})
        return safe


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("AGENT_PROBE_LISTEN", "off")
    monkeypatch.setenv("AGENT_PATROL", "off")
    reg = Registry()
    reg.register_provider(FakeProvider())
    reg.register_memory(SimpleMemory())
    for page in global_registry.pages.values():
        reg.register_page(page)

    httpd = build_server(Kernel(reg), port=0, max_steps=1)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_chat_page_is_a_full_window(server):
    with urllib.request.urlopen(f"{server}/chat") as resp:
        html = resp.read().decode("utf-8")

    assert resp.status == 200
    assert "LLM" in html
    assert 'data-mode="full"' in html
    assert "/api/llm/assets.js" in html


def test_widget_script_targets_chat_api(server):
    with urllib.request.urlopen(f"{server}/api/llm/assets.js") as resp:
        script = resp.read().decode("utf-8")
        content_type = resp.headers.get("Content-Type", "")

    assert "javascript" in content_type
    assert "/api/chat" in script
    assert "AgentLLM" in script          # 暴露给页面的入口
    assert "__agentContext" in script    # 选中探针时带上上下文


def test_probe_page_mounts_the_llm_window(server):
    with urllib.request.urlopen(f"{server}/probes") as resp:
        html = resp.read().decode("utf-8")

    assert 'data-mount="#llm-slot"' in html      # 内嵌进页面，而不是浮窗
    assert 'id="llm-slot"' in html
    assert "AgentLLM.setContext" in html


def test_nutrient_page_mounts_the_llm_window(server):
    with urllib.request.urlopen(f"{server}/nutrients") as resp:
        html = resp.read().decode("utf-8")

    assert '<script src="/api/llm/assets.js"' in html
