# -*- coding: utf-8 -*-
"""插件4：标准作物选择与数据库搭建。

两件事：
    选作物   crop_catalog / crop_profile —— 从 `data/crops/crop_catalog.json` 里挑标准作物
    建数据库 db_build / db_query        —— 把作物阈值与样本落成 SQLite，供后续检索与训练用

数据分两级：rice 是核对过的基线（全国第二次土壤普查六级制 + Yoshida 1976），
其余作物是 reference 区间，只用于「选作物」与展示，`level` 字段写明来源强度。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent import tool

__all__ = ["crop_catalog", "crop_profile", "db_build", "db_query", "CATALOG", "build_database"]

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "data" / "crops" / "crop_catalog.json"
SAMPLES = ROOT / "data" / "rice_samples.json"
GENERATED = ROOT / "data" / "generated" / "soil_cases.json"
DEFAULT_DB = "data/agent.db"

_WRITE_SQL = re.compile(r"(?is)^\s*(select|with)\b")


def _catalog() -> Dict[str, Any]:
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def _find(crop: str) -> Optional[Dict[str, Any]]:
    wanted = str(crop).strip().lower()
    for item in _catalog().get("crops", []):
        if wanted in (item.get("id", ""), item.get("name_zh", "").lower(), item.get("name_en", "").lower()):
            return item
    return None


@tool("crop_catalog")
def crop_catalog(query: str = "") -> Dict[str, Any]:
    """列出标准作物（按中文名/英文名/科属过滤），返回 id、栽培方式与 pH 适宜区间，用于挑选作物。"""
    text = str(query).strip().lower()
    crops = _catalog().get("crops", [])
    rows: List[Dict[str, Any]] = []

    for item in crops:
        haystack = f"{item.get('id')} {item.get('name_zh')} {item.get('name_en')} {item.get('family')}".lower()
        if text and text not in haystack:
            continue
        soil_ph = (item.get("soil") or {}).get("ph") or {}
        rows.append(
            {
                "id": item.get("id"),
                "name_zh": item.get("name_zh"),
                "name_en": item.get("name_en"),
                "family": item.get("family"),
                "systems": item.get("systems", []),
                "level": item.get("level", ""),
                "ph_optimal": soil_ph.get("optimal"),
                "note": item.get("note", ""),
            }
        )

    return {"ok": True, "count": len(rows), "crops": rows, "catalog": str(CATALOG.relative_to(ROOT))}


@tool("crop_profile")
def crop_profile(crop: str) -> Dict[str, Any]:
    """取一种作物的完整标准：土培各项阈值（optimal/critical_low…）与水培配方（ph/ec/元素），crop 可传 id 或中文名。"""
    item = _find(crop)
    if item is None:
        return {
            "ok": False,
            "error": f"没有作物 {crop!r}",
            "available": [c.get("id") for c in _catalog().get("crops", [])],
        }
    return {"ok": True, "crop": item}


def _case_rows() -> List[Dict[str, Any]]:
    """两份样本文件统一成 cases 表要的行。"""
    rows: List[Dict[str, Any]] = []

    if SAMPLES.is_file():
        for case in json.loads(SAMPLES.read_text(encoding="utf-8")).get("cases", []):
            expected = case.get("expected") or {}
            rows.append(
                {
                    "case_id": case.get("id", ""),
                    "system": case.get("system", "soil"),
                    "stage": case.get("stage", ""),
                    "status": expected.get("status", ""),
                    "readings": json.dumps(case.get("readings") or {}, ensure_ascii=False),
                    "issues": json.dumps(expected.get("issues") or [], ensure_ascii=False),
                    "source_file": "data/rice_samples.json",
                }
            )

    if GENERATED.is_file():
        for record in json.loads(GENERATED.read_text(encoding="utf-8")).get("records", []):
            data = record.get("input") or {}
            label = record.get("label") or {}
            rows.append(
                {
                    "case_id": record.get("id", ""),
                    "system": data.get("system", "soil"),
                    "stage": data.get("stage", ""),
                    "status": label.get("status", ""),
                    "readings": json.dumps(data.get("readings") or {}, ensure_ascii=False),
                    "issues": json.dumps(label.get("issues") or [], ensure_ascii=False),
                    "source_file": "data/generated/soil_cases.json",
                }
            )

    return rows


def build_database(db_path: Path) -> Dict[str, int]:
    """按作物清单与样本重建 SQLite，返回每张表的行数。"""
    catalog = _catalog()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)

    try:
        conn.executescript(
            """
            DROP TABLE IF EXISTS crops;
            DROP TABLE IF EXISTS soil_params;
            DROP TABLE IF EXISTS hydro_elements;
            DROP TABLE IF EXISTS cases;
            DROP TABLE IF EXISTS meta;

            CREATE TABLE crops (
                id TEXT PRIMARY KEY, name_zh TEXT, name_en TEXT, family TEXT,
                systems TEXT, level TEXT, source TEXT, note TEXT
            );
            CREATE TABLE soil_params (
                crop_id TEXT, parameter TEXT, unit TEXT,
                optimal_lo REAL, optimal_hi REAL,
                critical_low REAL, critical_high REAL, warning REAL, critical REAL,
                PRIMARY KEY (crop_id, parameter)
            );
            CREATE TABLE hydro_elements (
                crop_id TEXT, element TEXT, optimal_lo REAL, optimal_hi REAL,
                PRIMARY KEY (crop_id, element)
            );
            CREATE TABLE cases (
                case_id TEXT PRIMARY KEY, system TEXT, stage TEXT, status TEXT,
                readings TEXT, issues TEXT, source_file TEXT
            );
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            """
        )

        units = (json.loads((ROOT / "data" / "rice_baseline.json").read_text(encoding="utf-8"))
                 .get("soil", {}).get("units", {}))

        for item in catalog.get("crops", []):
            crop_id = item.get("id", "")
            conn.execute(
                "INSERT INTO crops VALUES (?,?,?,?,?,?,?,?)",
                (
                    crop_id, item.get("name_zh"), item.get("name_en"), item.get("family"),
                    ",".join(item.get("systems", [])), item.get("level", ""),
                    item.get("source", ""), item.get("note", ""),
                ),
            )
            for name, spec in (item.get("soil") or {}).items():
                optimal = spec.get("optimal") or [None, None]
                conn.execute(
                    "INSERT INTO soil_params VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        crop_id, name, units.get(name, ""),
                        optimal[0] if len(optimal) == 2 else None,
                        optimal[1] if len(optimal) == 2 else None,
                        spec.get("critical_low"), spec.get("critical_high"),
                        spec.get("warning"), spec.get("critical"),
                    ),
                )
            for element, band in ((item.get("hydroponic") or {}).get("element_mg_per_L") or {}).items():
                conn.execute(
                    "INSERT INTO hydro_elements VALUES (?,?,?,?)",
                    (crop_id, element, band[0], band[1]),
                )

        cases = _case_rows()
        conn.executemany(
            "INSERT OR REPLACE INTO cases VALUES (?,?,?,?,?,?,?)",
            [(c["case_id"], c["system"], c["stage"], c["status"], c["readings"], c["issues"], c["source_file"])
             for c in cases],
        )
        conn.execute("INSERT INTO meta VALUES ('catalog_updated', ?)",
                     (str(catalog.get("meta", {}).get("updated", "")),))
        conn.execute("INSERT INTO meta VALUES ('level_note', ?)",
                     (str(catalog.get("meta", {}).get("level", "")),))
        conn.commit()

        counts: Dict[str, int] = {}
        for table in ("crops", "soil_params", "hydro_elements", "cases", "meta"):
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()

    return counts


@tool("db_build")
def db_build(db_path: str = DEFAULT_DB) -> Dict[str, Any]:
    """用作物清单与全部样本重建 SQLite 数据库（表：crops/soil_params/hydro_elements/cases/meta），可反复执行。"""
    path = Path(str(db_path or DEFAULT_DB))
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    try:
        counts = build_database(path)
    except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {"ok": True, "db": str(path), "tables": counts, "hint": "用 db_query 只读查询"}


@tool("db_query")
def db_query(sql: str, limit: int = 50, db_path: str = DEFAULT_DB) -> Dict[str, Any]:
    """在作物数据库上执行只读查询（仅 SELECT / WITH），例如 select id,name_zh,level from crops；db_path 要与 db_build 建的那个一致。"""
    statement = str(sql or "").strip().rstrip(";").strip()
    if not statement:
        return {"ok": False, "error": "sql 不能为空"}
    if not _WRITE_SQL.match(statement):
        return {"ok": False, "error": "只允许 SELECT / WITH 查询"}
    if ";" in statement:
        return {"ok": False, "error": "一次只执行一条语句"}

    path = Path(str(db_path or DEFAULT_DB))
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        return {"ok": False, "error": f"数据库不存在：{path}，先运行 db_build"}

    try:
        size = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        size = 50

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cursor = conn.execute(statement)
        columns = [col[0] for col in cursor.description or []]
        rows = [list(row) for row in cursor.fetchmany(size)]
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        conn.close()

    return {"ok": True, "db": str(path), "columns": columns, "count": len(rows), "rows": rows}
