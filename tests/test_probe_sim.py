# -*- coding: utf-8 -*-
"""探针组网模拟器：组网校验、报文序列、UDP 投递。"""

from __future__ import annotations

import importlib.util
import json
import socket
from datetime import datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load_sim():
    spec = importlib.util.spec_from_file_location("probe_sim", REPO / "tools" / "probe_sim.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sim = _load_sim()
START = datetime(2026, 12, 11, 9, 0, 0)


@pytest.fixture(scope="module")
def topology():
    return sim.load_topology()


def test_topology_is_valid_and_identity_is_mac_plus_ip(topology):
    assert sim.validate_topology(topology) == []

    probes = topology["probes"]
    assert len(probes) == 7
    assert len({p["mac"].upper() for p in probes}) == len(probes)
    assert len({p["ip"] for p in probes}) == len(probes)


def test_topology_rejects_duplicate_ip_and_outside_segment(topology):
    broken = json.loads(json.dumps(topology))
    broken["probes"][1]["ip"] = broken["probes"][0]["ip"]
    broken["probes"][1]["mac"] = broken["probes"][0]["mac"].lower()
    broken["probes"][2]["ip"] = "10.0.0.9"

    problems = sim.validate_topology(broken)
    assert any("ip" in item and "重复" in item for item in problems)
    assert any("mac" in item and "重复" in item for item in problems)
    assert any("不在网段" in item for item in problems)


def test_join_sends_one_online_frame_per_probe(topology):
    frames = sim.build_frames(topology, scenario="join", start=START)

    assert len(frames) == len(topology["probes"])
    assert {f["msg_type"] for f in frames} == {sim.ONLINE}
    assert all(f["seq"] == 1 and f["boot_count"] == 1 for f in frames)
    assert all(f["identity"]["mac"] and f["identity"]["ip"] for f in frames)
    assert all(f["identity"]["gateway_ip"] == "192.168.10.1" for f in frames)


def test_steady_alternates_heartbeat_and_telemetry(topology):
    frames = sim.build_frames(topology, scenario="steady", ticks=3, interval=5, start=START, telemetry_every=2)
    soil = [f for f in frames if f["probe_id"] == "P3A-01"]

    assert [f["msg_type"] for f in soil] == [sim.ONLINE, sim.TELEMETRY, sim.HEARTBEAT]
    assert [f["seq"] for f in soil] == [1, 2, 3]
    assert len({f["sent_at"] for f in soil}) == 3  # 每轮一个时间点

    telemetry = next(f for f in soil if f["msg_type"] == sim.TELEMETRY)
    assert telemetry["readings"]["ph"] > 0
    assert telemetry["units"]["ph"] == ""
    assert "readings" not in next(f for f in soil if f["msg_type"] == sim.HEARTBEAT)


def test_churn_offline_then_rejoins_with_new_boot_session(topology):
    frames = sim.build_frames(topology, scenario="churn", ticks=6, interval=5, start=START)
    columns = [(f["probe_id"], f["msg_type"], f["boot_count"], f["seq"]) for f in frames]

    dropped = [c for c in columns if c[1] == sim.OFFLINE]
    assert dropped, "churn 场景必须产生掉线帧"
    victim = dropped[0][0]

    after_drop = [c for c in columns if c[0] == victim and c[1] != sim.OFFLINE]
    first_drop_index = columns.index(dropped[0])
    rejoined = [c for c in after_drop if columns.index(c) > first_drop_index]

    assert rejoined[0][1] == sim.ONLINE
    assert rejoined[0][2] == 2  # boot_count 递增
    assert rejoined[0][3] == 1  # 新会话 seq 从 1 开始


def test_probe_stays_silent_while_offline(topology):
    frames = sim.build_frames(topology, scenario="churn", ticks=6, interval=5, start=START)
    victim = next(f["probe_id"] for f in frames if f["msg_type"] == sim.OFFLINE)
    timeline = [f for f in frames if f["probe_id"] == victim]

    offline_index = next(i for i, f in enumerate(timeline) if f["msg_type"] == sim.OFFLINE)
    rejoin_index = next(
        i for i, f in enumerate(timeline) if i > offline_index and f["msg_type"] == sim.ONLINE
    )

    assert rejoin_index == offline_index + 1  # 掉线期间不补发心跳
    assert timeline[rejoin_index]["boot_count"] == timeline[offline_index]["boot_count"] + 1


def test_frames_are_deterministic_for_same_seed(topology):
    first = sim.build_frames(topology, scenario="steady", ticks=3, interval=5, seed=7, start=START)
    second = sim.build_frames(topology, scenario="steady", ticks=3, interval=5, seed=7, start=START)
    third = sim.build_frames(topology, scenario="steady", ticks=3, interval=5, seed=8, start=START)

    assert first == second
    assert first != third


def test_udp_transport_delivers_one_datagram_per_frame(topology):
    frames = sim.build_frames(topology, scenario="join", start=START)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink:
        sink.bind(("127.0.0.1", 0))
        sink.settimeout(2)
        result = sim.send_udp(frames, sink.getsockname())

        received = []
        for _ in frames:
            data, _addr = sink.recvfrom(65535)
            received.append(json.loads(data.decode("utf-8")))

    assert result["sent"] == len(frames)
    assert result["errors"] == []
    assert [f["probe_id"] for f in received] == [f["probe_id"] for f in frames]


def test_file_transport_writes_jsonl(topology, tmp_path):
    frames = sim.build_frames(topology, scenario="join", start=START)
    out = tmp_path / "frames.jsonl"

    result = sim.write_file(frames, out)
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]

    assert result["sent"] == len(frames)
    assert len(lines) == len(frames)
    assert all(line["schema"] == sim.SCHEMA for line in lines)


def test_parse_collector_accepts_host_port_and_bare_port():
    assert sim.parse_collector("127.0.0.1:9100") == ("127.0.0.1", 9100)
    assert sim.parse_collector("9100") == ("127.0.0.1", 9100)
