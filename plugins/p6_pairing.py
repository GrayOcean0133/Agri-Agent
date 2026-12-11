# -*- coding: utf-8 -*-
"""插件6：探针配对。

上线 → 问一句 → 对暗号 → 落表。协议只有三步（UDP JSON，和 `probe.net/1` 同一套报文）：

    中心 → 探针  probe_inquiry  {"challenge": "c-1a2b3c", "reply_port": 54321}
    探针 → 中心  probe_pair     {"challenge": "...", "crop": "水稻"|null, "hash": "..."|null}
    中心 → 探针  probe_bind     {"crop": "水稻", "hash": "...", "table": "records_rice_4f7c21"}

判定（`作物 + Hash` 一起看）：

    有 crop+hash 且与中心登记一致   → paired_ok   沿用原表
    hash = null（出厂/没配过对）    → paired_new  中心发 Hash，开新表
    hash 不认识 / 作物对不上        → conflict    中心发新 Hash，开新表

Hash 由中心服务（LLM）发放：`pair_probe` 允许直接传 hash；不传就用
`issue_hash()` 生成 `作物-Probe-六位十六进制`。落表在 `data/agent.db`，
表结构见 `TABLE_SQL`，每行一条读数帧。

工具：pair_probe / pair_scan / pair_list / pair_tables
接口：GET/POST /api/pairing（扫描、单台配对、看登记表）
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent import page, tool

__all__ = [
    "PairingBook",
    "auto_pair",
    "probe_window",
    "probe_maintenance",
    "LOG_CAP",
    "append_readings",
    "record_frame",
    "enforce_retention",
    "probe_logs",
    "probe_log_tail",
    "book",
    "issue_hash",
    "open_table",
    "handshake",
    "pair_probe",
    "pair_scan",
    "pair_list",
    "pair_tables",
    "TABLE_SQL",
]

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY = ROOT / "data" / "probes" / "network.json"
BASELINE = ROOT / "data" / "rice_baseline.json"
CATALOG = ROOT / "data" / "crops" / "crop_catalog.json"
STATE_REL = Path(".agent/state/pairings.json")
DB_REL = Path("data/agent.db")
SCHEMA = "probe.net/1"
INQUIRY, PAIR_REPLY, BIND, BIND_ACK = "probe_inquiry", "probe_pair", "probe_bind", "probe_bind_ack"
DEFAULT_ENDPOINT = "127.0.0.1:9201"
TIMEOUT = 1.5
ATTEMPTS = 2

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    probe_id TEXT,
    mac TEXT,
    ip TEXT,
    seq INTEGER,
    crop TEXT,
    readings TEXT,
    units TEXT
)
"""

# 单台探针的日志上限：2^16-1，典型小设备一次能存的条数
LOG_CAP = int(os.environ.get("AGENT_PROBE_LOG_CAP", "65535"))
INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_{table}_probe ON {table}(probe_id, id)"
# 只留最近 cap 条：id 小于「第 cap 条（从新到旧）」的一律删掉；不足 cap 时子查询为 NULL，不会误删
ROLL_SQL = """
DELETE FROM {table}
 WHERE probe_id = :probe_id
   AND id < (
        SELECT id FROM {table}
         WHERE probe_id = :probe_id
         ORDER BY id DESC LIMIT 1 OFFSET :offset
   )
"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _metric_aliases() -> Dict[str, str]:
    """中文名 → 指标 key：模型常写「有效磷」而不是 available_p，这里兜一下。"""
    if not BASELINE.is_file():
        return {}
    try:
        params = json.loads(BASELINE.read_text(encoding="utf-8"))["soil"]["parameters"]
    except (OSError, KeyError, json.JSONDecodeError):
        return {}
    return {str(spec.get("label_zh")): key for key, spec in params.items() if spec.get("label_zh")}


def _crop_slug(crop: str) -> str:
    """水稻 → rice（按作物清单），其它作物退化成 ascii 片段。"""
    name = str(crop or "").strip()
    if CATALOG.is_file():
        for item in json.loads(CATALOG.read_text(encoding="utf-8")).get("crops", []):
            if name and name in {item.get("name_zh"), item.get("id"), item.get("name_en")}:
                return str(item.get("name_en") or item.get("id") or "crop")
    slug = re.sub(r"[^a-zA-Z0-9]+", "", name).lower()
    return slug or "crop"


def issue_hash(crop: str, probe_id: str) -> str:
    """中心发放的配对码：作物 + 探针 + 6 位十六进制，够短能喊出来，也够唯一。"""
    crop_part = _crop_slug(crop).upper()
    probe_part = re.sub(r"[^A-Za-z0-9]+", "", str(probe_id or "")).upper() or "PROBE"
    return f"{crop_part}-{probe_part}-{secrets.token_hex(3).upper()}"


# -- 登记表 ------------------------------------------------------------------
class PairingBook:
    """登记表落盘在 .agent/state/pairings.json；不传路径就跟着当前工作目录走。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._explicit = Path(path) if path else None
        self.entries: List[Dict[str, Any]] = []
        self.load()

    @property
    def path(self) -> Path:
        return self._explicit or (Path.cwd() / STATE_REL)

    def load(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            self.entries = []
            return self.entries
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.entries = []
            return self.entries
        self.entries = [e for e in (data.get("pairings") or []) if isinstance(e, dict) and e.get("hash")]
        return self.entries

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": _now_iso(), "pairings": self.entries}
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def by_hash(self, value: str) -> Optional[Dict[str, Any]]:
        wanted = str(value or "").strip().upper()
        return next((e for e in self.entries if str(e.get("hash", "")).upper() == wanted), None)

    def by_probe(self, probe_id: str) -> Optional[Dict[str, Any]]:
        return next((e for e in self.entries if e.get("probe_id") == probe_id), None)

    def upsert(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.by_hash(entry["hash"])
        if existing is None:
            self.entries.append(entry)
            return entry
        existing.update(entry)
        return existing

    def remove_probe(self, probe_id: str) -> int:
        before = len(self.entries)
        self.entries = [e for e in self.entries if e.get("probe_id") != probe_id]
        return before - len(self.entries)


book = PairingBook()


# -- 开表 --------------------------------------------------------------------
def _db_path() -> Path:
    return (Path.cwd() / DB_REL).resolve()


def open_table(crop: str, pair_hash: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """按作物 + Hash 开一张读数表；同 Hash 再调就是同一张表。"""
    suffix = re.sub(r"[^a-z0-9]+", "", str(pair_hash).split("-")[-1].lower()) or secrets.token_hex(3)
    table = f"records_{_crop_slug(crop)}_{suffix}"[:60]
    path = Path(db_path) if db_path else _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path)
    try:
        ensure_log_table(conn, table)
        if _has_meta(conn):
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"table:{table}", f"{crop}|{pair_hash}"),
            )
        conn.commit()
        rows = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()
    return {"table": table, "db": str(path), "rows": int(rows)}


def ensure_log_table(conn: sqlite3.Connection, table: str) -> None:
    """建表 + 建 (probe_id, id) 索引：滚动删除靠它做 index-only 扫描。"""
    conn.execute(TABLE_SQL.format(table=table))
    conn.execute(INDEX_SQL.format(table=table))


def enforce_retention(conn: sqlite3.Connection, table: str, probe_id: str, cap: Optional[int] = None) -> int:
    """滚动更新：单台探针超过 cap 条就删最旧的，删完正好 cap 条。返回删除条数。"""
    limit = int(cap if cap is not None else LOG_CAP)
    if limit <= 0:
        return 0
    cursor = conn.execute(
        ROLL_SQL.format(table=table),
        {"probe_id": str(probe_id), "offset": limit - 1},
    )
    return max(0, cursor.rowcount or 0)


def append_readings(
    table: str,
    rows: List[Dict[str, Any]],
    *,
    cap: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """成批写入读数并逐台探针做滚动更新（每台最多 cap 条）。"""
    if not rows:
        return {"ok": True, "table": table, "inserted": 0, "dropped": 0, "cap": int(cap or LOG_CAP)}

    path = Path(db_path) if db_path else _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    limit = int(cap if cap is not None else LOG_CAP)

    conn = sqlite3.connect(path, timeout=5)
    try:
        ensure_log_table(conn, table)
        conn.executemany(
            f"INSERT INTO {table} (ts, probe_id, mac, ip, seq, crop, readings, units) "
            "VALUES (:ts, :probe_id, :mac, :ip, :seq, :crop, :readings, :units)",
            [
                {
                    "ts": row.get("ts") or _now_iso(),
                    "probe_id": str(row.get("probe_id") or ""),
                    "mac": row.get("mac"),
                    "ip": row.get("ip"),
                    "seq": int(row.get("seq") or 0),
                    "crop": row.get("crop"),
                    "readings": row.get("readings"),
                    "units": row.get("units"),
                }
                for row in rows
            ],
        )
        dropped = 0
        for probe_id in {str(row.get("probe_id") or "") for row in rows}:
            dropped += enforce_retention(conn, table, probe_id, limit)
        conn.commit()
        counts = {
            probe_id: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE probe_id = ?", (probe_id,)
            ).fetchone()[0]
            for probe_id in {str(row.get("probe_id") or "") for row in rows}
        }
    finally:
        conn.close()

    return {"ok": True, "table": table, "inserted": len(rows), "dropped": dropped, "cap": limit, "rows": counts}


def record_frame(frame: Any, *, cap: Optional[int] = None) -> Dict[str, Any]:
    """把一帧 telemetry 落进该探针对应的表；没配对、非读数帧都直接跳过。"""
    if not isinstance(frame, dict) or frame.get("msg_type") != "telemetry":
        return {"ok": False, "skipped": "not_telemetry"}

    probe_id = str(frame.get("probe_id") or "")
    entry = book.by_probe(probe_id)
    if entry is None:
        return {"ok": False, "skipped": "unpaired", "probe_id": probe_id}

    identity = frame.get("identity") or {}
    row = {
        "ts": frame.get("sent_at") or _now_iso(),
        "probe_id": probe_id,
        "mac": str(identity.get("mac") or entry.get("mac") or "").upper(),
        "ip": identity.get("ip") or entry.get("ip"),
        "seq": frame.get("seq"),
        "crop": entry.get("crop"),
        "readings": json.dumps(frame.get("readings") or {}, ensure_ascii=False),
        "units": json.dumps(frame.get("units") or {}, ensure_ascii=False),
    }
    return append_readings(entry["table"], [row], cap=cap)


def _table_rows(table: str) -> int:
    path = _db_path()
    if not path.is_file():
        return 0
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _has_meta(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    return row is not None


def pair_tables(db_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(db_path) if db_path else _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}", "hint": "先跑 db_build 或 pair_scan"}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'records_%' ORDER BY name"
            )
        ]
        tables = []
        for name in names:
            by_probe = {
                str(probe_id): int(count)
                for probe_id, count in conn.execute(
                    f"SELECT probe_id, COUNT(*) FROM {name} GROUP BY probe_id ORDER BY probe_id"
                )
            }
            tables.append({"table": name, "rows": sum(by_probe.values()), "by_probe": by_probe, "cap": LOG_CAP})
    finally:
        conn.close()
    return {"ok": True, "db": str(path), "count": len(tables), "tables": tables}


# -- 握手 --------------------------------------------------------------------
def _topology() -> Dict[str, Any]:
    return json.loads(TOPOLOGY.read_text(encoding="utf-8")) if TOPOLOGY.is_file() else {}


def _probe_entry(probe_id: str) -> Optional[Dict[str, Any]]:
    for probe in _topology().get("probes", []):
        if probe.get("probe_id") == probe_id:
            return probe
    return None


def _endpoint(probe: Dict[str, Any]) -> Tuple[str, int]:
    text = str(probe.get("responder") or "")
    if not text and probe.get("sim_port"):
        text = f"127.0.0.1:{probe['sim_port']}"
    if not text:
        text = str(os.environ.get("AGENT_PAIR_ENDPOINT", DEFAULT_ENDPOINT))
    host, _, port = text.rpartition(":")
    return (host or "127.0.0.1", int(port or 9201))


def handshake(probe: Dict[str, Any], *, timeout: float = TIMEOUT, attempts: int = ATTEMPTS) -> Optional[Dict[str, Any]]:
    """问一次配对凭证：发 probe_inquiry，等 challenge 对上的 probe_pair。"""
    endpoint = _endpoint(probe)
    challenge = f"c-{secrets.token_hex(4)}"

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(timeout)
    reply_port = sock.getsockname()[1]
    frame = {
        "schema": SCHEMA,
        "msg_type": INQUIRY,
        "probe_id": probe.get("probe_id"),
        "challenge": challenge,
        "reply_port": reply_port,
        "expect": ["crop", "hash"],
        "sent_at": _now_iso(),
    }

    for _ in range(max(1, attempts)):
        try:
            sock.sendto(json.dumps(frame, ensure_ascii=False).encode("utf-8"), endpoint)
        except OSError:
            continue
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                break
            try:
                reply = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if reply.get("msg_type") == PAIR_REPLY and reply.get("challenge") == challenge:
                # 留着这个 socket 发 probe_bind，由调用方在 _finish 里关掉
                reply["_endpoint"] = f"{endpoint[0]}:{endpoint[1]}"
                reply["_reply_port"] = reply_port
                reply["_sock"] = sock
                return reply

    sock.close()
    return None


def _send_bind(probe: Dict[str, Any], reply: Dict[str, Any], crop: str, pair_hash: str, table: str) -> bool:
    sock = reply.get("_sock")
    if sock is None:
        return False
    frame = {
        "schema": SCHEMA,
        "msg_type": BIND,
        "probe_id": probe.get("probe_id"),
        "crop": crop,
        "hash": pair_hash,
        "table": table,
        "reply_port": reply.get("_reply_port"),
        "sent_at": _now_iso(),
    }
    try:
        host, _, port = str(reply.get("_endpoint", "")).rpartition(":")
        sock.sendto(json.dumps(frame, ensure_ascii=False).encode("utf-8"), (host or "127.0.0.1", int(port or 9201)))
        return True
    except OSError:
        return False


# -- 配对判定 ----------------------------------------------------------------
def pair_probe(probe_id: str, pair_hash: str = "", timeout: float = TIMEOUT) -> Dict[str, Any]:
    probe = _probe_entry(probe_id)
    if probe is None:
        return {"ok": False, "status": "unknown_probe", "error": f"组网里没有 {probe_id!r}"}
    if probe.get("type") == "weather" or not str(probe.get("crop") or "").strip():
        return {
            "ok": True,
            "status": "skipped",
            "probe_id": probe_id,
            "reason": "该探针不绑定作物（气象/环境类），不需要配对",
        }

    reply = handshake(probe, timeout=timeout)
    if reply is None:
        return {
            "ok": False,
            "status": "no_reply",
            "probe_id": probe_id,
            "endpoint": probe.get("responder"),
            "error": "探针没有应答（先跑 tools/probe_sim.py serve）",
        }

    reported_crop = (reply.get("crop") or "").strip()
    reported_hash = str(reply.get("hash") or "").strip()
    crop = reported_crop or str(probe.get("crop") or "").strip()
    requested = str(pair_hash or "").strip().upper()

    if reported_hash:
        known = book.by_hash(reported_hash)
        if (
            known
            and str(known.get("crop")) == crop
            and str(known.get("probe_id") or probe_id) == probe_id
            and not requested
        ):
            return _finish(
                probe, reply, crop=crop, pair_hash=known["hash"], table=known["table"],
                status="paired_ok", reason="已有凭证与中心一致",
                opened={"db": str(_db_path()), "rows": _table_rows(known["table"])},
            )

    if requested:
        pair_hash = requested
        status = "paired_ok" if reported_hash.upper() == requested else "conflict"
        reason = "按调用方指定的 Hash 绑定" if status == "paired_ok" else "探针报的 Hash 与指定值不一致"
    elif not reported_hash:
        pair_hash = issue_hash(crop, probe_id)
        status, reason = "paired_new", "探针没有配对凭证（null），中心发放新 Hash"
    else:
        known = book.by_hash(reported_hash)
        pair_hash = issue_hash(crop, probe_id)
        if known and str(known.get("crop")) == crop:
            status, reason = "conflict", f"Hash 已登记在 {known.get('probe_id')} 上（疑似克隆），中心发放新 Hash"
        else:
            status, reason = "conflict", "Hash 不在中心登记里或作物对不上，中心发放新 Hash"

    opened = open_table(crop, pair_hash)
    return _finish(
        probe, reply, crop=crop, pair_hash=pair_hash, table=opened["table"],
        status=status, reason=reason, opened=opened,
    )


def _finish(
    probe: Dict[str, Any],
    reply: Dict[str, Any],
    *,
    crop: str,
    pair_hash: str,
    table: str,
    status: str,
    reason: str,
    opened: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    identity = reply.get("identity") or {}
    entry = {
        "hash": pair_hash,
        "crop": crop,
        "table": table,
        "probe_id": probe.get("probe_id"),
        "mac": str(identity.get("mac") or probe.get("mac") or "").upper(),
        "ip": identity.get("ip") or probe.get("ip"),
        "endpoint": probe.get("responder"),
        "status": status,
        "reason": reason,
        "reported_hash": reply.get("hash"),
        "last_pair_at": _now_iso(),
    }
    book.upsert(entry)
    book.save()

    bound = _send_bind(probe, reply, crop, pair_hash, table)
    sock = reply.get("_sock")
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass

    return {
        "ok": status in {"paired_ok", "paired_new", "conflict"},
        "status": status,
        "reason": reason,
        "probe_id": probe.get("probe_id"),
        "crop": crop,
        "hash": pair_hash,
        "reported_hash": reply.get("hash"),
        "table": table,
        "db": (opened or {}).get("db", str(_db_path())),
        "table_rows": (opened or {}).get("rows", 0),
        "new_table": status != "paired_ok",
        "bind_sent": bound,
        "endpoint": probe.get("responder"),
    }


# -- 自动配对（新探针上线时由感知插件触发）------------------------------------
_auto_lock = threading.Lock()
_auto_last: Dict[str, float] = {}


def auto_pair(probe_id: str, *, cooldown: float = 60.0, background: bool = True) -> Dict[str, Any]:
    """上线即问：已配过、冷却期内的直接跳过，避免每帧都发询问包。"""
    pid = str(probe_id or "").strip()
    if not pid:
        return {"ok": False, "skipped": "empty_probe"}
    if book.by_probe(pid):
        return {"ok": False, "skipped": "already_paired", "probe_id": pid}

    now = time.time()
    with _auto_lock:
        if now - _auto_last.get(pid, 0.0) < cooldown:
            return {"ok": False, "skipped": "cooldown", "probe_id": pid}
        _auto_last[pid] = now

    if not background:
        return pair_probe(pid)

    threading.Thread(target=pair_probe, args=(pid,), name=f"pair-{pid}", daemon=True).start()
    return {"ok": True, "status": "started", "probe_id": pid}


# -- 工具 --------------------------------------------------------------------
def _live_probes() -> Dict[str, Dict[str, Any]]:
    """能拿到上线感知的状态就用它（只配对在线/超时的探针），否则退回组网配置。"""
    module = sys.modules.get("agent_plugin_p5_probe_ui")
    if module is None:
        return {}
    try:
        module.ensure_listener()  # 没人打开过页面时，配一次也会把监听带起来
        rows = module.book.snapshot()["probes"]
    except Exception:  # 感知插件状态异常不能拖死配对
        return {}
    return {row["probe_id"]: row for row in rows if row.get("status") in {"online", "stale"}}


@tool("pair_probe")
def pair_probe_tool(probe_id: str, hash: str = "") -> Dict[str, Any]:
    """对一台探针发起配对询问：返回 paired_ok（沿用原表）/ paired_new（null，开新表）/ conflict（对不上，开新表）/ no_reply。hash 留空则由中心发放。"""
    return pair_probe(probe_id, hash)


@tool("pair_scan")
def pair_scan(pair_hash: str = "") -> Dict[str, Any]:
    """扫描所有在线探针并逐个配对；新探针会是 paired_new，配对失败会开新表。"""
    live = _live_probes()
    topology = _topology()
    targets = list(live) if live else [p.get("probe_id") for p in topology.get("probes", [])]

    results = [pair_probe(str(probe_id), pair_hash) for probe_id in targets if probe_id]
    summary = {"paired_ok": 0, "paired_new": 0, "conflict": 0, "no_reply": 0, "unknown_probe": 0, "skipped": 0}
    for item in results:
        summary[item.get("status", "unknown_probe")] = summary.get(item.get("status", "unknown_probe"), 0) + 1

    return {"ok": True, "scanned": len(results), "summary": summary, "results": results}


@tool("pair_list")
def pair_list() -> Dict[str, Any]:
    """列出中心登记表：每个 Hash 绑定的作物、表、探针与 MAC/IP。"""
    entries = book.load()
    return {
        "ok": True,
        "count": len(entries),
        "state_file": str(book.path),
        "pairings": [
            {k: e.get(k) for k in ("hash", "crop", "table", "probe_id", "mac", "ip", "status", "last_pair_at")}
            for e in entries
        ],
    }


@tool("probe_logs")
def probe_logs(probe_id: str = "") -> Dict[str, Any]:
    """看探针日志表的用量：每台已有的条数、上限（默认 65535）、最旧/最新时间。传 probe_id 只看一台。"""
    path = _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}", "hint": "先配对或跑 db_build"}

    wanted = str(probe_id).strip()
    registered = {
        (str(e.get("table")), str(e.get("probe_id"))): e for e in book.entries
    }

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'records_%' ORDER BY name"
            )
        ]
        rows: List[Dict[str, Any]] = []
        for table in tables:
            for pid, count, oldest, newest in conn.execute(
                f"SELECT probe_id, COUNT(*), MIN(ts), MAX(ts) FROM {table} GROUP BY probe_id ORDER BY probe_id"
            ):
                entry = registered.get((table, str(pid))) or {}
                if wanted and wanted not in {str(pid), str(entry.get("hash") or "")}:
                    continue
                rows.append({
                    "probe_id": pid,
                    "crop": entry.get("crop"),
                    "hash": entry.get("hash"),
                    "table": table,
                    "rows": int(count or 0),
                    "cap": LOG_CAP,
                    "free": max(0, LOG_CAP - int(count or 0)),
                    "oldest": oldest,
                    "newest": newest,
                })
    finally:
        conn.close()

    return {"ok": True, "count": len(rows), "cap": LOG_CAP, "logs": rows}


def _locate_probe_table(probe_id: str) -> Optional[Dict[str, Any]]:
    """登记表里没有时，按数据本身找：哪张表里有这台探针的行。"""
    path = _db_path()
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'records_%' ORDER BY name"
            )
        ]
        for table in tables:
            if conn.execute(f"SELECT 1 FROM {table} WHERE probe_id = ? LIMIT 1", (str(probe_id),)).fetchone():
                return {"probe_id": str(probe_id), "table": table}
    finally:
        conn.close()
    return None


@tool("probe_log_tail")
def probe_log_tail(probe_id: str, limit: int = 20) -> Dict[str, Any]:
    """读某台探针最近的 N 条读数（滚动窗口内最新的一批），用于回答「最近怎么样」。"""
    entry = book.by_probe(str(probe_id).strip()) or book.by_hash(str(probe_id).strip())
    if entry is None:
        entry = _locate_probe_table(str(probe_id).strip())
    if entry is None:
        return {"ok": False, "error": f"没有 {probe_id!r} 的配对记录或数据", "hint": "先 pair_probe / pair_scan"}

    path = _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}"}
    try:
        size = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        size = 20

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cursor = conn.execute(
            f"SELECT ts, seq, readings, units FROM {entry['table']} "
            "WHERE probe_id = ? ORDER BY id DESC LIMIT ?",
            (entry.get("probe_id"), size),
        )
        rows = [
            {"ts": ts, "seq": seq, "readings": json.loads(readings or "{}"), "units": json.loads(units or "{}")}
            for ts, seq, readings, units in cursor
        ]
        total = conn.execute(
            f"SELECT COUNT(*) FROM {entry['table']} WHERE probe_id = ?", (entry.get("probe_id"),)
        ).fetchone()[0]
    finally:
        conn.close()

    return {"ok": True, "probe_id": entry.get("probe_id"), "table": entry["table"],
            "cap": LOG_CAP, "total": int(total), "count": len(rows), "rows": rows}


@tool("probe_window")
def probe_window(probe_id: str, hours: float = 24.0, metrics: str = "") -> Dict[str, Any]:
    """按时间窗口统计某台探针的读数：每个指标给出样本数、均值、最小、最大与最新值，用于回答「最近趋势」。hours 默认 24，metrics 逗号分隔可只算指定指标。"""
    entry = book.by_probe(str(probe_id).strip()) or _locate_probe_table(str(probe_id).strip())
    if entry is None:
        return {"ok": False, "error": f"没有 {probe_id!r} 的配对记录或数据"}

    path = _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}"}

    try:
        span = max(0.1, float(hours))
    except (TypeError, ValueError):
        span = 24.0
    since = (datetime.now().astimezone() - timedelta(hours=span)).isoformat(timespec="seconds")
    aliases = _metric_aliases()
    wanted = {
        aliases.get(m.strip(), m.strip())
        for m in str(metrics or "").replace("，", ",").split(",")
        if m.strip()
    }

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            f"SELECT ts, readings FROM {entry['table']} WHERE probe_id = ? AND ts >= ? ORDER BY ts",
            (str(entry.get("probe_id")), since),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM {entry['table']} WHERE probe_id = ?", (str(entry.get("probe_id")),)
        ).fetchone()[0]
    finally:
        conn.close()

    samples: Dict[str, List[float]] = {}
    latest: Dict[str, Any] = {}
    last_ts = None
    for ts, payload in rows:
        try:
            readings = json.loads(payload or "{}")
        except json.JSONDecodeError:
            continue
        last_ts = ts
        for key, value in readings.items():
            if wanted and key not in wanted:
                continue
            if isinstance(value, (int, float)):
                samples.setdefault(key, []).append(float(value))
            latest[key] = value

    stats = {}
    for key, values in samples.items():
        stats[key] = {
            "n": len(values),
            "mean": round(sum(values) / len(values), 3),
            "min": round(min(values), 3),
            "max": round(max(values), 3),
            "latest": latest.get(key),
        }

    return {
        "ok": True,
        "probe_id": entry.get("probe_id"),
        "table": entry["table"],
        "cap": LOG_CAP,
        "window": {"since": since, "until": datetime.now().astimezone().isoformat(timespec="seconds"), "hours": span},
        "samples": len(rows),
        "rows_in_table": int(total),
        "last_reading_at": last_ts,
        "metrics": stats,
    }


def probe_trend(probe_id: str, hours: float = 24.0, limit: int = 120) -> Dict[str, Any]:
    """取某台探针在窗口内的读数序列（给图表用）：每个指标的点列 + 统计量。"""
    entry = book.by_probe(str(probe_id).strip()) or _locate_probe_table(str(probe_id).strip())
    if entry is None:
        return {"ok": False, "error": f"没有 {probe_id!r} 的配对记录或数据"}

    path = _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}"}

    try:
        span = max(0.1, float(hours))
    except (TypeError, ValueError):
        span = 24.0
    try:
        points_limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        points_limit = 120

    since = (datetime.now().astimezone() - timedelta(hours=span)).isoformat(timespec="seconds")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            f"SELECT ts, readings FROM {entry['table']} WHERE probe_id = ? AND ts >= ? ORDER BY id DESC LIMIT 5000",
            (str(entry.get("probe_id")), since),
        ).fetchall()
    finally:
        conn.close()

    rows.reverse()
    series: Dict[str, List[List[Any]]] = {}
    values: Dict[str, List[float]] = {}
    latest: Dict[str, Any] = {}
    last_ts = None
    for ts, payload in rows:
        try:
            readings = json.loads(payload or "{}")
        except json.JSONDecodeError:
            continue
        last_ts = ts
        for key, value in readings.items():
            if isinstance(value, (int, float)):
                values.setdefault(key, []).append(float(value))
                series.setdefault(key, []).append([ts, value])
            latest[key] = value

    stats = {}
    for key, items in values.items():
        stats[key] = {
            "n": len(items),
            "mean": round(sum(items) / len(items), 3),
            "min": round(min(items), 3),
            "max": round(max(items), 3),
            "latest": latest.get(key),
        }

    # 点列太长时按等间隔抽稀，图表只画 limit 个点
    trimmed = {}
    for key, points in series.items():
        if len(points) <= points_limit:
            trimmed[key] = points
        else:
            step = len(points) / points_limit
            trimmed[key] = [points[min(len(points) - 1, int(i * step))] for i in range(points_limit)]

    return {
        "ok": True,
        "probe_id": entry.get("probe_id"),
        "table": entry["table"],
        "window": {"since": since, "hours": span},
        "samples": len(rows),
        "sampled": len(rows) >= 5000,
        "last_reading_at": last_ts,
        "metrics": stats,
        "series": trimmed,
    }


@tool("probe_maintenance")
def probe_maintenance(keep_days: float = 90.0) -> Dict[str, Any]:
    """日志表维护：把超过 keep_days 的行挪进 archive_<表> 归档，再对每台探针做一次 65535 条滚动裁剪。"""
    path = _db_path()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}"}

    try:
        days = max(1.0, float(keep_days))
    except (TypeError, ValueError):
        days = 90.0
    cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
    stamp = _now_iso()

    conn = sqlite3.connect(path, timeout=10)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'records_%' ORDER BY name"
            )
        ]
        report = []
        for table in tables:
            archive = f"archive_{table}"[:64]
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {archive} ("
                "id INTEGER, ts TEXT, probe_id TEXT, mac TEXT, ip TEXT, seq INTEGER, "
                "crop TEXT, readings TEXT, units TEXT, archived_at TEXT)"
            )
            moved = conn.execute(
                f"INSERT INTO {archive} (id, ts, probe_id, mac, ip, seq, crop, readings, units, archived_at) "
                f"SELECT id, ts, probe_id, mac, ip, seq, crop, readings, units, ? FROM {table} WHERE ts < ?",
                (stamp, cutoff),
            ).rowcount
            conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))

            trimmed = 0
            probes = [row[0] for row in conn.execute(f"SELECT DISTINCT probe_id FROM {table}")]
            for probe_id in probes:
                trimmed += enforce_retention(conn, table, probe_id)
            conn.commit()

            remaining = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            report.append({"table": table, "archived": max(0, moved), "trimmed": trimmed, "rows": int(remaining)})
    finally:
        conn.close()

    return {"ok": True, "keep_days": days, "cutoff": cutoff, "tables": report}


@tool("pair_tables")
def pair_tables_tool() -> Dict[str, Any]:
    """列出配对开出来的读数表（records_*）与行数。"""
    return pair_tables()


# -- 接口 --------------------------------------------------------------------
def _json_bytes(payload: Any, status: int = 200) -> Tuple[str, bytes]:
    return "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")


@page("/api/pairing", description="配对接口（GET 登记表 / POST 扫描或单台配对）", methods=("GET", "POST"))
def _pairing_api(request) -> Tuple[str, bytes]:
    """GET 返回登记表与表清单；POST 支持 scan / pair。"""
    if request.method == "GET":
        return _json_bytes({"ok": True, "pairings": pair_list()["pairings"], "tables": pair_tables().get("tables", [])})

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_bytes({"ok": False, "error": "body 不是合法 JSON"}, 400)

    action = str(payload.get("action") or "scan")
    if action == "scan":
        return _json_bytes(pair_scan(str(payload.get("hash") or "")))
    if action == "pair":
        return _json_bytes(pair_probe(str(payload.get("probe_id") or ""), str(payload.get("hash") or "")))
    return _json_bytes({"ok": False, "error": f"未知 action {action!r}"}, 400)
