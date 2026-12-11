# -*- coding: utf-8 -*-
"""插件3：土培 / 水培元素可视化。

一条数据、两个出口：

    工具 nutrient_series   给模型读的 JSON（每项含实测值、适宜区间、判定）
    页面 /nutrients        给人看的条形图（同一份 JSON，前端只负责画）
    页面 /api/nutrients    上面两个共用的数据接口

判据全部来自 `data/rice_baseline.json`，样本来自 `data/rice_samples.json` 与
`data/generated/soil_cases.json`，插件不自己写死阈值。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from agent import page, tool

__all__ = ["nutrient_series", "build_series", "list_cases", "NUTRIENT_PAGE"]

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "data" / "rice_baseline.json"
SAMPLES = ROOT / "data" / "rice_samples.json"
GENERATED = ROOT / "data" / "generated" / "soil_cases.json"

SOIL_ORDER = [
    "ph",
    "ec",
    "organic_matter",
    "total_n",
    "available_p",
    "available_k",
    "cec",
    "dtpa_fe",
    "dtpa_mn",
    "dtpa_zn",
    "dtpa_cu",
    "hotwater_b",
]
HYDRO_ORDER = ["N", "P", "K", "Ca", "Mg", "S", "Fe", "Mn", "B", "Zn", "Cu", "Mo"]


def _read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _cases() -> List[Dict[str, Any]]:
    """把两份数据源统一成 {id, system, stage, readings, status, source}。"""
    cases: List[Dict[str, Any]] = []

    if SAMPLES.is_file():
        for case in _read_json(SAMPLES).get("cases", []):
            expected = case.get("expected") or {}
            cases.append(
                {
                    "id": case.get("id", ""),
                    "system": case.get("system", "soil"),
                    "stage": case.get("stage", ""),
                    "readings": case.get("readings") or {},
                    "status": expected.get("status", ""),
                    "source": "data/rice_samples.json",
                }
            )

    if GENERATED.is_file():
        for record in _read_json(GENERATED).get("records", []):
            data = record.get("input") or {}
            label = record.get("label") or {}
            cases.append(
                {
                    "id": record.get("id", ""),
                    "system": data.get("system", "soil"),
                    "stage": data.get("stage", ""),
                    "readings": data.get("readings") or {},
                    "status": label.get("status", ""),
                    "source": "data/generated/soil_cases.json",
                }
            )

    return cases


def _level(
    value: float,
    optimal: Optional[list],
    crit_low: Optional[float],
    crit_high: Optional[float],
    acceptable: Optional[list] = None,
) -> str:
    """判定顺序：临界值先判死活，再用「可接受区间（无则最优区间）」判偏高偏低。"""
    if not optimal or len(optimal) != 2:
        return "unknown"
    if crit_low is not None and value < float(crit_low):
        return "deficient"
    if crit_high is not None and value > float(crit_high):
        return "excess"

    soft = acceptable if acceptable and len(acceptable) == 2 else optimal
    if value < float(soft[0]):
        return "low"
    if value > float(soft[1]):
        return "high"
    return "ok"


def _short_unit(unit: str) -> str:
    """去掉中文括注（mg/kg（Olsen-P…）→ mg/kg），但保留 cmol(+)/kg 这种单位自身的括号。"""
    text = str(unit or "").strip()
    for separator in ("（", "("):
        head, _, tail = text.partition(separator)
        if tail and re.search(r"[\u4e00-\u9fa5]", tail):
            return head.strip()
    return text


def _item(key: str, label: str, unit: str, value: Any, optimal: Optional[list],
          crit_low: Optional[float] = None, crit_high: Optional[float] = None,
          acceptable: Optional[list] = None) -> Dict[str, Any]:
    unit = _short_unit(unit)
    if value is None:
        return {"key": key, "label": label, "unit": unit, "value": None, "level": "missing",
                "optimal": optimal, "ratio": 0.0, "band": [0.0, 0.0]}

    number = float(value)
    unit = _short_unit(unit)
    level = _level(number, optimal, crit_low, crit_high, acceptable)
    high = float(optimal[1]) if optimal else 0.0
    low = float(optimal[0]) if optimal else 0.0
    ratio = round(min(number / high, 1.6), 3) if high > 0 else 0.0
    band = [round(low / high, 3), 1.0] if high > 0 else [0.0, 0.0]
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "value": number,
        "level": level,
        "optimal": optimal,
        "critical_low": crit_low,
        "critical_high": crit_high,
        "ratio": ratio,
        "band": band,
    }


def build_series(case: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
    """把一条样本与基线拼成「每项一根柱子」的数组。"""
    readings = case.get("readings") or {}
    system = case.get("system", "soil")
    series: List[Dict[str, Any]] = []

    if system == "hydroponic":
        hydro = baseline.get("hydroponic", {})
        elements = hydro.get("element_mg_per_L", {})
        for key in HYDRO_ORDER:
            if key not in elements:
                continue
            optimal = list(elements[key])
            series.append(
                _item(key, key, "mg/L", readings.get(key), optimal,
                      crit_low=optimal[0] * 0.5, crit_high=optimal[1] * 2.0)
            )
        solution = {
            "ph": _item("ph", "pH", "", readings.get("ph"), hydro.get("ph", {}).get("optimal"),
                        crit_low=hydro.get("ph", {}).get("acceptable", [4.5])[0]),
            "ec": _item("ec", "EC", "dS/m", readings.get("ec"), hydro.get("ec", {}).get("optimal"),
                        crit_high=hydro.get("ec", {}).get("warning")),
        }
        recipe = hydro.get("recipe", "")
    else:
        soil = baseline.get("soil", {})
        params = soil.get("parameters", {})
        units = soil.get("units", {})
        for key in SOIL_ORDER:
            spec = params.get(key)
            if not spec:
                continue
            series.append(
                _item(
                    key,
                    spec.get("label_zh", key),
                    units.get(key, ""),
                    readings.get(key),
                    spec.get("optimal"),
                    crit_low=spec.get("critical_low"),
                    crit_high=spec.get("critical_high"),
                    acceptable=spec.get("acceptable"),
                )
            )
        solution = {
            "ph": next((s for s in series if s["key"] == "ph"), None),
            "ec": next((s for s in series if s["key"] == "ec"), None),
        }
        recipe = ""

    counts: Dict[str, int] = {}
    for item in series:
        counts[item["level"]] = counts.get(item["level"], 0) + 1

    return {
        "case_id": case.get("id", ""),
        "system": system,
        "stage": case.get("stage", ""),
        "label_status": case.get("status", ""),
        "source": case.get("source", ""),
        "recipe": recipe,
        "series": series,
        "solution": solution,
        "counts": counts,
    }


def list_cases(system: str = "") -> List[Dict[str, Any]]:
    wanted = str(system).strip()
    return [
        {"id": c["id"], "system": c["system"], "stage": c["stage"], "status": c["status"], "source": c["source"]}
        for c in _cases()
        if not wanted or c["system"] == wanted
    ]


@tool("nutrient_series")
def nutrient_series(case_id: str = "", system: str = "soil") -> Dict[str, Any]:
    """读取一条土培/水培样本，返回每个元素的实测值、适宜区间与判定（low/high/deficient/excess/ok），可直接用于解释或作图。"""
    cases = _cases()
    if not cases:
        return {"ok": False, "error": "没有找到样本数据（data/rice_samples.json 或 data/generated/soil_cases.json）"}

    wanted = str(case_id).strip()
    wanted_system = str(system).strip() or "soil"
    chosen: Optional[Dict[str, Any]] = None

    if wanted:
        chosen = next((c for c in cases if c["id"] == wanted), None)
        if chosen is None:
            return {"ok": False, "error": f"没有 id={wanted!r} 的样本", "available": [c["id"] for c in cases[:20]]}
    else:
        chosen = next((c for c in cases if c["system"] == wanted_system), None)
        if chosen is None:
            return {"ok": False, "error": f"没有 system={wanted_system!r} 的样本", "systems": sorted({c["system"] for c in cases})}

    payload = build_series(chosen, _read_json(BASELINE))
    return {"ok": True, **payload, "baseline": "data/rice_baseline.json"}


# -- 页面 -------------------------------------------------------------------
def _json_bytes(payload: Any) -> Tuple[str, bytes]:
    return "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _api(query: str) -> Tuple[str, bytes]:
    """养分数据接口：mode=list 列样本，否则返回一条样本的序列。"""
    params = parse_qs(query or "")
    mode = (params.get("mode") or ["series"])[0]
    system = (params.get("system") or ["soil"])[0]
    case_id = (params.get("case_id") or [""])[0]

    if mode == "list":
        try:
            limit = max(1, min(int((params.get("limit") or ["40"])[0]), 300))
        except (TypeError, ValueError):
            limit = 40
        rows = list_cases(system)
        return _json_bytes({"ok": True, "total": len(rows), "cases": rows[:limit]})
    return _json_bytes(nutrient_series(case_id, system))


@page("/api/nutrients", description="养分序列 JSON 接口")
def _nutrients_api(request) -> Tuple[str, bytes]:
    """养分数据接口（mode=list 返回样本清单）。"""
    return _api(request.query)


@page("/nutrients", description="土培/水培元素可视化")
def _nutrients_page(request) -> Tuple[str, bytes]:
    """养分可视化页面。"""
    return "text/html; charset=utf-8", NUTRIENT_PAGE.encode("utf-8")


NUTRIENT_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SOIL // 养分视图</title>
<style>
  :root { color-scheme: dark; --bg:#0b0f0d; --fg:#d6e2d9; --dim:#6f7f75; --ok:#4ec9b0;
          --low:#d7ba7d; --bad:#e06c75; --line:#1e2a24; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--fg);
         font:13px/1.6 "JetBrains Mono","Cascadia Code",Consolas,"Noto Sans Mono CJK SC",monospace; }
  header { display:flex; flex-wrap:wrap; gap:12px; align-items:center;
           padding:14px 20px; border-bottom:1px solid var(--line); }
  h1 { font-size:14px; letter-spacing:.16em; margin:0; color:var(--ok); font-weight:600; }
  select, button { background:#111815; color:var(--fg); border:1px solid var(--line);
                   border-radius:4px; padding:4px 8px; font:inherit; }
  button.on { border-color:var(--ok); color:var(--ok); }
  main { padding:18px 20px 40px; max-width: 940px; }
  .meta { color:var(--dim); margin-bottom:14px; }
  .row { display:grid; grid-template-columns: 132px 1fr 96px 64px; gap:10px;
         align-items:center; padding:6px 0; border-bottom:1px dashed var(--line); }
  .label { color:var(--dim); }
  .track { position:relative; height:12px; background:#111815; border-radius:6px; overflow:hidden; }
  .band { position:absolute; top:0; bottom:0; background:rgba(78,201,176,.18);
          border-left:1px solid rgba(78,201,176,.5); border-right:1px solid rgba(78,201,176,.5); }
  .bar { position:absolute; top:0; bottom:0; left:0; border-radius:6px; }
  .ok .bar { background:var(--ok); } .low .bar { background:var(--low); }
  .high .bar, .excess .bar { background:var(--bad); }
  .deficient .bar { background:var(--bad); opacity:.7; }
  .missing .bar { background:#333; }
  .value { text-align:right; }
  .level { text-align:center; font-size:11px; letter-spacing:.08em; }
  .level.ok { color:var(--ok); } .level.low { color:var(--low); }
  .level.high, .level.excess, .level.deficient { color:var(--bad); }
  .level.missing { color:var(--dim); }
  footer { margin-top:18px; color:var(--dim); font-size:12px; }
  a { color:var(--ok); }
</style>
</head>
<body>
<header>
  <h1>SOIL // 养分视图</h1>
  <button id="sys-soil" class="on" type="button">土培</button>
  <button id="sys-hydro" type="button">水培</button>
  <label><span class="meta">样本</span> <select id="case"></select></label>
  <span class="meta" id="readout"></span>
</header>
<main>
  <div class="meta" id="meta">加载中…</div>
  <div id="rows"></div>
  <footer>
    柱长 = 实测值 / 适宜区间上限（截断到 160%），绿色带为适宜区间；数据来自
    <code>data/rice_baseline.json</code> 与样本文件。<a href="/">← 回到终端</a>
  </footer>
</main>
<script src="/api/llm/assets.js" defer></script>
<script>
const LEVEL_ZH = { ok: "适宜", low: "偏低", high: "偏高", deficient: "缺乏",
                   excess: "过量", missing: "缺测", unknown: "—" };
const state = { system: "soil", caseId: "" };

function el(id) { return document.getElementById(id); }

async function loadList() {
  const response = await fetch(`/api/nutrients?mode=list&system=${state.system}&limit=40`);
  const data = await response.json();
  const select = el("case");
  select.innerHTML = "";
  const groups = new Map();
  for (const item of data.cases) {
    const key = item.source || "其他";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  for (const [source, items] of groups) {
    const group = document.createElement("optgroup");
    group.label = source;
    for (const item of items) {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = `${item.id} · ${item.stage || "-"} · ${item.status || "-"}`;
      group.appendChild(option);
    }
    select.appendChild(group);
  }
  state.caseId = data.cases.length ? data.cases[0].id : "";
  select.value = state.caseId;
  state.total = data.total ?? data.cases.length;
  await loadSeries();
}

async function loadSeries() {
  const query = `case_id=${encodeURIComponent(state.caseId)}&system=${state.system}`;
  const response = await fetch(`/api/nutrients?${query}`);
  const data = await response.json();
  if (!data.ok) { el("meta").textContent = data.error || "加载失败"; return; }

  el("meta").textContent =
    `样本 ${data.case_id} · 阶段 ${data.stage || "-"} · 期望判定 ${data.label_status || "-"}` +
    (data.recipe ? ` · 配方 ${data.recipe}` : "");
  el("readout").textContent = (state.total && state.total > 40 ? `样本 ${state.total} 条（下拉只列 40）　` : "") +
    Object.entries(data.counts)
    .map(([key, count]) => `${LEVEL_ZH[key] || key}×${count}`).join("  ");

  el("rows").innerHTML = data.series.map((item) => {
    const width = Math.max(1.5, Math.min(item.ratio, 1.6) * 62.5);
    const bandLeft = item.band[0] * 62.5;
    const bandWidth = Math.max(0, (item.band[1] - item.band[0]) * 62.5);
    const value = item.value === null ? "—" : `${item.value}${item.unit ? " " + item.unit : ""}`;
    return `<div class="row ${item.level}">
      <div class="label">${item.label}</div>
      <div class="track"><div class="band" style="left:${bandLeft}%;width:${bandWidth}%"></div>
        <div class="bar" style="width:${width}%"></div></div>
      <div class="value">${value}</div>
      <div class="level ${item.level}">${LEVEL_ZH[item.level] || item.level}</div>
    </div>`;
  }).join("");
}

el("sys-soil").addEventListener("click", () => {
  state.system = "soil";
  el("sys-soil").classList.add("on"); el("sys-hydro").classList.remove("on");
  loadList();
});
el("sys-hydro").addEventListener("click", () => {
  state.system = "hydroponic";
  el("sys-hydro").classList.add("on"); el("sys-soil").classList.remove("on");
  loadList();
});
el("case").addEventListener("change", (event) => {
  state.caseId = event.target.value;
  loadSeries();
});

loadList().catch((error) => { el("meta").textContent = `加载失败：${error}`; });
</script>
</body>
</html>
"""
