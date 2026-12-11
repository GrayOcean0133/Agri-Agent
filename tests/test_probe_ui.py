# -*- coding: utf-8 -*-
"""探针管理插件：状态机、回放、页面与工具契约。"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agent import Kernel
from agent.builtins import register_all
from agent.builtins.ui_http import build_server
from agent.contracts import Memory, Provider
from agent.registry import Registry, load_plugin_dir, registry as global_registry

REPO = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


register_all()
load_plugin_dir(REPO / "plugins")

sim = _load_module("probe_sim", REPO / "tools" / "probe_sim.py")
ui = sys.modules["agent_plugin_p5_probe_ui"]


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


def frame(probe: str, msg_type: str, *, seq: int = 1, boot: int = 1, **extra) -> dict:
    payload = {
        "schema": "probe.net/1",
        "msg_type": msg_type,
        "seq": seq,
        "boot_id": f"b-{probe}-{boot}",
        "boot_count": boot,
        "probe_id": probe,
        "name": f"{probe} 名称",
        "type": "soil",
        "placement": "田块-3A",
        "firmware": "1.4.2",
        "identity": {"mac": f"3C:71:BF:10:2A:{probe[-2:]}", "ip": f"192.168.10.{20 + int(probe[-2:])}",
                     "gateway_ip": "192.168.10.1", "segment": "192.168.10.0/24"},
        "network": {"rssi_dbm": -55, "channel": 6, "latency_ms": 12, "uptime_s": 5},
    }
    payload.update(extra)
    return payload


@pytest.fixture()
def book():
    fresh = ui.ProbeBook()
    return fresh


# -- 状态机 ------------------------------------------------------------------
def test_online_heartbeat_then_stale_then_offline(book):
    t0 = 1_000_000.0
    book.ingest(frame("01", ui.START), now=t0)

    assert book.snapshot(now=t0 + 1, ttl=15)["probes"][0]["status"] == "online"
    assert book.snapshot(now=t0 + 5, ttl=15)["probes"][0]["status"] == "online"

    book.ingest(frame("01", "heartbeat", seq=2), now=t0 + 10)
    assert book.snapshot(now=t0 + 20, ttl=15)["probes"][0]["status"] == "online"  # 刚心跳过
    assert book.snapshot(now=t0 + 26, ttl=15)["probes"][0]["status"] == "stale"   # 16s 没更新
    assert book.snapshot(now=t0 + 71, ttl=15)["probes"][0]["status"] == "offline"  # 61s > 4×TTL


def test_offline_frame_marks_offline_and_counts_drop(book):
    t0 = 1_000_000.0
    book.ingest(frame("01", ui.START), now=t0)
    book.ingest(frame("01", ui.OFFLINE, seq=2, reason="link_lost"), now=t0 + 5)

    probe = book.snapshot(now=t0 + 6)["probes"][0]
    assert probe["status"] == "offline"
    assert probe["counters"]["drops"] == 1
    assert probe["events"][-1]["type"] == "dropped"


def test_rejoin_creates_new_boot_session(book):
    t0 = 1_000_000.0
    book.ingest(frame("01", ui.START), now=t0)
    book.ingest(frame("01", ui.OFFLINE, seq=2, reason="link_lost"), now=t0 + 5)
    book.ingest(frame("01", ui.START, seq=1, boot=2), now=t0 + 30)

    probe = book.snapshot(now=t0 + 31)["probes"][0]
    assert probe["status"] == "online"
    assert probe["boot_count"] == 2
    assert probe["counters"]["rejoins"] == 1
    assert probe["events"][-1]["type"] == "rejoined"


def test_same_ip_different_mac_is_flagged_as_conflict(book):
    t0 = 1_000_000.0
    first = frame("01", ui.START)
    second = frame("02", ui.START)
    second["identity"]["ip"] = first["identity"]["ip"]

    book.ingest(first, now=t0)
    book.ingest(second, now=t0)

    rows = book.snapshot(now=t0 + 1)["probes"]
    assert len(rows) == 2
    assert all(row["conflict"] for row in rows)


def test_maintenance_hides_probe_from_online_count(book):
    t0 = 1_000_000.0
    book.ingest(frame("01", ui.START), now=t0)
    assert book.set_maintenance("01", True)["updated"] == 1

    snapshot = book.snapshot(now=t0 + 1)
    assert snapshot["probes"][0]["status"] == "maintenance"
    assert snapshot["summary"]["online"] == 0


def test_bad_frames_are_rejected_without_crashing(book):
    assert book.ingest({"msg_type": "heartbeat"})["ok"] is False
    assert book.ingest("not a dict")["ok"] is False
    assert book.snapshot()["summary"]["rejected"] == 2


# -- 回放 --------------------------------------------------------------------
def test_replay_from_simulator_file(tmp_path):
    topology = sim.load_topology()
    frames = sim.build_frames(topology, scenario="steady", ticks=2, interval=5, seed=3)
    path = tmp_path / "frames.jsonl"
    sim.write_file(frames, path)

    ui.book.reset()
    result = ui.replay_file(str(path))

    assert result["ok"] is True
    assert result["accepted"] == len(frames)
    summary = ui.book.snapshot()["summary"]
    assert summary["total"] == len(topology["probes"])
    assert summary["frames"] == len(frames)


def test_replay_reports_missing_file():
    result = ui.replay_file("/tmp/definitely-missing-probes.jsonl")
    assert result["ok"] is False
    assert "不存在" in result["error"]


# -- 工具 --------------------------------------------------------------------
def test_probe_tools_expose_state():
    ui.book.reset()
    ui.book.ingest(frame("01", ui.START), now=None)

    listed = ui.probe_list()
    assert listed["count"] == 1
    assert listed["probes"][0]["probe_id"] == "01"

    detail = ui.probe_status("01")
    assert detail["ok"] is True
    assert detail["probe"]["mac"].startswith("3C:71:BF")

    assert ui.probe_status("nope")["ok"] is False


# -- 页面与接口 --------------------------------------------------------------
@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("AGENT_PROBE_LISTEN", "off")  # 测试不绑 UDP 端口
    reg = Registry()
    reg.register_provider(FakeProvider())
    reg.register_memory(SimpleMemory())
    for page in global_registry.pages.values():
        reg.register_page(page)

    httpd = build_server(Kernel(reg), port=0, max_steps=2)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probes_page_renders(server):
    with urllib.request.urlopen(f"{server}/probes") as resp:
        html = resp.read().decode("utf-8")

    assert resp.status == 200
    assert "PROBES" in html and "探针管理" in html


def test_api_snapshot_then_post_actions(server, tmp_path):
    ui.book.reset()

    with urllib.request.urlopen(f"{server}/api/probes") as resp:
        payload = json.load(resp)
    assert payload["ok"] is True
    assert "summary" in payload

    frames = [frame("01", ui.START), frame("01", "telemetry", seq=2, readings={"ph": 6.1}, units={"ph": ""})]
    request = urllib.request.Request(
        f"{server}/api/probes",
        data=json.dumps({"action": "inject", "frames": frames}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as resp:
        injected = json.load(resp)
    assert injected["injected"] == 2

    with urllib.request.urlopen(f"{server}/api/probes") as resp:
        payload = json.load(resp)
    assert payload["summary"]["total"] == 1
    assert payload["probes"][0]["readings"]["ph"] == 6.1

    clear = urllib.request.Request(
        f"{server}/api/probes",
        data=json.dumps({"action": "clear"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(clear) as resp:
        assert json.load(resp)["ok"] is True

    with urllib.request.urlopen(f"{server}/api/probes") as resp:
        assert json.load(resp)["summary"]["total"] == 0


def test_api_rejects_get_on_post_only_page(server):
    """页面没声明的方法要返回 405，而不是悄悄成功。"""
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(urllib.request.Request(f"{server}/api/probes", method="PUT"))
    assert error.value.code in {405, 501}


def test_pages_carry_watermark(server):
    """水印由 HTTP 层统一盖上，插件页面自己不用写一行。"""
    with urllib.request.urlopen(f"{server}/probes") as resp:
        html = resp.read().decode("utf-8")

    assert "agri-watermark" in html
    assert "AGPL-3.0" in html and "GrayOcean0133" in html
    assert html.index("agri-watermark") < html.rindex("</body>")   # 盖在页面末尾、闭合之前


def test_watermark_skips_non_html_and_can_be_turned_off(monkeypatch):
    from agent.builtins.ui_http import _stamped

    page = b"<html><body>hi</body></html>"
    assert _stamped(b"body{}", "text/css; charset=utf-8") == b"body{}"

    monkeypatch.setenv("AGENT_WATERMARK", "off")
    assert _stamped(page, "text/html; charset=utf-8") == page

    monkeypatch.delenv("AGENT_WATERMARK")
    stamped = _stamped(page, "text/html; charset=utf-8").decode("utf-8")
    assert "agri-watermark" in stamped
    assert stamped.index("agri-watermark") < stamped.rindex("</body>")
