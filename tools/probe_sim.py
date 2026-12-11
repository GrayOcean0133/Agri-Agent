#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探针组网模拟器：按 Mac + IP 组网，产出「上线 / 心跳 / 读数 / 掉线」联网报文。

身份就是 (mac, ip)：同一 IP 换了 MAC 视为新设备，同一 MAC 换了 IP 视为重新入网。
所以每帧都带 `identity`，感知插件不需要额外的设备表也能判「谁上线了」。

一帧长这样（单行 JSON，一帧一个 UDP 数据报）：

    {
      "schema": "probe.net/1",
      "msg_type": "probe_online",          // probe_online | heartbeat | telemetry | probe_offline
      "seq": 1, "boot_id": "b-3A01-1", "boot_count": 1,
      "probe_id": "P3A-01", "name": "3A 田块 · 表层",
      "type": "soil", "placement": "田块-3A", "crop": "水稻", "firmware": "1.4.2",
      "identity": {"mac": "3C:71:BF:10:2A:01", "ip": "192.168.10.21",
                   "gateway_ip": "192.168.10.1", "gateway_mac": "B0:BE:76:11:22:01",
                   "segment": "192.168.10.0/24"},
      "network": {"rssi_dbm": -57, "channel": 6, "latency_ms": 12, "uptime_s": 4},
      "capabilities": ["soil_ph", "soil_ec", "..."],
      "readings": {"ph": 6.05, "ec": 0.56},   // 只有 telemetry 帧有
      "units": {"ph": "", "ec": "dS/m"},
      "sent_at": "2026-12-11T14:55:00+08:00",
      "scenario": "steady"
    }

心跳分两种（都在这条链路上）：

    heartbeat   在线心跳：只证明「我还活着」，不读数据
    telemetry   作物心跳：顺带把作物读数报上来（readings + units）

农场默认节奏（`--profile farm`）：在线心跳 60s 一次、作物心跳 120s 一次 ——
65535 条 × 2 分钟 ≈ 91 天，正好卡住「近三个月」的日志上限。

配对协议（中心 ↔ 探针，见 plugins/p6_pairing.py）：

    probe_inquiry  中心问：你是哪台、配对凭证是什么（challenge 防串包）
    probe_pair     探针答：{crop, hash}；没配过对就是 null
    probe_bind     中心发：{crop, hash, table}，探针存下，下次就能答上来

用法：
    python tools/probe_sim.py list                       # 看组网与 IP/MAC 分配
    python tools/probe_sim.py serve                      # 起探针应答端（配对用）
    python tools/probe_sim.py credentials                # 看探针已存的配对凭证
    python tools/probe_sim.py schema                     # 打印四类报文的样帧
    python tools/probe_sim.py run --scenario join        # 全部探针上线（发 UDP）
    python tools/probe_sim.py run --scenario steady --ticks 4 --interval 5
    python tools/probe_sim.py run --scenario churn --transport stdout --ticks 6 --interval 0
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import random
import select
import socket
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY_PATH = ROOT / "data" / "probes" / "network.json"
SAMPLES_PATH = ROOT / "data" / "rice_samples.json"
SCHEMA = "probe.net/1"

ONLINE, HEARTBEAT, TELEMETRY, OFFLINE = "probe_online", "heartbeat", "telemetry", "probe_offline"
# 节奏预设：demo 用秒级方便看，farm 按现场（在线心跳 60s / 作物心跳 120s）
PROFILES = {
    "demo": {"interval": 5.0, "telemetry_every": 2},
    "farm": {"interval": 60.0, "telemetry_every": 2},
}
INQUIRY, PAIR_REPLY, BIND, BIND_ACK = "probe_inquiry", "probe_pair", "probe_bind", "probe_bind_ack"
CRED_PATH = ROOT / "data" / "probes" / "credentials.json"
_UNITS = {
    "soil": {
        "ph": "",
        "ec": "dS/m",
        "organic_matter": "g/kg",
        "total_n": "g/kg",
        "available_p": "mg/kg",
        "available_k": "mg/kg",
        "cec": "cmol(+)/kg",
        "dtpa_fe": "mg/kg",
        "dtpa_mn": "mg/kg",
        "dtpa_zn": "mg/kg",
        "dtpa_cu": "mg/kg",
        "hotwater_b": "mg/kg",
    },
    "hydroponic": {"ph": "", "ec": "dS/m", "N": "mg/L", "P": "mg/L", "K": "mg/L", "Fe": "mg/L"},
    "weather": {"air_temp": "℃", "humidity": "%", "rainfall": "mm", "light": "klux"},
}


# -- 组网 -------------------------------------------------------------------
def load_topology(path: Optional[Path] = None) -> Dict[str, Any]:
    return json.loads(Path(path or TOPOLOGY_PATH).read_text(encoding="utf-8"))


def validate_topology(topology: Dict[str, Any]) -> List[str]:
    """返回问题清单：空列表表示组网可用。"""
    problems: List[str] = []
    meta = topology.get("meta") or {}
    probes = topology.get("probes") or []

    try:
        segment = ipaddress.ip_network(str(meta.get("segment", "")), strict=False)
    except ValueError:
        return ["meta.segment 不是合法网段"]

    gateway_ip = str((meta.get("gateway") or {}).get("ip", ""))
    if not gateway_ip or ipaddress.ip_address(gateway_ip) not in segment:
        problems.append(f"网关 {gateway_ip!r} 不在网段 {segment} 内")

    seen_mac: Dict[str, str] = {}
    seen_ip: Dict[str, str] = {}
    for probe in probes:
        probe_id = probe.get("probe_id", "?")
        mac = str(probe.get("mac", "")).upper()
        ip = str(probe.get("ip", ""))

        if len(mac.split(":")) != 6:
            problems.append(f"{probe_id} 的 mac 格式不对：{mac}")
        if mac in seen_mac:
            problems.append(f"mac {mac} 重复：{seen_mac[mac]} / {probe_id}")
        if ip in seen_ip:
            problems.append(f"ip {ip} 重复：{seen_ip[ip]} / {probe_id}")
        seen_mac[mac], seen_ip[ip] = probe_id, probe_id

        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            problems.append(f"{probe_id} 的 ip 格式不对：{ip!r}")
            continue
        if address not in segment:
            problems.append(f"{probe_id} 的 ip {ip} 不在网段 {segment} 内")
        if ip == gateway_ip:
            problems.append(f"{probe_id} 占用了网关地址 {ip}")

    if not probes:
        problems.append("probes 为空")
    return problems


# -- 读数 -------------------------------------------------------------------
def _load_sample_readings() -> Dict[str, Dict[str, float]]:
    if not SAMPLES_PATH.is_file():
        return {}
    cases = json.loads(SAMPLES_PATH.read_text(encoding="utf-8")).get("cases", [])
    return {case.get("id", ""): case.get("readings") or {} for case in cases}


def _jitter(rng: random.Random, value: float, ratio: float = 0.03) -> float:
    """按 ±ratio 抖动后保留两位：探针读数不会两次一模一样。"""
    return round(max(0.0, value * (1 + rng.uniform(-ratio, ratio))), 2)


def build_readings(probe: Dict[str, Any], rng: random.Random, samples: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    kind = probe.get("type", "soil")
    if kind == "weather":
        return {
            "air_temp": round(rng.uniform(14, 27), 1),
            "humidity": round(rng.uniform(55, 92), 1),
            "rainfall": round(max(0.0, rng.gauss(0.6, 1.4)), 1),
            "light": round(rng.uniform(0, 60), 1),
        }

    base = samples.get(str(probe.get("sample_case") or ""), {})
    units = _UNITS.get(kind, {})
    readings: Dict[str, float] = {}
    for key, value in base.items():
        if isinstance(value, (int, float)):
            readings[key] = _jitter(rng, float(value))
    if not readings:  # 没有样本可依时给一组保守默认值，仍然自描述
        readings = {"ph": round(rng.uniform(5.4, 6.8), 2), "ec": round(rng.uniform(0.3, 1.1), 2)}
    return {key: readings[key] for key in readings if key in units or not units}


def build_units(probe: Dict[str, Any], readings: Dict[str, float]) -> Dict[str, str]:
    units = _UNITS.get(probe.get("type", "soil"), {})
    return {key: units.get(key, "") for key in readings}


# -- 报文 -------------------------------------------------------------------
def _iso(start: datetime, offset_s: float) -> str:
    return (start + timedelta(seconds=offset_s)).isoformat(timespec="seconds")


def _frame(
    topo: Dict[str, Any],
    probe: Dict[str, Any],
    msg_type: str,
    *,
    seq: int,
    boot_id: str,
    boot_count: int,
    sent_at: str,
    scenario: str,
    rng: random.Random,
    uptime_s: int,
    readings: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    meta = topo.get("meta") or {}
    gateway = meta.get("gateway") or {}
    frame: Dict[str, Any] = {
        "schema": SCHEMA,
        "msg_type": msg_type,
        "seq": seq,
        "boot_id": boot_id,
        "boot_count": boot_count,
        "probe_id": probe.get("probe_id"),
        "name": probe.get("name"),
        "type": probe.get("type"),
        "placement": probe.get("placement"),
        "crop": probe.get("crop", ""),
        "firmware": probe.get("firmware", ""),
        "identity": {
            "mac": str(probe.get("mac", "")).upper(),
            "ip": probe.get("ip"),
            "gateway_ip": gateway.get("ip"),
            "gateway_mac": gateway.get("mac"),
            "segment": meta.get("segment"),
        },
        "network": {
            "rssi_dbm": int(rng.randint(-78, -41)),
            "channel": int(rng.choice([1, 6, 11])),
            "latency_ms": int(rng.randint(4, 60)),
            "uptime_s": uptime_s,
        },
        "capabilities": list(probe.get("capabilities") or []),
        "sent_at": sent_at,
        "scenario": scenario,
    }
    if msg_type in {ONLINE, HEARTBEAT}:
        frame["network"]["rssi_dbm"] = int(rng.randint(-78, -41))
    if msg_type == TELEMETRY:
        frame["readings"] = readings or {}
        frame["units"] = build_units(probe, readings or {})
    return frame


def _offline_frame(
    topo: Dict[str, Any],
    probe: Dict[str, Any],
    *,
    seq: int,
    boot_id: str,
    boot_count: int,
    sent_at: str,
    scenario: str,
    reason: str,
    last_seq: int,
) -> Dict[str, Any]:
    frame = _frame(
        topo, probe, OFFLINE,
        seq=seq, boot_id=boot_id, boot_count=boot_count,
        sent_at=sent_at, scenario=scenario,
        rng=random.Random(0), uptime_s=0,
    )
    frame["reason"] = reason
    frame["last_seq"] = last_seq
    return frame


def _churn_plan(topology: Dict[str, Any], ticks: int, seed: int) -> Dict[str, Dict[int, str]]:
    """churn 场景的时间表：{probe_id: {tick: 'offline'|'online'}}。"""
    probes = [p for p in topology.get("probes", []) if p.get("type") in {"soil", "hydroponic"}]
    if not probes or ticks < 3:
        return {}

    picker = random.Random(seed)
    victims = picker.sample(probes, k=min(2, len(probes)))
    plan: Dict[str, Dict[int, str]] = {}

    drop_tick = max(1, ticks // 2)
    for index, probe in enumerate(victims):
        entry = {drop_tick + index: "offline", min(drop_tick + index + 2, ticks - 1): "online"}
        plan[str(probe.get("probe_id"))] = entry
    return plan


def build_frames(
    topology: Dict[str, Any],
    *,
    scenario: str = "join",
    ticks: int = 1,
    interval: float = 5.0,
    seed: int = 42,
    start: Optional[datetime] = None,
    telemetry_every: int = 2,
) -> List[Dict[str, Any]]:
    """按场景生成报文序列（纯函数：不睡觉、不发包，方便测试与回放）。"""
    if scenario not in {"join", "steady", "churn"}:
        raise ValueError(f"未知场景：{scenario}（可选 join / steady / churn）")

    ticks = max(1, int(ticks))
    start = start or datetime.now().astimezone()
    rng = random.Random(seed)
    samples = _load_sample_readings()
    probes = list(topology.get("probes") or [])
    plan = _churn_plan(topology, ticks, seed) if scenario == "churn" else {}

    state: Dict[str, Dict[str, Any]] = {}
    for probe in probes:
        pid = str(probe.get("probe_id"))
        state[pid] = {
            "seq": 0,
            "boot_id": f"b-{pid}-1",
            "boot_count": 1,
            "online": False,
            "last_seq": 0,
        }

    frames: List[Dict[str, Any]] = []
    for tick in range(ticks):
        sent_at = _iso(start, tick * interval)
        for probe in probes:
            pid = str(probe.get("probe_id"))
            slot = state[pid]
            action = plan.get(pid, {}).get(tick) if plan else None

            if tick == 0:  # 开机：全部探针先报一次上线
                slot.update({"online": True, "seq": 1, "last_seq": 1})
                frames.append(
                    _frame(
                        topology, probe, ONLINE,
                        seq=1, boot_id=slot["boot_id"], boot_count=slot["boot_count"],
                        sent_at=sent_at, scenario=scenario, rng=rng, uptime_s=0,
                    )
                )
                continue

            if action == "offline" and slot["online"]:
                slot["seq"] += 1
                slot["online"] = False
                frames.append(
                    _offline_frame(
                        topology, probe,
                        seq=slot["seq"], boot_id=slot["boot_id"], boot_count=slot["boot_count"],
                        sent_at=sent_at, scenario=scenario, reason="link_lost", last_seq=slot["last_seq"],
                    )
                )
                continue

            if action == "online":  # 掉线后重新入网：换 boot 会话，seq 从 1 重来
                slot["boot_count"] += 1
                slot["boot_id"] = f"b-{pid}-{slot['boot_count']}"
                slot.update({"online": True, "seq": 1, "last_seq": 1})
                frames.append(
                    _frame(
                        topology, probe, ONLINE,
                        seq=1, boot_id=slot["boot_id"], boot_count=slot["boot_count"],
                        sent_at=sent_at, scenario=scenario, rng=rng, uptime_s=0,
                    )
                )
                continue

            if not slot["online"]:  # 掉线期间静默，不发心跳
                continue

            slot["seq"] += 1
            slot["last_seq"] = slot["seq"]
            uptime = int(tick * interval) + 1
            # 上线后的第一轮就带一次读数，之后每 telemetry_every 轮一次
            msg_type = TELEMETRY if (tick - 1) % max(1, telemetry_every) == 0 else HEARTBEAT
            readings = build_readings(probe, rng, samples) if msg_type == TELEMETRY else None
            frames.append(
                _frame(
                    topology, probe, msg_type,
                    seq=slot["seq"], boot_id=slot["boot_id"], boot_count=slot["boot_count"],
                    sent_at=sent_at, scenario=scenario, rng=rng, uptime_s=uptime,
                    readings=readings,
                )
            )
    return frames


# -- 配对：探针应答端 --------------------------------------------------------
def load_credentials(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    target = Path(path or CRED_PATH)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in (data.get("probes") or {}).items() if isinstance(v, dict)}


def save_credentials(creds: Dict[str, Dict[str, Any]], path: Optional[Path] = None) -> Path:
    target = Path(path or CRED_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"), "probes": creds}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _identity(probe: Dict[str, Any], topology: Dict[str, Any]) -> Dict[str, Any]:
    gateway = (topology.get("meta") or {}).get("gateway") or {}
    return {
        "mac": str(probe.get("mac", "")).upper(),
        "ip": probe.get("ip"),
        "gateway_ip": gateway.get("ip"),
        "segment": (topology.get("meta") or {}).get("segment"),
    }


def pair_reply_frame(probe: Dict[str, Any], topology: Dict[str, Any], challenge: str,
                     cred: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """探针的应答：没配对过就 crop/hash 都是 null。"""
    return {
        "schema": SCHEMA,
        "msg_type": PAIR_REPLY,
        "challenge": challenge,
        "probe_id": probe.get("probe_id"),
        "crop": (cred or {}).get("crop"),
        "hash": (cred or {}).get("hash"),
        "table": (cred or {}).get("table"),
        "identity": _identity(probe, topology),
        "firmware": probe.get("firmware", ""),
        "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def serve_pairing(
    topology: Dict[str, Any],
    *,
    host: Optional[str] = None,
    cred_path: Optional[Path] = None,
    duration: Optional[float] = None,
    verbose: bool = False,
) -> Dict[str, Any]:
    """为每台探针守一个 UDP 端口，处理 probe_inquiry / probe_bind。"""
    creds = load_credentials(cred_path)
    sockets: Dict[Any, Dict[str, Any]] = {}
    counters = {"inquiry": 0, "reply": 0, "bind": 0, "bad": 0}

    for probe in topology.get("probes") or []:
        port = int(probe.get("sim_port") or 0)
        if not port:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host or "127.0.0.1", port))
        except OSError as exc:
            print(f"× {probe.get('probe_id')} 端口 {port} 绑定失败：{exc}", file=sys.stderr)
            sock.close()
            continue
        sock.setblocking(False)
        sockets[sock] = probe

    if not sockets:
        return {**counters, "ports": [], "error": "没有可用端口"}

    ports = sorted(int(probe.get("sim_port") or 0) for probe in sockets.values())
    if verbose:
        print(f"[probe-sim] 应答端就绪：{len(ports)} 台探针 @ {', '.join(map(str, ports))}")
    deadline = time.time() + duration if duration else None

    try:
        while True:
            if deadline is not None and time.time() >= deadline:
                break
            ready, _, _ = select.select(list(sockets), [], [], 0.2)
            for sock in ready:
                probe = sockets[sock]
                try:
                    data, addr = sock.recvfrom(65535)
                    frame = json.loads(data.decode("utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    counters["bad"] += 1
                    continue

                msg_type = frame.get("msg_type")
                reply_port = int(frame.get("reply_port") or addr[1])
                if msg_type == INQUIRY:
                    counters["inquiry"] += 1
                    reply = pair_reply_frame(probe, topology, str(frame.get("challenge") or ""),
                                             creds.get(str(probe.get("probe_id"))))
                    sock.sendto(encode(reply), (addr[0], reply_port))
                    counters["reply"] += 1
                    if verbose:
                        print(f"[probe-sim] {probe.get('probe_id')} 应答 {reply['crop']}/{reply['hash']}")
                elif msg_type == BIND:
                    creds[str(probe.get("probe_id"))] = {
                        "crop": frame.get("crop"),
                        "hash": frame.get("hash"),
                        "table": frame.get("table"),
                        "bound_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    }
                    save_credentials(creds, cred_path)
                    counters["bind"] += 1
                    ack = {
                        "schema": SCHEMA,
                        "msg_type": BIND_ACK,
                        "probe_id": probe.get("probe_id"),
                        "hash": frame.get("hash"),
                        "identity": _identity(probe, topology),
                        "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    }
                    sock.sendto(encode(ack), (addr[0], reply_port))
                    if verbose:
                        print(f"[probe-sim] {probe.get('probe_id')} 已存凭证 {frame.get('crop')}/{frame.get('hash')}")
    except KeyboardInterrupt:
        pass
    finally:
        for sock in sockets:
            sock.close()

    return {**counters, "ports": ports, "credentials": str(cred_path or CRED_PATH)}


# -- 发送 -------------------------------------------------------------------
def encode(frame: Dict[str, Any]) -> bytes:
    """一帧一个数据报：单行 JSON + 换行，方便按行切分。"""
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def parse_collector(text: str) -> Tuple[str, int]:
    host, _, port = str(text).rpartition(":")
    if not host:
        host, port = "127.0.0.1", str(text)
    return host, int(port or 9100)


def send_udp(frames: Sequence[Dict[str, Any]], address: Tuple[str, int], *, interval: float = 0.0) -> Dict[str, Any]:
    """逐帧发 UDP；连不上就把错误记下来，不中断整轮模拟。"""
    sent, errors = 0, []
    last_tick: Optional[str] = None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for frame in frames:
            # 按 sent_at 分组：同一轮一起发，轮与轮之间才等待，跟真实探针节奏一致
            if last_tick is not None and interval > 0 and frame.get("sent_at") != last_tick:
                time.sleep(interval)
            last_tick = frame.get("sent_at")
            try:
                sock.sendto(encode(frame), address)
                sent += 1
            except OSError as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
    return {"sent": sent, "errors": errors, "target": f"{address[0]}:{address[1]}"}


def write_file(frames: Sequence[Dict[str, Any]], path: Path) -> Dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        for frame in frames:
            handle.write(encode(frame))
    return {"sent": len(frames), "errors": [], "target": str(path)}


def print_frames(frames: Sequence[Dict[str, Any]]) -> None:
    for frame in frames:
        sys.stdout.write(encode(frame).decode("utf-8"))


# -- 展示 -------------------------------------------------------------------
def describe(topology: Dict[str, Any]) -> str:
    meta = topology.get("meta") or {}
    gateway = meta.get("gateway") or {}
    probes = topology.get("probes") or []
    lines = [
        f"组网：{meta.get('name')}  网段 {meta.get('segment')}  协议 {meta.get('protocol')}",
        f"网关：{gateway.get('ip'):<15} {gateway.get('mac')}  {gateway.get('model')}",
        "",
        f"{'probe_id':<8} {'type':<10} {'ip':<15} {'mac':<18} {'placement':<10} 采集项",
    ]
    for probe in probes:
        caps = ",".join(probe.get("capabilities") or [])
        lines.append(
            f"{probe.get('probe_id', ''):<8} {probe.get('type', ''):<10} {probe.get('ip', ''):<15} "
            f"{str(probe.get('mac', '')).upper():<18} {probe.get('placement', ''):<10} {caps}"
        )
    problems = validate_topology(topology)
    lines.append("")
    lines.append("校验：" + ("通过" if not problems else "；".join(problems)))
    return "\n".join(lines)


def schema_sample(topology: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """四类报文各造一帧样张，给感知插件与文档用。"""
    probe = (topology.get("probes") or [{}])[0]
    rng = random.Random(7)
    readings = build_readings(probe, rng, _load_sample_readings())
    start = datetime.now().astimezone()
    common = dict(boot_id="b-P3A-01-1", boot_count=1, scenario="sample", rng=rng)

    return [
        (ONLINE, _frame(topology, probe, ONLINE, seq=1, sent_at=_iso(start, 0), uptime_s=0, **common)),
        (HEARTBEAT, _frame(topology, probe, HEARTBEAT, seq=2, sent_at=_iso(start, 5), uptime_s=5, **common)),
        (TELEMETRY, _frame(topology, probe, TELEMETRY, seq=3, sent_at=_iso(start, 10), uptime_s=10,
                           readings=readings, **common)),
        (OFFLINE, _offline_frame(topology, probe, seq=4, sent_at=_iso(start, 15), scenario="sample",
                                 reason="link_lost", last_seq=3, boot_id="b-P3A-01-1", boot_count=1)),
    ]


# -- CLI --------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="探针组网模拟器（Mac + IP，UDP 联网报文）")
    parser.add_argument("--topology", type=Path, default=TOPOLOGY_PATH, help="组网配置 JSON")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="打印组网与 IP/MAC 分配")
    sub.add_parser("schema", help="打印四类报文的样帧")
    sub.add_parser("credentials", help="打印探针侧已存的配对凭证")

    serve_parser = sub.add_parser("serve", help="起探针应答端（配对用）")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--duration", type=float, default=0.0, help="运行秒数，0 表示一直跑")
    serve_parser.add_argument("--cred-store", type=Path, default=CRED_PATH)
    serve_parser.add_argument("--reset-credentials", action="store_true", help="先清空凭证（模拟出厂状态）")
    serve_parser.add_argument("--verbose", action="store_true")

    run_parser = sub.add_parser("run", help="按场景发报文")
    run_parser.add_argument("--scenario", choices=["join", "steady", "churn"], default="join")
    run_parser.add_argument("--profile", choices=sorted(PROFILES), default="demo",
                            help="节奏预设：demo 5s/轮；farm 60s/轮（在线心跳 60s、作物心跳 120s）")
    run_parser.add_argument("--ticks", type=int, default=1, help="轮数（join 场景固定 1 轮）")
    run_parser.add_argument("--interval", type=float, default=None, help="轮间隔秒数；0 表示不等待")
    run_parser.add_argument("--telemetry-every", type=int, default=None, help="每隔几轮带一次作物心跳")
    run_parser.add_argument("--collector", default="", help="UDP 接收端 host:port")
    run_parser.add_argument("--transport", choices=["udp", "file", "stdout"], default="udp")
    run_parser.add_argument("--out", type=Path, default=ROOT / "data" / "generated" / "probe_frames.jsonl")
    run_parser.add_argument("--seed", type=int, default=42)

    args = parser.parse_args(argv)
    topology = load_topology(args.topology)

    if args.command == "list" or args.command is None:
        print(describe(topology))
        return 0 if not validate_topology(topology) else 1

    if args.command == "credentials":
        print(json.dumps({"store": str(CRED_PATH), "probes": load_credentials()}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        if args.reset_credentials:
            save_credentials({}, args.cred_store)
        result = serve_pairing(
            topology,
            host=args.host,
            cred_path=args.cred_store,
            duration=args.duration or None,
            verbose=args.verbose,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0 if not result.get("error") else 1

    if args.command == "schema":
        for msg_type, frame in schema_sample(topology):
            print(f"### {msg_type}")
            print(json.dumps(frame, ensure_ascii=False, indent=2))
        return 0

    profile = PROFILES.get(args.profile, PROFILES["demo"])
    interval = args.interval if args.interval is not None else profile["interval"]
    telemetry_every = args.telemetry_every if args.telemetry_every is not None else profile["telemetry_every"]

    frames = build_frames(
        topology,
        scenario=args.scenario,
        ticks=1 if args.scenario == "join" else args.ticks,
        interval=interval,
        seed=args.seed,
        telemetry_every=telemetry_every,
    )

    if args.transport == "stdout":
        print_frames(frames)
        return 0

    if args.transport == "file":
        print(json.dumps(write_file(frames, args.out), ensure_ascii=False))
        return 0

    collector = args.collector or str((topology.get("meta") or {}).get("transport_hint", "")).replace("udp://", "")
    if not collector:
        print("需要 --collector host:port（或组网配置里的 transport_hint）", file=sys.stderr)
        return 2

    result = send_udp(frames, parse_collector(collector), interval=interval)
    print(json.dumps({"scenario": args.scenario, "frames": len(frames), **result}, ensure_ascii=False))
    return 0 if not result["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
