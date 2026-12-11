# -*- coding: utf-8 -*-
"""内核与协议的行为测试：用脚本化的假 Provider，不联网。"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

import pytest

from agent.contracts import Memory, Middleware, Provider, ToolSpec, PluginError
from agent.kernel import Kernel
from agent.protocol import bind_arguments, parse_tool_calls
from agent.registry import Registry


class FakeProvider(Provider):
    """按脚本依次返回预设文本，并记录每次收到的 messages。"""

    name = "fake"

    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
        self.calls: List[List[dict]] = []

    def complete(self, messages: List[dict]) -> str:
        self.calls.append(list(messages))
        return self.responses.pop(0) if self.responses else ""


class SimpleMemory(Memory):
    name = "simple"

    def prepare(
        self,
        history: Optional[Sequence[Dict[str, str]]],
        system_prompt: str,
    ) -> List[Dict[str, str]]:
        safe = [
            {"role": m["role"], "content": m["content"]}
            for m in (history or [])
            if isinstance(m, dict) and m.get("role") in {"system", "user", "assistant"}
        ]
        if not safe or safe[0]["role"] != "system":
            safe.insert(0, {"role": "system", "content": system_prompt})
        return safe


def make_registry(*, tools=(), middlewares=(), provider=None) -> Registry:
    reg = Registry()
    reg.register_provider(provider or FakeProvider())
    reg.register_memory(SimpleMemory())
    for spec in tools:
        reg.register_tool(spec)
    for mw in middlewares:
        reg.register_middleware(mw)
    return reg


# -- 协议 -------------------------------------------------------------------
def test_parse_tool_calls_ignores_noise_and_bad_json():
    text = (
        "I'll read it.\n"
        'tool: read_file({"filename": "a.py"})\n'
        "tool: broken({not json})\n"
        "nothing here\n"
    )
    assert parse_tool_calls(text) == [("read_file", {"filename": "a.py"})]


def test_bind_arguments_fills_defaults_and_drops_extras():
    def fn(path: str, old_str: str, new_str: str = "x") -> dict:
        return {}

    spec = ToolSpec("edit_file", fn)
    assert bind_arguments(spec, {"path": "a", "old": "ignored"}) == {
        "path": "a",
        "old_str": "",
        "new_str": "x",
    }


# -- 内核五步 ---------------------------------------------------------------
def test_plain_answer_stops_after_one_step():
    reg = make_registry(provider=FakeProvider("done"))
    result = Kernel(reg).run_turn("hi")

    assert result.stopped_by == "final"
    assert result.steps == 1
    assert result.final == "done"
    assert [e["kind"] for e in result.events] == ["user", "assistant"]
    assert result.events[-1]["final"] is True


def test_tool_round_backfills_result_and_finishes():
    def echo(text: str) -> dict:
        """Echo."""
        return {"echo": text}

    provider = FakeProvider('tool: echo({"text": "hi"})', "all done")
    reg = make_registry(tools=[ToolSpec("echo", echo, "Echo.", {})], provider=provider)
    result = Kernel(reg).run_turn("say hi")

    assert result.stopped_by == "final"
    assert result.steps == 2
    assert [e["kind"] for e in result.events] == ["user", "assistant", "tool", "assistant"]
    assert result.events[2]["result"] == {"echo": "hi"}

    backfill = result.history[-2]["content"]
    assert backfill.startswith("tool_result(") and '"echo": "hi"' in backfill


def test_step_limit_stops_and_reports():
    provider = FakeProvider(*['tool: echo({"text": "x"})'] * 5)
    reg = make_registry(
        tools=[ToolSpec("echo", lambda text: {"echo": text}, "Echo.", {})],
        provider=provider,
    )
    result = Kernel(reg, max_steps=2).run_turn("loop")

    assert result.stopped_by == "limit"
    assert result.steps == 2
    assert result.events[-1]["kind"] == "limit"
    assert "步数上限" in result.events[-1]["message"]


def test_input_boundary_blocks_before_any_model_call():
    class Block(Middleware):
        name = "block"
        priority = 1

        def before_input(self, text, ctx):
            if "secret" in text:
                ctx.events.append({"kind": "boundary", "reason": "blocked"})
                return None
            return text

    provider = FakeProvider("should not be called")
    reg = make_registry(middlewares=[Block()], provider=provider)
    result = Kernel(reg).run_turn("read secret file")

    assert result.stopped_by == "boundary"
    assert result.steps == 0
    assert provider.calls == []
    assert [e["kind"] for e in result.events] == ["boundary"]


def test_tool_boundary_blocks_execution_and_still_backfills():
    calls: List[str] = []

    def run(path: str) -> dict:
        calls.append(path)
        return {"ok": True}

    class Guard(Middleware):
        name = "guard"
        priority = 1

        def before_tool(self, name, args, ctx):
            return {"reason": "nope", "source": name} if args.get("path") == "bad" else None

    provider = FakeProvider('tool: run({"path": "bad"})', "done")
    reg = make_registry(
        tools=[ToolSpec("run", run, "Run.", {})],
        middlewares=[Guard()],
        provider=provider,
    )
    result = Kernel(reg).run_turn("go")

    assert calls == []  # 工具没有被执行
    assert [e["kind"] for e in result.events] == ["user", "assistant", "boundary", "assistant"]
    assert '"error": "nope"' in result.history[-2]["content"]


def test_after_tool_can_rewrite_result():
    class Redact(Middleware):
        name = "redact"

        def after_tool(self, name, args, result, ctx):
            return {**result, "redacted": True}

    provider = FakeProvider('tool: echo({"text": "x"})', "done")
    reg = make_registry(
        tools=[ToolSpec("echo", lambda text: {"echo": text}, "Echo.", {})],
        middlewares=[Redact()],
        provider=provider,
    )
    result = Kernel(reg).run_turn("go")

    assert result.events[2]["result"] == {"echo": "x", "redacted": True}


def test_provider_failure_becomes_error_event():
    class Boom(Provider):
        name = "boom"

        def complete(self, messages):
            raise RuntimeError("network down")

    reg = make_registry(provider=Boom())
    result = Kernel(reg).run_turn("hi")

    assert result.stopped_by == "error"
    assert result.events[-1]["kind"] == "error"
    assert "network down" in result.events[-1]["message"]


def test_parse_tool_calls_accepts_native_invoke_blocks():
    """模型改用自家原生标记（DSML）时，内核也要看得懂，不能整轮卡住。"""
    text = (
        '<|DSML| calls> <|DSML| invoke name="db_query"> '
        '<|DSML| parameter name="sql" string="true">select 1</|DSML| parameter> '
        '<|DSML| parameter name="limit" string="false">5</|DSML| parameter> '
        "</|DSML| invoke> </|DSML| calls>"
    )

    assert parse_tool_calls(text) == [("db_query", {"sql": "select 1", "limit": 5})]


def test_parse_tool_calls_prefers_text_protocol_over_blocks():
    text = 'tool: read_file({"filename": "a.py"})\n<|DSML| invoke name="other"></|DSML| invoke>'

    assert parse_tool_calls(text) == [("read_file", {"filename": "a.py"})]


# -- 注册表 -----------------------------------------------------------------
def test_duplicate_plugin_registration_is_rejected():
    def fn(x: str) -> dict:
        return {}

    reg = Registry()
    reg.register_provider(FakeProvider())
    reg.register_memory(SimpleMemory())
    reg.register_tool(ToolSpec("dup", fn))

    with pytest.raises(PluginError):
        reg.register_tool(ToolSpec("dup", fn))

    reg.register_tool(ToolSpec("dup", fn), replace=True)
    assert list(reg.tools) == ["dup"]


def test_unknown_tool_returns_error_dict():
    provider = FakeProvider('tool: nope({})', "done")
    reg = make_registry(provider=provider)
    result = Kernel(reg).run_turn("go")

    assert result.events[2]["kind"] == "tool"
    assert result.events[2]["result"] == {"error": "unknown tool: nope"}


# -- 界面插件：HTTP 契约 ----------------------------------------------------
def test_http_ui_serves_turn_events_without_network():
    import json
    import threading
    import urllib.request

    from agent.builtins.ui_http import build_server

    def echo(text: str) -> dict:
        """Echo."""
        return {"echo": text}

    provider = FakeProvider('tool: echo({"text": "hi"})', "all done")
    reg = make_registry(tools=[ToolSpec("echo", echo, "Echo.", {})], provider=provider)
    server = build_server(Kernel(reg), port=0, max_steps=3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/api/tools") as resp:
            tools = json.load(resp)
        assert [t["name"] for t in tools["tools"]] == ["echo"]
        assert tools["max_steps"] == 3

        with urllib.request.urlopen(f"{base}/api/plugins") as resp:
            plugins = json.load(resp)
        assert plugins["provider"] == "fake"

        body = json.dumps({"message": "go", "history": []}).encode()
        request = urllib.request.Request(
            f"{base}/api/chat", data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request) as resp:
            result = json.load(resp)

        assert result["stopped_by"] == "final"
        assert result["steps"] == 2
        assert [e["kind"] for e in result["events"]] == ["user", "assistant", "tool", "assistant"]
        assert result["events"][2]["result"] == {"echo": "hi"}
        assert result["history"][-2]["content"].startswith("tool_result(")
    finally:
        server.shutdown()
        server.server_close()
