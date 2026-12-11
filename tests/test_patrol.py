# -*- coding: utf-8 -*-
"""主动轮训（00/06/12/18）与心跳报警的契约测试。"""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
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

sensing = sys.modules["agent_plugin_p5_probe_ui"]
pair = sys.modules["agent_plugin_p6_pairing"]
patrol = sys.modules["agent_plugin_p7_patrol"]

TZ = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_PATROL", raising=False)
    monkeypatch.delenv("AGENT_PROBE_ALARM_MIN", raising=False)
    sensing.book.reset()
    monkeypatch.setattr(pair, "book", pair.PairingBook())
    yield tmp_path


def heartbeat_frame(probe_id="P3A-01", msg_type="heartbeat", **extra):
    payload = {
        "schema": "probe.net/1",
        "msg_type": msg_type,
        "seq": 1,
        "probe_id": probe_id,
        "type": "soil",
        "crop": "水稻",
        "placement": "田块-3A",
        "identity": {"mac": "3C:71:BF:10:2A:01", "ip": "192.168.10.21"},
        "sent_at": "2026-12-11T10:00:00+08:00",
    }
    payload.update(extra)
    return payload


# -- 时间点 ------------------------------------------------------------------
def test_next_run_at_hits_four_slots():
    base = datetime(2026, 12, 11, 0, 5, tzinfo=TZ)
    assert patrol.next_run_at(base, [0, 6, 12, 18]).strftime("%m-%d %H:%M") == "12-11 06:00"

    base = datetime(2026, 12, 11, 12, 0, tzinfo=TZ)
    assert patrol.next_run_at(base, [0, 6, 12, 18]).strftime("%m-%d %H:%M") == "12-11 18:00"

    base = datetime(2026, 12, 11, 23, 59, tzinfo=TZ)
    assert patrol.next_run_at(base, [0, 6, 12, 18]).strftime("%m-%d %H:%M") == "12-12 00:00"


def test_patrol_hours_can_be_overridden(monkeypatch):
    monkeypatch.setenv("AGENT_PATROL_HOURS", "0,12")
    assert patrol.patrol_hours() == [0, 12]

    monkeypatch.setenv("AGENT_PATROL_HOURS", "坏的, 6, 6, 30")
    assert patrol.patrol_hours() == [6]  # 30 % 24 = 6，去重


# -- 心跳报警 ----------------------------------------------------------------
def test_alarm_fires_after_thirty_minutes():
    t0 = 1_000_000.0
    sensing.book.ingest(heartbeat_frame(), now=t0)

    assert sensing.book.snapshot(now=t0 + 60)["summary"]["alarm_count"] == 0
    assert sensing.book.snapshot(now=t0 + 1799)["summary"]["alarm_count"] == 0

    late = sensing.book.snapshot(now=t0 + 1801)
    assert late["summary"]["alarm_count"] == 1
    assert late["probes"][0]["alarm"] is True
    assert late["summary"]["alarms"][0]["probe_id"] == "P3A-01"


def test_crop_heartbeat_counts_as_online_heartbeat():
    t0 = 1_000_000.0
    sensing.book.ingest(heartbeat_frame(), now=t0)
    sensing.book.ingest(
        heartbeat_frame(msg_type="telemetry", seq=2, readings={"ph": 6.1}, units={"ph": ""}), now=t0 + 1700
    )

    snapshot = sensing.book.snapshot(now=t0 + 1801)

    assert snapshot["probes"][0]["alarm"] is False      # 作物心跳把在线心跳续上了
    assert snapshot["probes"][0]["crop_age_s"] == 101.0
    assert snapshot["probes"][0]["readings"]["ph"] == 6.1


def test_maintenance_probes_do_not_alarm():
    t0 = 1_000_000.0
    sensing.book.ingest(heartbeat_frame(), now=t0)
    sensing.book.set_maintenance("P3A-01", True)

    assert sensing.book.snapshot(now=t0 + 4000)["summary"]["alarm_count"] == 0


# -- 自动配对 ----------------------------------------------------------------
def test_auto_pair_skips_paired_and_cools_down(monkeypatch):
    pair.book.upsert({"hash": "RICE-P3A01-AAAAAA", "crop": "水稻", "table": "records_rice_aaaaaa", "probe_id": "P3A-01"})
    assert pair.auto_pair("P3A-01")["skipped"] == "already_paired"

    calls = []
    monkeypatch.setattr(pair, "pair_probe", lambda pid: calls.append(pid) or {"ok": True, "status": "paired_new"})

    assert pair.auto_pair("P4B-01", background=False)["status"] == "paired_new"
    assert pair.auto_pair("P4B-01", background=False)["skipped"] == "cooldown"
    assert calls == ["P4B-01"]


# -- 轮训报告 ----------------------------------------------------------------
def test_run_patrol_writes_report_and_history():
    t0 = 1_000_000.0
    sensing.book.ingest(heartbeat_frame(), now=t0)

    report = patrol.run_patrol(now=datetime(2026, 12, 11, 6, 0, tzinfo=TZ))

    assert report["slot"] == "06:00"
    assert report["summary"]["probes"] == 1
    assert report["summary"]["alarms"] == 1
    assert report["next_run_at"].endswith("12:00:00+08:00")

    state = Path(".agent/state")
    assert (state / "patrol.json").is_file()
    assert (state / "patrol.jsonl").read_text(encoding="utf-8").strip()


def test_run_patrol_collects_window_stats_for_paired_probe():
    table = pair.open_table("水稻", "RICE-P3A01-BBBBBB")["table"]
    pair.book.upsert({"hash": "RICE-P3A01-BBBBBB", "crop": "水稻", "table": table, "probe_id": "P3A-01"})
    now_iso = datetime.now().astimezone()
    pair.append_readings(table, [
        {"ts": (now_iso - timedelta(minutes=m)).isoformat(timespec="seconds"), "probe_id": "P3A-01",
         "readings": json.dumps({"ph": 6.0 + m / 100}), "units": json.dumps({"ph": ""})}
        for m in (5, 10, 15)
    ])
    sensing.book.ingest(heartbeat_frame(), now=None)

    report = patrol.run_patrol(window_hours=24)

    stats = report["probes"][0]["window"]["metrics"]["ph"]
    assert stats["n"] == 3
    assert stats["min"] < stats["max"]
    assert report["actions"]["maintenance"]["tables"][0]["table"] == table


def test_run_patrol_auto_pairs_unpaired_probe(monkeypatch):
    sensing.book.ingest(heartbeat_frame("P3A-01", type="soil", crop="水稻"), now=None)
    attempts = []
    monkeypatch.setattr(pair, "auto_pair", lambda pid, **kw: attempts.append(pid) or {"ok": True, "status": "started"})

    report = patrol.run_patrol()

    assert report["summary"]["unpaired"] == 1
    assert attempts == ["P3A-01"]


# -- 接口 --------------------------------------------------------------------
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


def test_patrol_api_status_and_run(server):
    with urllib.request.urlopen(f"{server}/api/patrol") as resp:
        status = json.load(resp)
    assert status["hours"] == [0, 6, 12, 18]
    assert status["running"] is False  # AGENT_PATROL=off

    request = urllib.request.Request(
        f"{server}/api/patrol",
        data=json.dumps({"action": "run"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as resp:
        payload = json.load(resp)
    assert payload["ok"] is True
    assert payload["report"]["slot"].endswith(":00")


def test_chart_endpoint_reports_contract_and_missing_probe(server):
    with urllib.request.urlopen(f"{server}/api/chart?probe_id=NOPE-01&hours=24") as resp:
        payload = json.load(resp)

    assert payload["implemented"] is True
    assert payload["endpoint"] == "/api/chart"
    assert payload["query"]["metric"]  # 契约字段还在
    assert payload["ok"] is False


def test_chart_endpoint_returns_metrics_and_series(server):
    table = pair.open_table("水稻", "RICE-P3A01-CCCCCC")["table"]
    pair.book.upsert({"hash": "RICE-P3A01-CCCCCC", "crop": "水稻", "table": table, "probe_id": "P3A-01"})
    pair.append_readings(table, [
        {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "probe_id": "P3A-01",
         "readings": json.dumps({"ph": 6.1, "available_p": 14.0}), "units": json.dumps({"ph": "", "available_p": "mg/kg"})},
    ])
    sensing.book.ingest(heartbeat_frame(msg_type="telemetry", readings={"ph": 6.1, "available_p": 14.0},
                                        units={"ph": "", "available_p": "mg/kg"}), now=None)

    with urllib.request.urlopen(f"{server}/api/chart?probe_id=P3A-01&hours=24") as resp:
        payload = json.load(resp)

    assert payload["ok"] is True
    assert payload["crop"] == "水稻"
    assert payload["system"] == "soil"
    keys = {metric["key"]: metric for metric in payload["metrics"]}
    assert keys["ph"]["optimal"] == [5.5, 6.5]
    assert keys["ph"]["level"] == "ok"
    assert keys["available_p"]["unit"] == "mg/kg"
    assert payload["series"][0]["metric"] in {"ph", "available_p"}
    assert payload["x"] == "ts"
