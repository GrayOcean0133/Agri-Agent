# -*- coding: utf-8 -*-
"""插件5：探针管理界面（专门看探针情况）。

状态不猜不编：全部来自探针自己发的 `probe.net/1` 报文（生成器见 `tools/probe_sim.py`）。
三个入口，页面上都能触发：

    UDP 监听   默认 127.0.0.1:9100，打开页面即开始收
    回放文件   模拟器 `--transport file` 的 JSONL 产物
    手动注入   排障时直接塞一帧

心跳分两种，都跟着同一条链路走：

    在线心跳 heartbeat     只证明「我还活着」，不带上作物数据
    作物心跳 telemetry     顺带把作物情况报上来（读数 + 单位）

在线心跳只保留最近 30 分钟（`AGENT_PROBE_ALARM_MIN`），超过就在界面上报警——探针掉了没人知道
比数据缺一行严重得多。作物心跳单独记时间，页面上分别显示两个 age。

状态判定（`AGENT_PROBE_TTL` 默认 180 秒）：

    probe_offline 帧                 → offline
    超过 TTL 没更新                   → stale
    超过 TTL×4 没更新                 → offline（不掉的探针也不会永远显示在线）
    维护模式                          → maintenance
    在线心跳超过 30 分钟              → alarm（页面顶部红条 + 行标红）

身份 = (mac, ip)：同 MAC 换 IP 视为重新入网，同 IP 换 MAC 视为新设备。

页面 /probes · 接口 /api/probes（GET 快照，POST 管理动作）
工具 probe_list / probe_status / probe_replay
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from agent import page, tool

__all__ = [
    "ProbeBook",
    "_persist",
    "_auto_pair",
    "book",
    "ensure_listener",
    "stop_listener",
    "replay_file",
    "probe_list",
    "probe_status",
    "probe_replay",
    "PROBE_PAGE",
]

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPLAY = ROOT / "data" / "generated" / "probe_frames.jsonl"
TTL_DEFAULT = 180.0        # 在线心跳 60s 一次，3 个周期没来算超时
ALARM_DEFAULT = 1800.0     # 30 分钟：在线心跳断这么久就在界面上报警
AUTO_PAIR_COOLDOWN = 60.0
EVENTS_KEPT = 20
GLOBAL_EVENTS = 200

START, OFFLINE = "probe_online", "probe_offline"


def _now() -> float:
    return time.time()


def _ttl() -> float:
    try:
        return max(1.0, float(os.environ.get("AGENT_PROBE_TTL", TTL_DEFAULT)))
    except ValueError:
        return TTL_DEFAULT


def _alarm_after() -> float:
    try:
        return max(60.0, float(os.environ.get("AGENT_PROBE_ALARM_MIN", ALARM_DEFAULT)))
    except ValueError:
        return ALARM_DEFAULT


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "—"


class ProbeBook:
    """(mac, ip) → 设备状态；所有读写都在锁里，UDP 线程与页面线程共用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._events: deque = deque(maxlen=GLOBAL_EVENTS)
        self._frames = 0
        self._rejected = 0
        self._last_frame_at = 0.0

    # -- 写入 ---------------------------------------------------------------
    def reset(self) -> None:
        with self._lock:
            self._devices.clear()
            self._events.clear()
            self._frames = 0
            self._rejected = 0
            self._last_frame_at = 0.0

    def ingest(self, frame: Any, now: Optional[float] = None) -> Dict[str, Any]:
        if not isinstance(frame, dict):
            with self._lock:
                self._rejected += 1
            return {"ok": False, "error": "帧不是 JSON 对象"}

        identity = frame.get("identity") or {}
        mac = str(identity.get("mac") or "").upper()
        ip = str(identity.get("ip") or "")
        msg_type = str(frame.get("msg_type") or "")
        if not mac or not ip or not msg_type:
            with self._lock:
                self._rejected += 1
            return {"ok": False, "error": "缺 identity.mac / identity.ip / msg_type"}

        stamp = now if now is not None else _now()
        key = f"{mac}|{ip}"
        with self._lock:
            self._frames += 1
            self._last_frame_at = stamp
            device = self._devices.get(key)
            created = device is None
            if device is None:
                device = {
                    "key": key,
                    "mac": mac,
                    "ip": ip,
                    "probe_id": frame.get("probe_id") or mac,
                    "name": frame.get("name") or "",
                    "type": frame.get("type") or "",
                    "placement": frame.get("placement") or "",
                    "crop": frame.get("crop") or "",
                    "firmware": frame.get("firmware") or "",
                    "capabilities": list(frame.get("capabilities") or []),
                    "gateway_ip": identity.get("gateway_ip") or "",
                    "segment": identity.get("segment") or "",
                    "first_seen": stamp,
                    "last_seen": stamp,
                    "heartbeat_at": stamp,     # 在线心跳
                    "crop_at": 0.0,            # 作物心跳（带读数）
                    "last_msg": msg_type,
                    "hint": "online",
                    "seq": 0,
                    "boot_id": "",
                    "boot_count": 0,
                    "rssi_dbm": None,
                    "channel": None,
                    "latency_ms": None,
                    "readings": {},
                    "units": {},
                    "readings_at": 0.0,
                    "maintenance": False,
                    "conflict": False,
                    "counters": {"frames": 0, "heartbeats": 0, "telemetry": 0, "drops": 0, "rejoins": 0},
                    "events": deque(maxlen=EVENTS_KEPT),
                }
                self._devices[key] = device

            previous_hint = device["hint"]
            device.update(
                {
                    "probe_id": frame.get("probe_id") or device["probe_id"],
                    "name": frame.get("name") or device["name"],
                    "type": frame.get("type") or device["type"],
                    "placement": frame.get("placement") or device["placement"],
                    "crop": frame.get("crop") or device["crop"],
                    "firmware": frame.get("firmware") or device["firmware"],
                    "last_seen": stamp,
                    "last_msg": msg_type,
                    "seq": int(frame.get("seq") or 0),
                    "boot_id": str(frame.get("boot_id") or ""),
                    "boot_count": int(frame.get("boot_count") or 0),
                }
            )
            network = frame.get("network") or {}
            for field in ("rssi_dbm", "channel", "latency_ms"):
                if network.get(field) is not None:
                    device[field] = network[field]

            device["counters"]["frames"] += 1
            if msg_type == "telemetry":          # 作物心跳：顺带把在线心跳也续上
                device["counters"]["telemetry"] += 1
                device["readings"] = dict(frame.get("readings") or {})
                device["units"] = dict(frame.get("units") or {})
                device["readings_at"] = stamp
                device["crop_at"] = stamp
                device["heartbeat_at"] = stamp
            elif msg_type == "heartbeat":        # 在线心跳：只证明活着
                device["counters"]["heartbeats"] += 1
                device["heartbeat_at"] = stamp

            event: Optional[Dict[str, Any]] = None
            if msg_type == START:
                device["hint"] = "online"
                device["heartbeat_at"] = stamp
                if created:
                    event = {"type": "joined", "detail": "首次入网"}
                elif previous_hint != "online":
                    device["counters"]["rejoins"] += 1
                    event = {
                        "type": "rejoined",
                        "detail": f"重新入网 boot#{device['boot_count']} {device['ip']}",
                    }
            elif msg_type == OFFLINE:
                device["hint"] = "offline"
                device["counters"]["drops"] += 1
                event = {"type": "dropped", "detail": str(frame.get("reason") or "unknown")}

            if event is not None:
                event["at"] = stamp
                event["probe_id"] = device["probe_id"]
                device["events"].append(event)
                self._events.append(event)

            self._mark_conflicts()

            return {
                "ok": True,
                "key": key,
                "created": created,
                "event": event["type"] if event else "",
                "probe_id": device["probe_id"],
            }

    def _mark_conflicts(self) -> None:
        """同 IP 不同 MAC、同 MAC 不同 IP 都算冲突，页面上标出来。"""
        by_ip: Dict[str, set] = {}
        by_mac: Dict[str, set] = {}
        for device in self._devices.values():
            device["conflict"] = False
            by_ip.setdefault(device["ip"], set()).add(device["mac"])
            by_mac.setdefault(device["mac"], set()).add(device["ip"])

        for device in self._devices.values():
            if len(by_ip.get(device["ip"], set())) > 1 or len(by_mac.get(device["mac"], set())) > 1:
                device["conflict"] = True

    def set_maintenance(self, probe_id: str, on: bool) -> Dict[str, Any]:
        with self._lock:
            hit = 0
            for device in self._devices.values():
                if device["probe_id"] == probe_id or device["key"] == probe_id or device["mac"] == probe_id:
                    device["maintenance"] = bool(on)
                    hit += 1
        return {"ok": hit > 0, "updated": hit, "probe_id": probe_id, "maintenance": bool(on)}

    # -- 读取 ---------------------------------------------------------------
    def _alarm(self, device: Dict[str, Any], now: float, alarm_after: float) -> bool:
        """在线心跳断超过阈值就报警；维护中的探针不报。"""
        if device["maintenance"]:
            return False
        return (now - float(device.get("heartbeat_at") or device["first_seen"])) > alarm_after

    def _status(self, device: Dict[str, Any], now: float, ttl: float) -> str:
        if device["maintenance"]:
            return "maintenance"
        if device["hint"] == "offline":
            return "offline"
        age = now - device["last_seen"]
        if age > ttl * 4:
            return "offline"
        if age > ttl:
            return "stale"
        return "online"

    def snapshot(self, now: Optional[float] = None, ttl: Optional[float] = None) -> Dict[str, Any]:
        stamp = now if now is not None else _now()
        limit = ttl if ttl is not None else _ttl()
        with self._lock:
            devices = list(self._devices.values())
            frames, rejected, last_frame_at = self._frames, self._rejected, self._last_frame_at
            events = list(self._events)

        alarm_after = _alarm_after()
        rows: List[Dict[str, Any]] = []
        counts = {"online": 0, "stale": 0, "offline": 0, "maintenance": 0}
        alarms: List[Dict[str, Any]] = []
        for device in devices:
            status = self._status(device, stamp, limit)
            counts[status] += 1
            alarm = self._alarm(device, stamp, alarm_after)
            if alarm:
                alarms.append({
                    "probe_id": device["probe_id"],
                    "heartbeat_age_s": round(stamp - float(device.get("heartbeat_at") or device["first_seen"]), 1),
                    "status": status,
                })
            rows.append(
                {
                    "probe_id": device["probe_id"],
                    "name": device["name"],
                    "type": device["type"],
                    "placement": device["placement"],
                    "crop": device["crop"],
                    "mac": device["mac"],
                    "ip": device["ip"],
                    "gateway_ip": device["gateway_ip"],
                    "segment": device["segment"],
                    "firmware": device["firmware"],
                    "status": status,
                    "conflict": device["conflict"],
                    "last_msg": device["last_msg"],
                    "last_seen": device["last_seen"],
                    "age_s": round(stamp - device["last_seen"], 1),
                    "heartbeat_age_s": round(stamp - float(device.get("heartbeat_at") or device["first_seen"]), 1),
                    "crop_age_s": round(stamp - float(device.get("crop_at") or 0), 1) if device.get("crop_at") else None,
                    "alarm": alarm,
                    "boot_count": device["boot_count"],
                    "seq": device["seq"],
                    "rssi_dbm": device["rssi_dbm"],
                    "channel": device["channel"],
                    "latency_ms": device["latency_ms"],
                    "counters": dict(device["counters"]),
                    "readings": dict(device["readings"]),
                    "units": dict(device["units"]),
                    "readings_at": device["readings_at"],
                    "events": list(device["events"])[-5:],
                }
            )

        rows.sort(key=lambda row: ({"offline": 0, "stale": 1, "maintenance": 2, "online": 3}[row["status"]], row["probe_id"]))

        return {
            "summary": {
                "total": len(rows),
                **counts,
                "frames": frames,
                "rejected": rejected,
                "last_frame_at": last_frame_at,
                "ttl_s": limit,
                "alarm_min_s": alarm_after,
                "alarms": alarms,
                "alarm_count": len(alarms),
                "listener": listener_status(),
            },
            "probes": rows,
            "events": events[-12:],
        }

    def detail(self, probe_id: str, now: Optional[float] = None) -> Dict[str, Any]:
        snapshot = self.snapshot(now=now)
        for row in snapshot["probes"]:
            if probe_id in {row["probe_id"], row["mac"], f"{row['mac']}|{row['ip']}"}:
                return {"ok": True, "probe": row}
        return {"ok": False, "error": f"没有探针 {probe_id!r}", "known": [r["probe_id"] for r in snapshot["probes"]]}


book = ProbeBook()


# -- UDP 监听 ----------------------------------------------------------------
_listener: Dict[str, Any] = {"thread": None, "sock": None, "port": None, "error": "", "received": 0}


def _auto_pair(frame: Dict[str, Any], result: Dict[str, Any]) -> None:
    """新探针上线就自动问一次配对（配对插件自己做冷却与去重）。"""
    if not result.get("ok") or frame.get("msg_type") != START:
        return
    module = sys.modules.get("agent_plugin_p6_pairing")
    if module is None:
        return
    try:
        module.auto_pair(str(frame.get("probe_id") or ""))
    except Exception:  # 配对失败不影响在线感知
        pass


def _persist(frame: Dict[str, Any]) -> None:
    """把读数帧交给配对插件落进日志表（滚动保留 LOG_CAP 条）；没装配对插件就安静跳过。"""
    module = sys.modules.get("agent_plugin_p6_pairing")
    if module is None:
        return
    try:
        module.record_frame(frame)
    except Exception:  # 落盘失败不能拖垮在线感知
        pass


def _listen(host: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(0.5)
    try:
        sock.bind((host, port))
    except OSError as exc:
        _listener["error"] = f"{type(exc).__name__}: {exc}"
        sock.close()
        return

    _listener["sock"] = sock
    _listener["port"] = sock.getsockname()[1]
    while _listener.get("running", True):
        try:
            data, _addr = sock.recvfrom(65535)
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            frame = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            book.ingest({"msg_type": "", "identity": {}})
            continue
        _listener["received"] = int(_listener["received"]) + 1
        result = book.ingest(frame)
        _auto_pair(frame, result)
        _persist(frame)
    sock.close()


def ensure_listener() -> Dict[str, Any]:
    """第一次需要时起 UDP 监听；`AGENT_PROBE_LISTEN=off` 可关掉（测试用）。"""
    if os.environ.get("AGENT_PROBE_LISTEN", "on").lower() in {"off", "0", "false", "no"}:
        return listener_status()

    thread = _listener.get("thread")
    if thread is not None and thread.is_alive():
        return listener_status()

    host = os.environ.get("AGENT_PROBE_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("AGENT_PROBE_PORT", "9100"))
    except ValueError:
        port = 9100

    _listener.update({"error": "", "running": True})
    thread = threading.Thread(target=_listen, args=(host, port), name="probe-udp", daemon=True)
    _listener["thread"] = thread
    thread.start()
    for _ in range(20):  # 等它绑上端口，最多 1 秒
        if _listener.get("port") or _listener.get("error"):
            break
        time.sleep(0.05)
    return listener_status()


def stop_listener() -> None:
    _listener["running"] = False
    sock = _listener.get("sock")
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    _listener.update({"thread": None, "sock": None, "port": None})


def listener_status() -> Dict[str, Any]:
    thread = _listener.get("thread")
    return {
        "running": bool(thread is not None and thread.is_alive()),
        "port": _listener.get("port"),
        "error": _listener.get("error") or "",
        "received": int(_listener.get("received") or 0),
    }


# -- 回放与工具 --------------------------------------------------------------
def replay_file(path: Optional[str] = None) -> Dict[str, Any]:
    target = Path(str(path or DEFAULT_REPLAY)).expanduser()
    if not target.is_absolute():
        target = (Path.cwd() / target).resolve()
    if not target.is_file():
        return {"ok": False, "error": f"文件不存在：{target}", "hint": "先用 probe_sim --transport file 落盘"}

    accepted = rejected = 0
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            rejected += 1
            continue
        result = book.ingest(frame)
        accepted += 1 if result.get("ok") else 0
        rejected += 0 if result.get("ok") else 1

    return {"ok": True, "file": str(target), "accepted": accepted, "rejected": rejected}


@tool("probe_list")
def probe_list(status: str = "") -> Dict[str, Any]:
    """列出组网内所有探针的在线状态（online/stale/offline/maintenance）、最后心跳秒数、RSSI 与掉线次数，可按状态过滤。"""
    ensure_listener()
    snapshot = book.snapshot()
    wanted = str(status).strip().lower()
    rows = [row for row in snapshot["probes"] if not wanted or row["status"] == wanted]
    return {
        "ok": True,
        "summary": snapshot["summary"],
        "count": len(rows),
        "probes": [
            {key: row[key] for key in ("probe_id", "status", "type", "placement", "mac", "ip", "age_s", "rssi_dbm", "boot_count")}
            for row in rows
        ],
    }


@tool("probe_status")
def probe_status(probe_id: str) -> Dict[str, Any]:
    """看某台探针的详情：最新读数、最近事件（上线/掉线/重连）、掉线与重连次数。probe_id 可传 probe_id、mac 或 mac|ip。"""
    ensure_listener()
    return book.detail(str(probe_id))


@tool("probe_replay")
def probe_replay(path: str = "") -> Dict[str, Any]:
    """回放探针报文 JSONL（模拟器 --transport file 的产物），把历史帧灌进当前状态。"""
    return replay_file(path or str(DEFAULT_REPLAY))


# -- 页面 --------------------------------------------------------------------
def _json_bytes(payload: Any, status: int = 200) -> Tuple[str, bytes]:
    return "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")


@page("/api/probes", description="探针状态接口（GET 快照 / POST 管理动作）", methods=("GET", "POST"))
def _probes_api(request) -> Tuple[str, bytes]:
    """GET 返回状态快照；POST 支持 clear / replay / maintenance / inject。"""
    if request.method == "GET":
        ensure_listener()
        params = parse_qs(request.query or "")
        probe_id = (params.get("probe_id") or [""])[0]
        if probe_id:
            return _json_bytes(book.detail(probe_id))
        return _json_bytes({"ok": True, **book.snapshot()})

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_bytes({"ok": False, "error": "body 不是合法 JSON"}, 400)

    action = str(payload.get("action") or "").strip()
    if action == "clear":
        book.reset()
        return _json_bytes({"ok": True, "action": "clear"})
    if action == "replay":
        return _json_bytes(replay_file(payload.get("path") or str(DEFAULT_REPLAY)))
    if action == "maintenance":
        return _json_bytes(book.set_maintenance(str(payload.get("probe_id") or ""), bool(payload.get("on", True))))
    if action == "inject":
        frames = payload.get("frames")
        if isinstance(frames, list):
            results = [book.ingest(frame) for frame in frames]
            return _json_bytes({"ok": True, "injected": len(frames),
                                "accepted": sum(1 for r in results if r.get("ok"))})
        return _json_bytes(book.ingest(payload.get("frame") or {}))
    return _json_bytes({"ok": False, "error": f"未知 action {action!r}"}, 400)


@page("/probes", description="探针管理界面")
def _probes_page(request) -> Tuple[str, bytes]:
    """探针管理界面。"""
    return "text/html; charset=utf-8", PROBE_PAGE.encode("utf-8")


PROBE_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PROBES // 探针管理</title>
<style>
  :root { color-scheme: dark; --bg:#0a0d0c; --panel:#0f1513; --fg:#d6e2d9; --dim:#6f7f75;
          --ok:#4ec9b0; --warn:#d7ba7d; --bad:#e06c75; --idle:#7d8a86; --line:#1c2724; }
  * { box-sizing: border-box; }
  body { margin:0; height:100vh; display:flex; flex-direction:column; overflow:hidden;
         background:var(--bg); color:var(--fg);
         font:12.5px/1.6 "JetBrains Mono","Cascadia Code",Consolas,"Noto Sans Mono CJK SC",monospace; }
  header { flex:none; display:flex; flex-wrap:wrap; gap:10px; align-items:center;
           padding:12px 18px; border-bottom:1px solid var(--line); }
  h1 { margin:0; font-size:13px; letter-spacing:.18em; color:var(--ok); font-weight:600; }
  .pills { display:flex; gap:8px; flex-wrap:wrap; }
  .pill { border:1px solid var(--line); border-radius:999px; padding:2px 9px; color:var(--dim); }
  .pill b { color:var(--fg); font-weight:600; }
  .pill.online b { color:var(--ok); } .pill.stale b { color:var(--warn); }
  .pill.offline b { color:var(--bad); }
  button { background:#111815; color:var(--fg); border:1px solid var(--line);
           border-radius:4px; padding:4px 9px; font:inherit; cursor:pointer; }
  button:hover { border-color:var(--ok); color:var(--ok); }
  main { flex:1; min-height:0; overflow:auto; padding:14px 18px 18px;
         display:grid; grid-template-columns: minmax(0, 1fr) 264px; gap:16px; align-items:start; }
  .table-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:6px; }
  main > section { min-width: 0; }
  .llm-slot { flex:none; height:212px; margin:0 18px; border:1px solid var(--line);
              border-radius:6px; overflow:hidden; }
  .llm-slot:empty { display:none; }
  table { width:100%; border-collapse:collapse; }
  th, td { text-align:left; padding:5px 6px; border-bottom:1px solid var(--line); white-space:nowrap; }
  th { color:var(--dim); font-weight:400; letter-spacing:.06em; position:sticky; top:0; background:var(--bg); }
  tr.row { cursor:pointer; }
  tr.row:hover td { background:#101715; }
  tr.sel td { background:#12201c; }
  .chip { display:inline-block; min-width:64px; text-align:center; border-radius:3px;
          padding:1px 6px; font-size:11px; letter-spacing:.08em; }
  .chip.online { color:#04140f; background:var(--ok); }
  .chip.stale { color:#1a1408; background:var(--warn); }
  .chip.offline { color:#1c0a0c; background:var(--bad); }
  .chip.maintenance { color:#0c1210; background:var(--idle); }
  .conflict { color:var(--bad); margin-left:4px; }
  aside { background:var(--panel); border:1px solid var(--line); border-radius:6px; padding:12px; height:fit-content; }
  aside h2 { margin:0 0 8px; font-size:12px; letter-spacing:.14em; color:var(--dim); font-weight:400; }
  .kv { display:grid; grid-template-columns: 92px 1fr; gap:2px 8px; margin-bottom:10px; }
  .kv div:nth-child(odd) { color:var(--dim); }
  .reading { display:flex; justify-content:space-between; border-bottom:1px dashed var(--line); padding:2px 0; }
  .timeline { font-size:11.5px; color:var(--dim); }
  .timeline b { color:var(--fg); font-weight:500; }
  footer { flex:none; padding:4px 18px 8px; color:var(--dim); font-size:11.5px; }
  .dim { color:var(--dim); }
  .alarm-bar[hidden] { display:none; }
  .alarm-bar { grid-column:1 / -1; display:flex; flex-wrap:wrap; gap:8px; align-items:center;
               padding:6px 10px; border:1px solid var(--bad); border-radius:4px;
               background:rgba(224,108,117,.12); color:var(--bad); font-size:12px; }
  .alarm-bar b { color:#ffd7da; }
  tr.row.alarmed td { background:rgba(224,108,117,.10); }
  .age-bad { color:var(--bad); }
  aside { overflow:visible; }
  .minichart { display:block; margin:2px 0 6px; }
  .minichart text { font-size:9px; fill:var(--dim); }
  .minichart text.val { fill:var(--fg); text-anchor:end; }
  .minichart .track { fill:#101715; }
  .minichart .band { fill:rgba(78,201,176,.28); stroke:rgba(78,201,176,.55); stroke-width:.6; }
  .minichart .bar { fill:var(--ok); transition:width .9s cubic-bezier(.2,.8,.2,1); }
  .minichart .bar.low { fill:var(--warn); }
  .minichart .bar.bad { fill:var(--bad); }
  .minichart .bar.dim { fill:#3b4a45; }
  .minichart .spark { fill:none; stroke:var(--ok); stroke-width:1.2; stroke-linecap:round;
                      stroke-dasharray:1; stroke-dashoffset:1; transition:stroke-dashoffset 1s ease .12s; }
  .minichart .spark.low { stroke:var(--warn); }
  .minichart .spark.bad { stroke:var(--bad); }
  a { color:var(--ok); }
</style>
</head>
<body>
<header>
  <h1>PROBES // 探针管理</h1>
  <div class="pills" id="pills"></div>
  <span class="dim" id="listener"></span>
  <button id="btn-refresh" type="button">刷新</button>
  <button id="btn-pair" type="button">配对新探针</button>
  <button id="btn-replay" type="button">回放 JSONL</button>
  <button id="btn-clear" type="button">清空状态</button>
  <span class="dim" id="clock"></span>
</header>
<main>
  <div class="alarm-bar" id="alarm" hidden></div>
  <section class="table-wrap">
    <table>
      <thead><tr>
        <th>状态</th><th>探针</th><th>位置 / 类型</th><th>IP</th>
        <th>心跳</th><th>RSSI</th><th>配对（Hash）</th>
      </tr></thead>
      <tbody id="rows"><tr><td colspan="8" class="dim">加载中…</td></tr></tbody>
    </table>
  </section>
  <aside id="detail">
    <h2>详情</h2>
    <div class="dim">点左侧任意一行查看读数与事件。</div>
  </aside>
</main>
<section class="llm-slot" id="llm-slot" aria-label="LLM 控制台"></section>
<footer id="foot"></footer>
<script src="/api/llm/assets.js" data-mount="#llm-slot" defer></script>
<script>
const STATUS_ZH = { online: "在线", stale: "超时", offline: "离线", maintenance: "维护" };
let selected = new URLSearchParams(location.search).get("probe") || "";  // 支持 /probes?probe=P3A-01 直接看某台
window.__agentContext = selected ? { probe_id: selected } : {};
let paused = false;
let pairings = {};   // probe_id → {hash, table}，来自 /api/pairing
let logUsage = {};   // probe_id → {rows, cap}，来自 /api/pairing 的 tables.by_probe

function pairCell(probe) {
  const item = pairings[probe.probe_id];
  if (!item) return '<span class="dim">未配对</span>';
  return `<span title="表 ${item.table}">${String(item.hash).split("-").pop()}</span>`;
}

async function fetchPairings() {
  try {
    const response = await fetch("/api/pairing");
    const data = await response.json();
    pairings = {};
    logUsage = {};
    for (const item of data.pairings || []) pairings[item.probe_id] = item;
    for (const table of data.tables || []) {
      for (const [probeId, rows] of Object.entries(table.by_probe || {})) {
        logUsage[probeId] = { rows, cap: table.cap || 65535 };
      }
    }
  } catch (error) {
    pairings = {};   // 没装配对插件时不显示配对列
  }
}

const fmtAge = (sec) => sec < 60 ? `${sec.toFixed ? sec.toFixed(1) : sec}s` :
  (sec < 3600 ? `${Math.round(sec / 60)}min` : `${(sec / 3600).toFixed(1)}h`);

async function fetchState() {
  await fetchPairings();
  const response = await fetch("/api/probes");
  const data = await response.json();
  render(data);
}

function render(data) {
  const s = data.summary || {};
  document.getElementById("pills").innerHTML = [
    ["online", "在线", s.online || 0], ["stale", "超时", s.stale || 0],
    ["offline", "离线", s.offline || 0], ["", "维护", s.maintenance || 0],
  ].map(([cls, label, n]) => `<span class="pill ${cls}">${label} <b>${n}</b></span>`).join("") +
    `<span class="pill">共 <b>${s.total || 0}</b></span>`;

  const alarmEl = document.getElementById("alarm");
  const alarmNames = (s.alarms || []).map((item) => `${item.probe_id}(${Math.round(item.heartbeat_age_s / 60)}min)`);
  if (alarmNames.length) {
    alarmEl.hidden = false;
    alarmEl.innerHTML = `<b>⚠ 在线心跳超时 ${s.alarm_min_s / 60} 分钟</b>：${alarmNames.join(" · ")}`;
  } else {
    alarmEl.hidden = true;
  }

  const listener = s.listener || {};
  document.getElementById("listener").textContent = listener.running
    ? `UDP :${listener.port} · 收帧 ${listener.received} · 状态帧 ${s.frames} · 坏帧 ${s.rejected}`
    : `UDP 未监听${listener.error ? " · " + listener.error : ""}`;

  const rows = data.probes || [];
  document.getElementById("rows").innerHTML = rows.length ? rows.map((p) => `
    <tr class="row ${p.probe_id === selected ? "sel" : ""} ${p.alarm ? "alarmed" : ""}" data-probe="${p.probe_id}">
      <td><span class="chip ${p.status}">${STATUS_ZH[p.status] || p.status}</span></td>
      <td>${p.probe_id}${p.conflict ? '<span class="conflict" title="MAC/IP 冲突">⚠</span>' : ""}<div class="dim">${p.name || ""}</div></td>
      <td>${p.placement}<div class="dim">${p.type} · fw ${p.firmware || "—"}</div></td>
      <td>${p.ip}</td>
      <td class="${p.alarm ? "age-bad" : ""}">${fmtAge(p.heartbeat_age_s)}</td><td>${p.rssi_dbm ?? "—"}</td>
      <td>${pairCell(p)}</td>
    </tr>`).join("") : `<tr><td colspan="8" class="dim">还没有探针报文：启动模拟器或点「回放 JSONL」。</td></tr>`;

  document.getElementById("foot").innerHTML =
    `TTL ${s.ttl_s || "-"}s · 最近一帧 ${s.last_frame_at ? new Date(s.last_frame_at * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "—"}` +
    ` · 每 2 秒自动刷新 · <a href="/">← 回到终端</a> · <a href="/nutrients">养分视图</a>`;

  if (selected) renderDetail(rows.find((p) => p.probe_id === selected));
}

function renderDetail(probe) {
  const box = document.getElementById("detail");
  if (!probe) { box.innerHTML = `<h2>详情</h2><div class="dim">该探针已不在列表中。</div>`; return; }
  const readings = `<div id="chart-box" class="dim">加载浓度统计…</div>`;
  const events = (probe.events || []).map((e) =>
    `<div><b>${new Date(e.at * 1000).toLocaleTimeString("zh-CN", { hour12: false })}</b> ${e.type} · ${e.detail || ""}</div>`).join("")
    || `<div class="dim">暂无事件。</div>`;

  box.innerHTML = `
    <h2>${probe.probe_id} · ${STATUS_ZH[probe.status] || probe.status}</h2>
    <div class="kv">
      <div>位置</div><div>${probe.placement}</div>
      <div>身份</div><div>${probe.mac}<br>${probe.ip}</div>
      <div>网关</div><div>${probe.gateway_ip || "—"}</div>
      <div>会话</div><div>boot ${probe.boot_count} · seq ${probe.seq}</div>
      <div>丢/重连</div><div>${probe.counters.drops} / ${probe.counters.rejoins}</div>
      <div>在线心跳</div><div class="${probe.alarm ? "age-bad" : ""}">${fmtAge(probe.heartbeat_age_s)}前（${probe.last_msg}）</div>
      <div>作物心跳</div><div>${probe.crop_age_s === null ? "还没上报" : fmtAge(probe.crop_age_s) + "前"}</div>
      <div>日志</div><div>${logUsage[probe.probe_id] ? `${logUsage[probe.probe_id].rows} / ${logUsage[probe.probe_id].cap} 条（滚动保留）` : "暂无（未配对或还没读数）"}</div>
    </div>
    <h2>营养素浓度 · 24h</h2>${readings}
    <h2 style="margin-top:10px">最近事件</h2><div class="timeline">${events}</div>`;

  loadChart(probe.probe_id);
}

const CHART_LEVEL = { ok: "ok", low: "low", high: "bad", deficient: "bad", excess: "bad", missing: "dim", unknown: "dim" };
const chartCache = new Map();

function fmtNum(value) {
  if (typeof value !== "number") return "—";
  return Math.abs(value) >= 100 ? value.toFixed(0) : Math.abs(value) >= 10 ? value.toFixed(1) : value.toFixed(2);
}

function sparkPath(points, width, height) {
  const values = points.map((p) => p[1]).filter((v) => typeof v === "number");
  if (values.length < 2) return "";
  const lo = Math.min(...values), hi = Math.max(...values);
  const span = hi - lo || 1;
  return values.map((v, i) => {
    const x = (i / (values.length - 1)) * width;
    const y = height - ((v - lo) / span) * height;
    return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
}

function chartRow(metric, row) {
  const y = row * 26 + 2;
  const value = typeof metric.value === "number" ? metric.value : null;
  const optimal = Array.isArray(metric.optimal) ? metric.optimal : null;
  const scale = Math.max(value ?? 0, optimal ? optimal[1] : 0, 1e-9) * 1.15;
  const ratio = value === null ? 0 : Math.min(1.2, value / scale);
  const bandLo = optimal ? Math.max(0, optimal[0] / scale) : 0;
  const bandHi = optimal ? Math.min(1, optimal[1] / scale) : 0;
  const cls = CHART_LEVEL[metric.level] || "dim";
  const spark = sparkPath(metric.points || [], 40, 9);

  return `
    <text x="0" y="${y + 9}">${metric.label}</text>
    <rect class="track" x="70" y="${y + 1}" width="96" height="8" rx="4"></rect>
    <rect class="band" x="${(70 + bandLo * 96).toFixed(1)}" y="${y + 1}" width="${((bandHi - bandLo) * 96).toFixed(1)}" height="8" rx="4"></rect>
    <rect class="bar ${cls}" data-w="${(ratio * 96).toFixed(1)}" x="70" y="${y + 1}" width="0" height="8" rx="4"></rect>
    <text class="val" x="212" y="${y + 9}">${fmtNum(value)}${metric.unit ? " " + metric.unit : ""}</text>
    <path class="spark ${cls === "dim" ? "" : cls}" pathLength="1" d="${spark}" transform="translate(220 ${y - 1})"></path>`;
}

function renderChart(payload) {
  const box = document.getElementById("chart-box");
  if (!box) return;
  if (!payload.ok) {
    box.innerHTML = `<div class="dim">${payload.error || "暂无图表数据"}</div>`;
    return;
  }
  const metrics = payload.metrics || [];
  if (!metrics.length) {
    box.innerHTML = `<div class="dim">这台探针还没有读数帧。</div>`;
    return;
  }
  const signature = payload.probe_id + "|" + metrics.map((m) => `${m.key}:${m.value}`).join(",");
  if (box.dataset.signature === signature) return;   // 数据没变就不重播动画
  box.dataset.signature = signature;

  const height = metrics.length * 26 + 2;
  const svg = `<svg class="minichart" viewBox="0 0 262 ${height}" width="100%" height="${height}" role="img"
      aria-label="${payload.probe_id} 营养素浓度">${metrics.map(chartRow).join("")}</svg>`;
  box.className = "";
  box.innerHTML = `<div class="dim" style="margin-bottom:2px">${payload.crop || "-"} · ${payload.system} · ${payload.samples} 帧 / ${payload.hours}h</div>`
    + svg
    + `<div class="dim" style="font-size:10px">柱长 = 实测值 / 该指标适宜上限；绿带 = 适宜区间，右侧细线为 24h 走势</div>`;

  requestAnimationFrame(() => {
    box.querySelectorAll("rect.bar").forEach((rect) => rect.setAttribute("width", rect.dataset.w));
    box.querySelectorAll("path.spark").forEach((path) => { path.style.strokeDashoffset = "0"; });
  });
}

async function loadChart(probeId) {
  const box = document.getElementById("chart-box");
  if (!box) return;
  const cached = chartCache.get(probeId);
  if (cached) renderChart(cached);
  try {
    const response = await fetch(`/api/chart?probe_id=${encodeURIComponent(probeId)}&hours=24`);
    const payload = await response.json();
    chartCache.set(probeId, payload);
    renderChart(payload);
  } catch (error) {
    if (!cached) box.innerHTML = `<div class="dim">图表加载失败：${error}</div>`;
  }
}

async function action(payload) {
  const response = await fetch("/api/probes", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!data.ok) alert(data.error || "操作失败");
  await fetchState();
}

document.getElementById("rows").addEventListener("click", (event) => {
  const row = event.target.closest("tr.row");
  if (!row) return;
  selected = row.dataset.probe;
  if (window.AgentLLM) window.AgentLLM.setContext({ probe_id: selected });
  fetchState();
});
document.getElementById("btn-refresh").addEventListener("click", fetchState);
document.getElementById("btn-pair").addEventListener("click", async () => {
  const response = await fetch("/api/pairing", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "scan" }),
  }).catch(() => null);
  if (!response || !response.ok) { alert("配对插件未加载（/api/pairing 不可用）"); return; }
  const data = await response.json();
  const alive = Object.entries(data.summary || {}).filter(([, n]) => n).map(([k, n]) => `${k}×${n}`).join(" · ");
  alert(`扫描 ${data.scanned} 台：${alive || "无结果"}`);
  await fetchState();
});
document.getElementById("btn-replay").addEventListener("click", () => action({ action: "replay" }));
document.getElementById("btn-clear").addEventListener("click", () => {
  if (confirm("清空当前探针状态？")) action({ action: "clear" });
});

const tick = () => { document.getElementById("clock").textContent =
  new Date().toLocaleTimeString("zh-CN", { hour12: false }); };
setInterval(tick, 1000); tick();

setInterval(() => { if (!paused) fetchState().catch(() => {}); }, 2000);
fetchState().catch((error) => {
  document.getElementById("rows").innerHTML = `<tr><td colspan="8" class="dim">加载失败：${error}</td></tr>`;
});
</script>
</body>
</html>
"""
