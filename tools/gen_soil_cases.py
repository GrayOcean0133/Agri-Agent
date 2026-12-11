#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""土壤情况生成器：产出喂给 LLM 的 JSON 报文，用于微调农业监护 Agent。

每条记录都是纯 JSON、自描述（带单位与判据基线），可以直接塞进 prompt 或作为微调样本：

    {
      "id": "gen-soil-0001",
      "input":  {report_id, crop, system, stage, units, readings, reference},
      "label":  {status, grades, issues, advice}
    }

- `input` 就是「对外报文」：模型收到它就能判读，不需要额外解释。
- `label` 是确定性规则算出来的目标答案（不是模型生成的），可直接用于 SFT。
- 缺项表示「未采集」，模型不应臆测补值。

用法：
    python tools/gen_soil_cases.py --count 200 --seed 42
    python tools/gen_soil_cases.py --count 30 --seed 1 --out /tmp/preview.json
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "data" / "rice_baseline.json"
DEFAULT_OUT = ROOT / "data" / "generated" / "soil_cases.json"

BIG_FOUR = ("organic_matter", "total_n", "available_p", "available_k")
DEFICIT_TARGET = {"n_def": "total_n", "p_def": "available_p", "k_def": "available_k"}

# 场景权重：正常样本占三分之一多，其余是各类故障与极端情况
SCENARIOS: List[Tuple[str, float]] = [
    ("normal", 0.34),
    ("n_def", 0.10),
    ("p_def", 0.08),
    ("k_def", 0.08),
    ("zn_def", 0.05),
    ("b_def", 0.04),
    ("acid", 0.07),
    ("saline", 0.06),
    ("poor", 0.09),
    ("rich", 0.05),
    ("alkaline", 0.04),
]

# 处置建议模板：只做规则映射，不引入模型生成，保证数据集可复现
ACTIONS = {
    "total_n": "追施氮肥，分蘖期少量多次",
    "available_p": "补施磷肥，酸性土配施钙镁磷肥",
    "available_k": "及时补钾，孕穗前后分次施入",
    "organic_matter": "增施有机肥或秸秆还田，提升保肥能力",
    "dtpa_zn": "叶面喷施硫酸锌",
    "hotwater_b": "基施硼砂或叶面补硼",
    "cec": "增施有机物料，提高保肥能力",
    "ph": {"acidification": "施用石灰调酸，配合有机肥缓冲", "excess": "施用石膏或生理酸性肥料调碱"},
    "ec": "灌水洗盐，控制化肥一次用量",
}

MISSING_RATE = 0.15  # 微量元素缺采概率：训练模型面对缺项时如实说"未采集"


def parse_band(band: str) -> Tuple[Optional[float], Optional[float]]:
    """把 '20-30' / '>40' / '<6' 解析成闭区间上下界。"""
    text = band.strip()
    if text.startswith(">"):
        return float(text[1:]), None
    if text.startswith("<") or text.startswith("＜"):
        return None, float(text.lstrip("<＜"))
    low, high = text.split("-")
    return float(low), float(high)


def sample_band(rng: random.Random, band: str, decimals: int = 1) -> float:
    low, high = parse_band(band)
    if low is not None and high is not None:
        value = rng.uniform(low, high)
    elif low is not None:
        value = low * rng.uniform(1.05, 1.6)
    else:
        value = high * rng.uniform(0.35, 0.95)
    return round(value, decimals)


def grade_of(value: float, grades: Dict[str, str]) -> Optional[int]:
    """按六级制定位等级；开区间（>X / <X）只在对应方向生效。"""
    for level, band in grades.items():
        low, high = parse_band(band)
        if low is not None and high is not None:
            if low <= value <= high:
                return int(level)
        elif low is not None:
            if value > low:
                return int(level)
        elif high is not None:
            if value < high:
                return int(level)
    return None


def pick_scenario(rng: random.Random) -> str:
    total = sum(weight for _, weight in SCENARIOS)
    threshold = rng.random() * total
    for name, weight in SCENARIOS:
        threshold -= weight
        if threshold <= 0:
            return name
    return SCENARIOS[-1][0]


def sample_readings(rng: random.Random, scenario: str, params: Dict[str, Any]) -> Dict[str, float]:
    readings: Dict[str, float] = {}

    for key in BIG_FOUR:
        grades = params[key]["grades"]
        if scenario == "poor":
            readings[key] = sample_band(rng, grades["5"])
        elif scenario == "rich":
            readings[key] = sample_band(rng, grades["1"])
        elif DEFICIT_TARGET.get(scenario) == key:
            readings[key] = sample_band(rng, rng.choice([grades["5"], grades["6"]]))
        else:
            readings[key] = sample_band(rng, grades["3"])

    if scenario == "acid":
        readings["ph"] = round(rng.uniform(4.2, 5.0), 1)
    elif scenario == "alkaline":
        readings["ph"] = round(rng.uniform(7.6, 8.4), 1)
    else:
        readings["ph"] = round(rng.uniform(5.6, 6.4), 1)

    readings["ec"] = round(rng.uniform(2.1, 3.8) if scenario == "saline" else rng.uniform(0.2, 1.0), 2)

    readings["cec"] = round(rng.uniform(6.0, 9.5) if scenario == "poor" else rng.uniform(11.0, 24.0), 1)

    readings["dtpa_fe"] = round(rng.uniform(12.0, 60.0), 1)
    readings["dtpa_mn"] = round(rng.uniform(6.0, 30.0), 1)
    readings["dtpa_cu"] = round(rng.uniform(0.6, 2.5), 2)

    if scenario == "zn_def":
        readings["dtpa_zn"] = round(rng.uniform(0.12, 0.48), 2)
    else:
        readings["dtpa_zn"] = round(rng.uniform(1.2, 4.0), 2)

    if scenario == "b_def":
        readings["hotwater_b"] = round(rng.uniform(0.15, 0.48), 2)
    else:
        readings["hotwater_b"] = round(rng.uniform(0.6, 1.8), 2)

    # 氮素极低的样本同步压低有机质，避免出现 C/N 上百的不真实组合
    if readings["total_n"] < 0.5 and readings["organic_matter"] > 20:
        readings["organic_matter"] = round(rng.uniform(10.5, 19.5), 1)
    elif readings["total_n"] < 0.75 and readings["organic_matter"] > 30:
        readings["organic_matter"] = round(rng.uniform(20.5, 29.5), 1)

    # 偶尔缺采一个微量元素，训练模型不要补值
    if rng.random() < MISSING_RATE:
        readings.pop(rng.choice(["dtpa_fe", "dtpa_mn", "dtpa_cu"]), None)

    return readings


def build_reference(params: Dict[str, Any]) -> Dict[str, Any]:
    """给模型看的判据，避免它靠记忆猜阈值。"""
    reference: Dict[str, Any] = {}
    for key, param in params.items():
        item: Dict[str, Any] = {}
        for field in ("optimal", "acceptable", "critical_low", "critical_high", "warning", "critical", "grades"):
            if field in param:
                item[field] = param[field]
        reference[key] = item
    return reference


def label_case(readings: Dict[str, float], params: Dict[str, Any]) -> Dict[str, Any]:
    """确定性判定：分级 → 问题定位 → 状态 → 建议。"""
    issues: List[Dict[str, Any]] = []
    grades: Dict[str, int] = {}

    for key in BIG_FOUR:
        if key not in readings:
            continue
        level = grade_of(readings[key], params[key]["grades"])
        if level is None:
            continue
        grades[key] = level
        if level >= 5:
            issues.append({
                "parameter": key,
                "type": "deficiency",
                "severity": "severe" if level == 6 else "moderate",
                "grade": level,
                "value": readings[key],
            })

    ph = readings.get("ph")
    if ph is not None:
        if ph < 4.5 or ph > 8.5:
            issues.append({"parameter": "ph", "type": "acidification" if ph < 4.5 else "excess", "severity": "severe", "value": ph})
        elif ph < 5.0:
            issues.append({"parameter": "ph", "type": "acidification", "severity": "moderate", "value": ph})
        elif ph > 7.5:
            issues.append({"parameter": "ph", "type": "excess", "severity": "moderate", "value": ph})

    ec = readings.get("ec")
    if ec is not None:
        if ec >= params["ec"]["critical"]:
            issues.append({"parameter": "ec", "type": "salinity", "severity": "severe", "value": ec})
        elif ec >= params["ec"]["warning"]:
            issues.append({"parameter": "ec", "type": "salinity", "severity": "moderate", "value": ec})

    cec = readings.get("cec")
    if cec is not None and cec < params["cec"]["critical_low"]:
        issues.append({"parameter": "cec", "type": "deficiency", "severity": "moderate", "value": cec})

    for key in ("dtpa_zn", "hotwater_b", "dtpa_fe", "dtpa_mn", "dtpa_cu"):
        value = readings.get(key)
        if value is None or key not in params:
            continue
        critical = params[key]["critical_low"]
        if value < critical:
            issues.append({
                "parameter": key,
                "type": "deficiency",
                "severity": "severe" if value < critical * 0.6 else "moderate",
                "value": value,
            })

    if any(issue["severity"] == "severe" for issue in issues):
        status = "critical"
    elif issues:
        status = "warning"
    else:
        status = "ok"

    return {"status": status, "grades": grades, "issues": issues, "advice": render_advice(issues)}


def render_advice(issues: List[Dict[str, Any]]) -> str:
    if not issues:
        return "各项指标均在适宜范围，按常规水肥管理即可。"

    parts: List[str] = []
    for issue in issues:
        key, kind = issue["parameter"], issue["type"]
        action = ACTIONS.get(key)
        if isinstance(action, dict):
            action = action.get(kind)
        if action and action not in parts:
            parts.append(action)

    if not parts:
        return "存在偏离项，建议复测确认后再调整管理措施。"
    return "；".join(parts) + "。"


def make_case(rng: random.Random, index: int, soil: Dict[str, Any], scenario: str) -> Dict[str, Any]:
    params = soil["parameters"]
    readings = sample_readings(rng, scenario, params)

    return {
        "id": f"gen-soil-{index:04d}",
        "scenario": scenario,
        "input": {
            "report_id": f"SOIL-{index:04d}",
            "crop": "rice",
            "system": "soil",
            "stage": rng.choice(list(soil["stages"])),
            "units": soil["units"],
            "readings": readings,
            "reference": build_reference(params),
        },
        "label": label_case(readings, params),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="生成土壤情况 JSON 报文（供 LLM 判读 / 微调）")
    parser.add_argument("--count", type=int, default=100, help="生成条数")
    parser.add_argument("--seed", type=int, default=42, help="随机种子，保证可复现")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出 .json 路径")
    args = parser.parse_args()

    soil = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["soil"]
    rng = random.Random(args.seed)

    records = [make_case(rng, i, soil, pick_scenario(rng)) for i in range(1, args.count + 1)]

    payload = {
        "meta": {
            "generator": "tools/gen_soil_cases.py",
            "baseline": "data/rice_baseline.json",
            "crop": "rice",
            "seed": args.seed,
            "count": len(records),
            "scenarios": {name: round(weight, 2) for name, weight in SCENARIOS},
            "labeling_rules": {
                "grades": "有机质/全氮/有效磷/速效钾按全国第二次土壤普查六级制分级",
                "issue": "分级 >= 5 记 deficiency；grade 6 为 severe、5 为 moderate",
                "ph": "<4.5 或 >8.5 severe；4.5-5.0 酸化 / >7.5 偏碱 moderate",
                "ec": ">=4.0 severe；2.0-4.0 moderate",
                "micronutrient": "低于 critical_low 记 deficiency，低于其 60% 记 severe",
                "status": "任一 severe → critical；有 issue → warning；否则 ok",
                "missing": f"{int(MISSING_RATE * 100)}% 的样本随机缺采一项微量元素，表示未采集"
            },
            "for_finetuning": "input 作为 user 消息内容，label 作为 assistant 目标（均为纯 JSON）"
        },
        "records": records,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    status_count: Dict[str, int] = {}
    for record in records:
        status = record["label"]["status"]
        status_count[status] = status_count.get(status, 0) + 1

    print(f"生成 {len(records)} 条 → {args.out}")
    print(f"状态分布：{status_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
