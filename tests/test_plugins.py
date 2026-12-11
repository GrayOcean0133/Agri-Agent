# -*- coding: utf-8 -*-
"""五个农业插件的契约测试：每个插件只测它自己的判定与边界，不联网。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agent import Kernel, Page
from agent.builtins import register_all
from agent.builtins.ui_http import build_server
from agent.contracts import Memory, Provider
from agent.registry import Registry, load_plugin_dir, registry as global_registry

REPO = Path(__file__).resolve().parents[1]


class FakeProvider(Provider):
    name = "fake"

    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
        self.calls = []

    def complete(self, messages):
        self.calls.append(list(messages))
        return self.responses.pop(0) if self.responses else ""


class SimpleMemory(Memory):
    name = "simple"

    def prepare(self, history, system_prompt):
        safe = [dict(m) for m in (history or []) if isinstance(m, dict)]
        if not safe or safe[0].get("role") != "system":
            safe.insert(0, {"role": "system", "content": system_prompt})
        return safe


@pytest.fixture(scope="module", autouse=True)
def plugins():
    """把内置插件与仓库里的 plugins/ 都注册进全局注册表（只做一次）。"""
    register_all()
    load_plugin_dir(REPO / "plugins")
    return global_registry


@pytest.fixture()
def call():
    def runner(name: str, **kwargs):
        spec = global_registry.tool(name)
        assert spec is not None, f"工具未注册：{name}"
        return spec.func(**kwargs)

    return runner


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


# -- 插件0：系统提示词注入 ---------------------------------------------------
def test_injected_rule_reaches_system_message(workspace, call):
    rule = "判定缺素时必须同时给出实测值与本底阈值"
    assert call("inject_system_prompt", rule=rule)["action"] == "injected"

    middleware = next(m for m in global_registry.middlewares if m.name == "prompt-injector")
    messages = [
        {"role": "system", "content": "base prompt"},
        {"role": "user", "content": "土壤有效磷 2.4，怎么判"},
    ]
    merged = middleware.before_model_call(messages, type("Ctx", (), {"state": {}})())

    assert merged[0]["content"].startswith("base prompt")
    assert rule in merged[0]["content"]
    assert messages[0]["content"] == "base prompt"  # 原列表不被改写


def test_kernel_actually_sends_injected_rule(workspace, call):
    call("inject_system_prompt", rule="一律用 JSON 回答")
    middleware = next(m for m in global_registry.middlewares if m.name == "prompt-injector")
    provider = FakeProvider("done")

    reg = Registry()
    reg.register_provider(provider)
    reg.register_memory(SimpleMemory())
    reg.register_middleware(middleware)
    Kernel(reg).run_turn("你好")

    assert "一律用 JSON 回答" in provider.calls[0][0]["content"]


def test_prompt_rule_dedup_and_clear(workspace, call):
    assert call("inject_system_prompt", rule="先看数据再下结论")["action"] == "injected"
    assert call("inject_system_prompt", rule="先看数据再下结论")["action"] == "duplicated"
    assert call("list_system_prompts")["count"] == 1

    assert call("remove_system_prompt", rule_id="all")["count"] == 0
    assert call("list_system_prompts")["count"] == 0


def test_prompt_rule_rejects_empty_and_oversized(workspace, call):
    assert call("inject_system_prompt", rule="   ")["ok"] is False
    assert call("inject_system_prompt", rule="长" * 500)["ok"] is False


# -- 插件1：记忆写入 / 更新 --------------------------------------------------
def test_memory_write_updates_same_key(workspace, call):
    assert call("memory_write", key="田块-3A-pH", value="6.1", tags="土培,3A")["action"] == "created"
    updated = call("memory_write", key="田块-3A-pH", value="5.8", tags="土培,3A")

    assert updated["action"] == "updated"
    assert updated["total"] == 1
    assert call("memory_get", key="田块-3A-pH")["entry"]["value"] == "5.8"


def test_memory_search_by_tag_and_delete(workspace, call):
    call("memory_write", key="田块-3A-pH", value="5.8", tags="3A")
    call("memory_write", key="田块-4B-pH", value="6.6", tags="4B")

    assert call("memory_search", tag="3A")["count"] == 1
    assert call("memory_search", query="田块")["count"] == 2
    assert call("memory_delete", key="田块-3A-pH")["total"] == 1
    assert call("memory_get", key="田块-3A-pH")["found"] is False


# -- 插件2：JSON 解包 --------------------------------------------------------
def test_json_unpack_flattens_paths_and_truncates_long_lists(call):
    payload = json.dumps({"readings": {"ph": 6.1, "zn": [1, 2, 3, 4, 5, 6, 7]}}, ensure_ascii=False)
    result = call("json_unpack", payload=payload, max_items=30)

    assert result["ok"] is True
    assert result["flat"]["readings.ph"] == 6.1
    assert "readings.zn[0]" in result["flat"]
    assert "readings.zn[+2]" in result["flat"]  # 超过 5 项的部分折叠
    assert result["truncated"] is True


def test_json_get_reads_by_unpacked_path(call):
    payload = json.dumps({"issues": [{"parameter": "available_p"}]})

    assert call("json_get", payload=payload, path="issues[0].parameter")["value"] == "available_p"
    missing = call("json_get", payload=payload, path="issues[5].parameter")
    assert missing["ok"] is False
    assert "路径不存在" in missing["error"]


def test_json_unpack_reads_file_path(call, tmp_path):
    path = tmp_path / "case.json"
    path.write_text(json.dumps({"label": {"status": "warning"}}), encoding="utf-8")

    result = call("json_unpack", payload=str(path))
    assert result["flat"] == {"label.status": "warning"}


# -- 插件3：养分序列 --------------------------------------------------------
def test_soil_series_flags_critical_phosphorus(call):
    result = call("nutrient_series", case_id="soil-03")

    assert result["ok"] is True
    assert result["system"] == "soil"
    phosphorus = next(item for item in result["series"] if item["key"] == "available_p")
    assert phosphorus["value"] == 2.4
    assert phosphorus["level"] == "deficient"


def test_hydroponic_series_flags_iron_deficiency(call):
    result = call("nutrient_series", case_id="hydro-02")

    assert result["system"] == "hydroponic"
    iron = next(item for item in result["series"] if item["key"] == "Fe")
    assert iron["level"] == "deficient"
    assert result["solution"]["ph"]["value"] == 6.4


def test_nutrient_series_reports_unknown_case(call):
    result = call("nutrient_series", case_id="nope-99")
    assert result["ok"] is False
    assert "available" in result


# -- 插件4：作物选择与数据库 ------------------------------------------------
def test_crop_profile_marks_verified_and_reference(call):
    rice = call("crop_profile", crop="水稻")["crop"]
    assert rice["level"] == "verified"
    assert rice["hydroponic"]["element_mg_per_L"]["N"] == [40, 40]

    wheat = call("crop_profile", crop="wheat")["crop"]
    assert wheat["level"] == "reference"


def test_crop_catalog_filters(call):
    assert call("crop_catalog")["count"] == 6
    hits = call("crop_catalog", query="禾本科")
    assert {item["id"] for item in hits["crops"]} == {"rice", "wheat", "maize"}


def test_db_build_then_readonly_query(call, tmp_path):
    db_path = str(tmp_path / "agent.db")
    built = call("db_build", db_path=db_path)

    assert built["ok"] is True
    assert built["tables"]["crops"] == 6
    assert built["tables"]["cases"] >= 214

    rows = call("db_query", sql="select id, level from crops order by id", db_path=db_path)["rows"]
    assert ["rice", "verified"] in rows

    blocked = call("db_query", sql="delete from crops", db_path=db_path)
    assert blocked["ok"] is False
    assert "只允许 SELECT / WITH" in blocked["error"]


# -- 页面扩展点：插件页面由 HTTP 界面挂出来 ---------------------------------
def test_http_ui_serves_plugin_pages():
    import threading

    server = build_server(Kernel(global_registry), port=0, max_steps=2)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/api/plugins") as resp:
            summary = json.load(resp)
        assert {page["path"] for page in summary["pages"]} >= {"/nutrients", "/api/nutrients"}

        with urllib.request.urlopen(f"{base}/nutrients") as resp:
            assert resp.status == 200
            assert "养分视图" in resp.read().decode("utf-8")

        with urllib.request.urlopen(f"{base}/api/nutrients?case_id=soil-01") as resp:
            payload = json.load(resp)
        assert payload["ok"] is True
        assert payload["case_id"] == "soil-01"
        assert payload["series"]
    finally:
        server.shutdown()
        server.server_close()


def test_plugin_page_errors_do_not_kill_ui():
    import threading

    def boom(request):
        raise RuntimeError("bad page")

    reg = Registry()
    reg.register_provider(FakeProvider())
    reg.register_memory(SimpleMemory())
    reg.register_page(Page(path="/boom", handler=boom))

    server = build_server(Kernel(reg), port=0, max_steps=1)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(f"{base}/boom")
        assert error.value.code == 500
    finally:
        server.shutdown()
        server.server_close()


def test_tool_specs_stay_unique():
    names = [spec.name for spec in global_registry.specs.values()]
    assert len(names) == len(set(names))
    assert {"memory_write", "json_unpack", "nutrient_series", "db_query"} <= set(names)
