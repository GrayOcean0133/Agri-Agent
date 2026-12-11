# -*- coding: utf-8 -*-
"""插件7：主动轮训（每日 00 / 06 / 12 / 18）＋ 图表接入口（先留空）。

轮训不是给模型发消息，而是把「该看的四件事」定时做成一份可读的 JSON 报告：

    点名   在线心跳超过 30 分钟的探针 → alarms（界面上也报警）
    补配   在线但没配对的探针 → 触发配对（走 p6 的 auto_pair，带冷却）
    看数   每台探针最近 24h 的窗口统计（样本数 / 均值 / 极值 / 最新值）
    维护   日志表归档 + 单探针 65535 条滚动裁剪

报告落 `.agent/state/patrol.json`（最近一次）与 `.agent/state/patrol.jsonl`（历史，保留 200 条）。

图表接入口 `/api/chart` 已经实现：`series` 是扁平三元组（ts/probe_id/metric/value），
`metrics` 附加阈值与判定，探针页的 SVG 浓度图就用它；换图表库（ECharts/Chart.js）不用改后端。

工具：patrol_now / patrol_status / patrol_report
接口：GET /api/patrol（状态+最近报告）· POST /api/patrol {"action":"run"} · GET /api/chart（占位）
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from agent import page, tool

__all__ = [
    "PATROL_HOURS",
    "patrol_hours",
    "next_run_at",
    "run_patrol",
    "patrol_status",
    "ensure_scheduler",
    "stop_scheduler",
    "patrol_now",
    "CHART_CONTRACT",
]

STATE_REL = Path(".agent/state")
HISTORY_KEPT = 200
CHART_CONTRACT: Dict[str, Any] = {
    "endpoint": "/api/chart",
    "implemented": True,
    "purpose": "给前端图表用的时间序列接入口（探针浓度统计 + 走势）",
    "query": {"probe_id": "可选，留空=全部", "metric": "可选，如 ph/available_p", "hours": "可选，默认 24"},
    "series": {"ts": "ISO8601", "probe_id": "str", "metric": "str", "value": "number"},
    "response": {"ok": True, "x": "ts", "y": "value", "series": [{"ts": "...", "probe_id": "...", "metric": "...", "value": 0}]},
    "note": "series 是扁平三元组（ts/probe_id/metric/value），metrics 附带阈值与判定；前端换图表库不用改后端",
}


def patrol_hours() -> List[int]:
    raw = os.environ.get("AGENT_PATROL_HOURS", "0,6,12,18")
    hours = []
    for chunk in str(raw).replace("，", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            hour = int(chunk) % 24
        except ValueError:
            continue
        if hour not in hours:
            hours.append(hour)
    return sorted(hours) or [0, 6, 12, 18]


PATROL_HOURS = patrol_hours()


def next_run_at(now: Optional[datetime] = None, hours: Optional[List[int]] = None) -> datetime:
    """下一次轮训时刻：当天剩余整点里最近的一个，否则明天第一个。"""
    base = now or datetime.now().astimezone()
    slots = hours or patrol_hours()
    for hour in slots:
        candidate = base.replace(hour=hour, minute=0, second=0, microsecond=0)
        if candidate > base:
            return candidate
    first = base.replace(hour=slots[0], minute=0, second=0, microsecond=0)
    return first + timedelta(days=1)


def _state_dir() -> Path:
    return Path.cwd() / STATE_REL


def _module(name: str) -> Any:
    return sys.modules.get(name)


def _slot_label(stamp: datetime) -> str:
    return f"{stamp.hour:02d}:00"


def run_patrol(
    now: Optional[datetime] = None,
    *,
    window_hours: float = 24.0,
    keep_days: float = 90.0,
    auto_pair_unpaired: bool = True,
) -> Dict[str, Any]:
    """跑一次轮训并落盘报告；纯函数式（不依赖调度线程），可被工具/测试直接调用。"""
    stamp = now or datetime.now().astimezone()
    sensing = _module("agent_plugin_p5_probe_ui")
    pairing = _module("agent_plugin_p6_pairing")

    snapshot = sensing.book.snapshot() if sensing is not None else {"probes": [], "summary": {}}
    probes = list(snapshot.get("probes") or [])
    alarms = list(snapshot.get("summary", {}).get("alarms") or [])

    unpaired: List[str] = []
    auto_paired: List[Dict[str, Any]] = []
    windows: Dict[str, Any] = {}
    maintenance: Optional[Dict[str, Any]] = None

    if pairing is not None:
        for row in probes:
            probe_id = str(row.get("probe_id"))
            paired = pairing.book.by_probe(probe_id)
            if paired is None:
                if row.get("crop"):
                    unpaired.append(probe_id)
                    if auto_pair_unpaired:
                        auto_paired.append(pairing.auto_pair(probe_id, background=False))
                continue
            if row.get("status") in {"online", "stale"}:
                windows[probe_id] = pairing.probe_window(probe_id, hours=window_hours)
        maintenance = pairing.probe_maintenance(keep_days=keep_days)

    report = {
        "generated_at": stamp.isoformat(timespec="seconds"),
        "slot": _slot_label(stamp),
        "hours": patrol_hours(),
        "summary": {
            "probes": len(probes),
            "online": int(snapshot.get("summary", {}).get("online") or 0),
            "alarms": len(alarms),
            "unpaired": len(unpaired),
            "windows": len(windows),
            "auto_paired": len(auto_paired),
        },
        "alarms": alarms,
        "unpaired": unpaired,
        "probes": [
            {
                "probe_id": row.get("probe_id"),
                "status": row.get("status"),
                "alarm": row.get("alarm"),
                "heartbeat_age_s": row.get("heartbeat_age_s"),
                "crop_age_s": row.get("crop_age_s"),
                "window": windows.get(str(row.get("probe_id"))),
            }
            for row in probes
        ],
        "actions": {"auto_pair": auto_paired, "maintenance": maintenance},
        "next_run_at": next_run_at(stamp).isoformat(timespec="seconds"),
    }

    _save_report(report)
    return report


def _save_report(report: Dict[str, Any]) -> None:
    directory = _state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "patrol.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    history = directory / "patrol.jsonl"
    lines = []
    if history.is_file():
        try:
            lines = history.read_text(encoding="utf-8").splitlines()[-HISTORY_KEPT:]
        except OSError:
            lines = []
    lines.append(json.dumps({"generated_at": report["generated_at"], "summary": report["summary"],
                             "alarms": [a.get("probe_id") for a in report["alarms"]]}, ensure_ascii=False))
    history.write_text("\n".join(lines[-HISTORY_KEPT:]) + "\n", encoding="utf-8")


# -- 调度 --------------------------------------------------------------------
_scheduler: Dict[str, Any] = {"thread": None, "running": False, "last_run": None, "next_run": None, "error": ""}


def _loop() -> None:
    while _scheduler.get("running"):
        try:
            target = _scheduler.get("next_run") or next_run_at()
            _scheduler["next_run"] = target
            while _scheduler.get("running"):
                now = datetime.now().astimezone()
                remain = (target - now).total_seconds()
                if remain <= 0:
                    break
                time.sleep(min(30.0, max(1.0, remain)))

            if not _scheduler.get("running"):
                break
            report = run_patrol()
            _scheduler["last_run"] = report["generated_at"]
            _scheduler["next_run"] = next_run_at()
        except Exception as exc:  # 轮训挂了也不能把进程带走
            _scheduler["error"] = f"{type(exc).__name__}: {exc}"
            time.sleep(30.0)


def ensure_scheduler() -> Dict[str, Any]:
    """按需启动调度线程；`AGENT_PATROL=off` 可关掉。"""
    if os.environ.get("AGENT_PATROL", "on").lower() in {"off", "0", "false", "no"}:
        return patrol_status()

    thread = _scheduler.get("thread")
    if thread is not None and thread.is_alive():
        return patrol_status()

    _scheduler.update({"running": True, "next_run": next_run_at(), "error": ""})
    thread = threading.Thread(target=_loop, name="patrol", daemon=True)
    _scheduler["thread"] = thread
    thread.start()
    return patrol_status()


def stop_scheduler() -> None:
    _scheduler["running"] = False
    _scheduler["thread"] = None


def patrol_status() -> Dict[str, Any]:
    thread = _scheduler.get("thread")
    latest = _load_report()
    return {
        "ok": True,
        "running": bool(thread is not None and thread.is_alive()),
        "hours": patrol_hours(),
        "next_run_at": (_scheduler.get("next_run") or next_run_at()).isoformat(timespec="seconds"),
        "last_run": _scheduler.get("last_run") or (latest or {}).get("generated_at"),
        "error": _scheduler.get("error") or "",
        "state_file": str(_state_dir() / "patrol.json"),
        "latest_summary": (latest or {}).get("summary"),
    }


def _load_report() -> Optional[Dict[str, Any]]:
    path = _state_dir() / "patrol.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# -- 工具 --------------------------------------------------------------------
@tool("patrol_now")
def patrol_now(window_hours: float = 24.0) -> Dict[str, Any]:
    """立即执行一次主动轮训（点名报警 / 补配对 / 24h 窗口统计 / 日志维护），返回报告摘要。"""
    report = run_patrol(window_hours=window_hours)
    return {"ok": True, "report": report}


@tool("patrol_status")
def patrol_status_tool() -> Dict[str, Any]:
    """查看轮训调度状态：下次几点跑、上次几点跑、时间点配置与最近一次摘要。"""
    return ensure_scheduler() | {"ok": True}


@tool("patrol_report")
def patrol_report() -> Dict[str, Any]:
    """读最近一次轮训报告（含每台探针的心跳年龄与 24h 窗口统计）。"""
    report = _load_report()
    if report is None:
        return {"ok": False, "error": "还没有轮训报告", "hint": "先 patrol_now 或等 00/06/12/18"}
    return {"ok": True, "report": report}


# -- 接口 --------------------------------------------------------------------
def _json_bytes(payload: Any) -> Tuple[str, bytes]:
    return "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")


@page("/api/patrol", description="主动轮训状态与报告（GET）／手动触发（POST）", methods=("GET", "POST"))
def _patrol_api(request) -> Tuple[str, bytes]:
    """GET 看状态与最近报告；POST {"action":"run"} 立刻跑一次。"""
    if request.method == "GET":
        params = parse_qs(request.query or "")
        if (params.get("mode") or [""])[0] == "report":
            return _json_bytes(patrol_report())
        ensure_scheduler()
        return _json_bytes(patrol_status())
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_bytes({"ok": False, "error": "body 不是合法 JSON"})
    action = str(payload.get("action") or "run")
    if action != "run":
        return _json_bytes({"ok": False, "error": f"未知 action {action!r}"})
    return _json_bytes({"ok": True, "report": run_patrol()})


BASELINE_PATH = Path(__file__).resolve().parents[1] / "data" / "rice_baseline.json"


def _short_unit(unit: str) -> str:
    """去掉中文括注（mg/kg（Olsen-P…）→ mg/kg），保留 cmol(+)/kg 这类单位自带括号。"""
    text = str(unit or "").strip()
    for separator in ("（", "("):
        head, _, tail = text.partition(separator)
        if tail and re.search(r"[\u4e00-\u9fa5]", tail):
            return head.strip()
    return text


def _baseline_meta() -> Dict[str, Dict[str, str]]:
    """土壤指标的中文名与单位，取自判据基线（唯一来源）。"""
    try:
        soil = json.loads(BASELINE_PATH.read_text(encoding="utf-8")).get("soil", {})
    except (OSError, json.JSONDecodeError):
        return {}
    units = soil.get("units") or {}
    meta = {}
    for key, spec in (soil.get("parameters") or {}).items():
        meta[key] = {"label": spec.get("label_zh", key), "unit": _short_unit(units.get(key, ""))}
    return meta


def _thresholds(crop: str, system: str, keys: List[str]) -> Dict[str, Dict[str, Any]]:
    """阈值统一从作物清单取；水培按配方值 ±20% 当适宜带。"""
    crop_db = _module("agent_plugin_p4_crop_db")
    if crop_db is None:
        return {}
    profile = crop_db.crop_profile(crop)
    if not profile.get("ok"):
        return {}
    node = profile["crop"]

    if system == "hydroponic":
        elements = (node.get("hydroponic") or {}).get("element_mg_per_L") or {}
        out = {}
        for key in keys:
            if key in elements:
                low = float(elements[key][0])
                out[key] = {"optimal": [round(low * 0.8, 3), round(low * 1.2, 3)], "unit": "mg/L"}
        return out

    soil = node.get("soil") or {}
    return {key: soil[key] for key in keys if key in soil}


def _level(value: Any, spec: Dict[str, Any]) -> str:
    """判定沿用养分插件那一套规则，避免两处口径漂移。"""
    nutrient = _module("agent_plugin_p3_nutrient_view")
    optimal = spec.get("optimal")
    if nutrient is not None and hasattr(nutrient, "_level") and isinstance(value, (int, float)):
        return nutrient._level(
            float(value), optimal, spec.get("critical_low"), spec.get("critical_high"), spec.get("acceptable")
        )
    if not optimal or len(optimal) != 2 or not isinstance(value, (int, float)):
        return "unknown"
    if float(value) < float(optimal[0]):
        return "low"
    if float(value) > float(optimal[1]):
        return "high"
    return "ok"


@page("/api/chart", description="图表时间序列接入口（探针浓度统计 + 24h 走势）")
def _chart_api(request) -> Tuple[str, bytes]:
    """按契约返回 series（扁平三元组）+ metrics（带阈值与判定的浓度统计）。"""
    params = parse_qs(request.query or "")
    probe_id = (params.get("probe_id") or [""])[0]
    try:
        hours = float((params.get("hours") or ["24"])[0])
    except ValueError:
        hours = 24.0

    sensing = _module("agent_plugin_p5_probe_ui")
    pairing = _module("agent_plugin_p6_pairing")
    if sensing is None or not probe_id:
        return _json_bytes({"ok": False, "implemented": True, "error": "需要 probe_id", **CHART_CONTRACT})

    device = next(
        (row for row in sensing.book.snapshot()["probes"] if row["probe_id"] == probe_id), None
    )
    if device is None:
        return _json_bytes({
            "ok": False,
            "implemented": True,
            "error": f"没有 {probe_id!r}",
            "probe_id": probe_id,
            **CHART_CONTRACT,
        })

    system = "hydroponic" if device.get("type") == "hydroponic" else "soil"
    crop = device.get("crop") or ""
    if pairing is not None:
        entry = pairing.book.by_probe(probe_id)
        crop = (entry or {}).get("crop") or crop

    trend = pairing.probe_trend(probe_id, hours=hours) if pairing is not None else {"ok": False}
    latest = dict(device.get("readings") or {})
    stats = (trend.get("metrics") if trend.get("ok") else {}) or {}
    series_map = (trend.get("series") if trend.get("ok") else {}) or {}

    keys = list(latest) or list(stats)
    meta = _baseline_meta() if system == "soil" else {}
    specs = _thresholds(crop, system, keys)

    metrics = []
    flat_series = []
    for key in keys:
        value = latest.get(key, (stats.get(key) or {}).get("latest"))
        spec = specs.get(key) or {}
        unit = spec.get("unit") or (meta.get(key, {}).get("unit") or device.get("units", {}).get(key, ""))
        points = series_map.get(key) or []
        metrics.append({
            "key": key,
            "label": meta.get(key, {}).get("label", key),
            "unit": unit,
            "value": value,
            "optimal": spec.get("optimal"),
            "critical_low": spec.get("critical_low"),
            "level": _level(value, spec),
            "n": (stats.get(key) or {}).get("n", 0),
            "mean": (stats.get(key) or {}).get("mean"),
            "min": (stats.get(key) or {}).get("min"),
            "max": (stats.get(key) or {}).get("max"),
            "points": points,
        })
        for ts, point in points:
            flat_series.append({"ts": ts, "probe_id": probe_id, "metric": key, "value": point})

    return _json_bytes({
        "ok": True,
        "implemented": True,
        "endpoint": "/api/chart",
        "probe_id": probe_id,
        "crop": crop,
        "system": system,
        "hours": hours,
        "x": "ts",
        "y": "value",
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "last_reading_at": trend.get("last_reading_at"),
        "samples": trend.get("samples", 0),
        "series": flat_series,
        "metrics": metrics,
    })
