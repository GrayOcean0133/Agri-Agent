# -*- coding: utf-8 -*-
"""探针配对插件：询问应答、Hash 判定、开表、登记表持久化。"""

from __future__ import annotations

import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from agent.builtins import register_all
from agent.registry import load_plugin_dir, registry as global_registry

REPO = Path(__file__).resolve().parents[1]

register_all()
load_plugin_dir(REPO / "plugins")
pair = sys.modules["agent_plugin_p6_pairing"]


class StubProbe:
    """最小探针应答端：照协议回 probe_pair，并把 probe_bind 存下来。"""

    def __init__(self, probe_id: str, crop=None, pair_hash=None):
        self.probe_id = probe_id
        self.crop = crop
        self.hash = pair_hash
        self.table = None
        self.bind_count = 0
        self._bound = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.3)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def endpoint(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            frame = json.loads(data.decode("utf-8"))
            msg_type = frame.get("msg_type")
            if msg_type == pair.INQUIRY:
                reply = {
                    "schema": pair.SCHEMA,
                    "msg_type": pair.PAIR_REPLY,
                    "challenge": frame.get("challenge"),
                    "probe_id": self.probe_id,
                    "crop": self.crop,
                    "hash": self.hash,
                    "identity": {"mac": "3C:71:BF:10:2A:09", "ip": "192.168.10.29"},
                    "sent_at": "2026-12-11T15:00:00+08:00",
                }
                self.sock.sendto(json.dumps(reply).encode(), (addr[0], int(frame["reply_port"])))
            elif msg_type == pair.BIND:
                self.crop = frame.get("crop")
                self.hash = frame.get("hash")
                self.table = frame.get("table")
                self.bind_count += 1
                self._bound.set()
                ack = {"schema": pair.SCHEMA, "msg_type": pair.BIND_ACK, "probe_id": self.probe_id}
                try:
                    self.sock.sendto(json.dumps(ack).encode(), (addr[0], int(frame["reply_port"])))
                except OSError:  # 用例结束关掉 socket 后 ack 发不出去，属正常
                    return

    def wait_bind(self, timeout: float = 2.0) -> bool:
        return self._bound.wait(timeout)

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """每个用例独立的工作目录：登记表与数据库都落在 tmp 里。"""
    monkeypatch.chdir(tmp_path)
    book = pair.PairingBook()
    monkeypatch.setattr(pair, "book", book)
    yield book


@pytest.fixture()
def probe_factory():
    created = []

    def make(probe_id="P3A-01", crop=None, pair_hash=None):
        stub = StubProbe(probe_id, crop=crop, pair_hash=pair_hash)
        created.append(stub)
        return stub

    yield make
    for stub in created:
        stub.close()


def use_endpoint(monkeypatch, probe_id: str, endpoint: str) -> None:
    monkeypatch.setattr(pair, "_probe_entry", lambda pid: {
        "probe_id": pid,
        "mac": "3C:71:BF:10:2A:01",
        "ip": "192.168.10.21",
        "crop": "水稻",
        "responder": endpoint,
    } if pid == probe_id else None)


# -- Hash 与开表 -------------------------------------------------------------
def test_issue_hash_is_readable_and_unique():
    first = pair.issue_hash("水稻", "P3A-01")
    second = pair.issue_hash("水稻", "P3A-01")

    assert first.startswith("RICE-P3A01-")
    assert len(first.split("-")[-1]) == 6
    assert first != second


def test_open_table_is_repeatable_and_crop_specific():
    first = pair.open_table("水稻", "RICE-P3A01-000001")
    again = pair.open_table("水稻", "RICE-P3A01-000001")
    other = pair.open_table("小麦", "WHEAT-P3A01-000002")

    assert first["table"] == again["table"] == "records_rice_000001"
    assert other["table"] == "records_wheat_000002"
    assert pair.pair_tables()["count"] == 2


# -- 日志表：单台 65535 条滚动更新 -------------------------------------------
def test_log_cap_is_65535_by_default():
    assert pair.LOG_CAP == 65535


def test_append_readings_keeps_only_newest_cap_rows():
    table = pair.open_table("水稻", "RICE-P3A01-0000AA")["table"]
    rows = [
        {"ts": f"2026-12-11T10:00:{index:02d}+08:00", "probe_id": "P3A-01", "seq": index,
         "readings": json.dumps({"ph": 6.0 + index / 100}), "units": json.dumps({"ph": ""})}
        for index in range(5)
    ]

    result = pair.append_readings(table, rows, cap=3)

    assert result["inserted"] == 5
    assert result["dropped"] == 2
    assert result["rows"]["P3A-01"] == 3

    tail = pair.probe_log_tail("P3A-01", limit=10)
    assert tail["total"] == 3
    assert [row["seq"] for row in tail["rows"]] == [4, 3, 2]  # 最新在前，最旧的两条被滚掉


def test_rolling_window_is_per_probe():
    table = pair.open_table("水稻", "RICE-P3A01-0000AB")["table"]
    rows = [
        {"ts": "t", "probe_id": "P3A-01", "seq": index, "readings": "{}", "units": "{}"}
        for index in range(4)
    ] + [
        {"ts": "t", "probe_id": "P3A-02", "seq": index, "readings": "{}", "units": "{}"}
        for index in range(2)
    ]

    pair.append_readings(table, rows, cap=3)

    counts = {entry["probe_id"]: entry["rows"] for entry in pair.probe_logs()["logs"]}
    assert counts["P3A-01"] == 3
    assert counts["P3A-02"] == 2  # 另一台不受影响


def test_record_frame_needs_pairing_and_telemetry():
    frame = {"msg_type": "telemetry", "probe_id": "P3A-01", "seq": 1,
             "sent_at": "2026-12-11T10:00:00+08:00",
             "identity": {"mac": "3C:71:BF:10:2A:01", "ip": "192.168.10.21"},
             "readings": {"ph": 6.1}, "units": {"ph": ""}}

    assert pair.record_frame(frame)["skipped"] == "unpaired"
    assert pair.record_frame({"msg_type": "heartbeat", "probe_id": "P3A-01"})["skipped"] == "not_telemetry"

    table = pair.open_table("水稻", "RICE-P3A01-0000AC")["table"]
    pair.book.upsert({"hash": "RICE-P3A01-0000AC", "crop": "水稻", "table": table, "probe_id": "P3A-01"})

    saved = pair.record_frame(frame)
    assert saved["ok"] is True
    assert saved["inserted"] == 1
    assert pair.probe_logs("P3A-01")["logs"][0]["rows"] == 1


def test_probe_logs_reports_cap_and_window():
    table = pair.open_table("水稻", "RICE-P3A01-0000AD")["table"]
    pair.book.upsert({"hash": "RICE-P3A01-0000AD", "crop": "水稻", "table": table, "probe_id": "P3A-01"})
    pair.append_readings(table, [
        {"ts": "2026-12-11T09:00:00+08:00", "probe_id": "P3A-01", "readings": "{}", "units": "{}"},
        {"ts": "2026-12-11T09:05:00+08:00", "probe_id": "P3A-01", "readings": "{}", "units": "{}"},
    ])

    entry = pair.probe_logs("P3A-01")["logs"][0]

    assert entry["cap"] == 65535
    assert entry["rows"] == 2
    assert entry["free"] == 65533
    assert entry["oldest"] == "2026-12-11T09:00:00+08:00"
    assert entry["newest"] == "2026-12-11T09:05:00+08:00"


# -- 握手判定 ----------------------------------------------------------------
def test_unpaired_probe_gets_new_hash_and_table(monkeypatch, probe_factory):
    stub = probe_factory()
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)

    result = pair.pair_probe("P3A-01")

    assert result["status"] == "paired_new"
    assert result["hash"].startswith("RICE-P3A01-")
    assert result["table"] == f"records_rice_{result['hash'].split('-')[-1].lower()}"
    assert result["bind_sent"] is True
    assert stub.wait_bind()
    assert stub.hash == result["hash"]  # 探针侧真的收到了凭证
    assert stub.table == result["table"]


def test_second_probe_pairs_ok_without_new_table(monkeypatch, probe_factory):
    stub = probe_factory()
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)

    first = pair.pair_probe("P3A-01")
    second = pair.pair_probe("P3A-01")

    assert second["status"] == "paired_ok"
    assert second["hash"] == first["hash"]
    assert second["table"] == first["table"]
    assert second["new_table"] is False
    assert pair.pair_tables()["count"] == 1


def test_crop_mismatch_opens_new_table(monkeypatch, probe_factory):
    stub = probe_factory(crop="水稻", pair_hash="RICE-P3A01-AAAAAA")
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)
    pair.book.upsert({"hash": "RICE-P3A01-AAAAAA", "crop": "小麦", "table": "records_wheat_aaaaaa", "probe_id": "P3A-01"})

    result = pair.pair_probe("P3A-01")

    assert result["status"] == "conflict"
    assert result["new_table"] is True
    assert result["table"] != "records_wheat_aaaaaa"
    assert "对不上" in result["reason"] or "Hash" in result["reason"]


def test_hash_reused_on_another_probe_is_rejected(monkeypatch, probe_factory):
    stub = probe_factory(pair_hash="RICE-P3A01-BBBBBB", crop="水稻")
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)
    pair.book.upsert({"hash": "RICE-P3A01-BBBBBB", "crop": "水稻", "table": "records_rice_bbbbbb", "probe_id": "P4B-02"})

    result = pair.pair_probe("P3A-01")

    assert result["status"] == "conflict"
    assert "P4B-02" in result["reason"]


def test_explicit_hash_wins_and_is_bound(monkeypatch, probe_factory):
    stub = probe_factory()
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)

    result = pair.pair_probe("P3A-01", pair_hash="RICE-MANUAL-000009")

    assert result["hash"] == "RICE-MANUAL-000009"
    assert result["table"] == "records_rice_000009"
    assert stub.wait_bind()
    assert stub.hash == "RICE-MANUAL-000009"


def test_silent_probe_reports_no_reply(monkeypatch):
    use_endpoint(monkeypatch, "P3A-01", "127.0.0.1:9")  # 无人监听

    result = pair.pair_probe("P3A-01", timeout=0.2)

    assert result["ok"] is False
    assert result["status"] == "no_reply"
    assert pair.pair_tables()["ok"] is False  # 没有开表


def test_weather_probe_is_skipped(monkeypatch):
    monkeypatch.setattr(pair, "_probe_entry", lambda pid: {
        "probe_id": pid, "type": "weather", "crop": "", "responder": "127.0.0.1:9",
    })

    result = pair.pair_probe("MET-01")

    assert result["status"] == "skipped"
    assert pair.pair_list()["count"] == 0


def test_unknown_probe_is_reported(monkeypatch):
    monkeypatch.setattr(pair, "_probe_entry", lambda pid: None)
    assert pair.pair_probe("NOPE-01")["status"] == "unknown_probe"


# -- 扫描与登记表 ------------------------------------------------------------
def test_pair_scan_covers_live_probes(monkeypatch, probe_factory):
    first = probe_factory("P3A-01")
    second = probe_factory("P3A-02")
    endpoints = {"P3A-01": first.endpoint, "P3A-02": second.endpoint}
    monkeypatch.setattr(pair, "_live_probes", lambda: {pid: {"probe_id": pid} for pid in endpoints})
    monkeypatch.setattr(pair, "_probe_entry", lambda pid: {
        "probe_id": pid, "crop": "水稻", "responder": endpoints[pid],
    } if pid in endpoints else None)

    result = pair.pair_scan()

    assert result["scanned"] == 2
    assert result["summary"]["paired_new"] == 2
    assert len(pair.pair_list()["pairings"]) == 2


def test_pairing_state_is_persisted(tmp_path, monkeypatch, probe_factory):
    stub = probe_factory()
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)
    pair.pair_probe("P3A-01")

    state_file = pair.book.path
    assert state_file.is_file()
    reloaded = json.loads(state_file.read_text(encoding="utf-8"))
    assert reloaded["pairings"][0]["probe_id"] == "P3A-01"
    assert reloaded["pairings"][0]["table"].startswith("records_rice_")


def test_pairing_api_contract(monkeypatch, probe_factory):
    import threading
    import urllib.request

    from agent import Kernel
    from agent.builtins.ui_http import build_server
    from agent.contracts import Memory, Provider
    from agent.registry import Registry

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

    stub = probe_factory()
    use_endpoint(monkeypatch, "P3A-01", stub.endpoint)

    reg = Registry()
    reg.register_provider(FakeProvider())
    reg.register_memory(SimpleMemory())
    for page in global_registry.pages.values():
        reg.register_page(page)

    server = build_server(Kernel(reg), port=0, max_steps=1)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/pairing",
            data=json.dumps({"action": "pair", "probe_id": "P3A-01"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as resp:
            payload = json.load(resp)

        assert payload["status"] == "paired_new"

        with urllib.request.urlopen(f"{base}/api/pairing") as resp:
            listing = json.load(resp)
        assert listing["pairings"][0]["probe_id"] == "P3A-01"
        assert listing["tables"][0]["table"].startswith("records_rice_")
        assert listing["tables"][0]["cap"] == 65535
        assert listing["tables"][0]["by_probe"] == {}  # 还没读数帧
    finally:
        server.shutdown()
        server.server_close()
