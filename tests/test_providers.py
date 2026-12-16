"""可切換資料來源（轉接頭）：介面契約、本地資料表、分級對照、自訂轉接頭、切換後主流程一致。"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from twddi.config import ROOT, Settings
from twddi.providers import DDIProvider, IngredientHit, Interaction, build_provider, check_settings
from twddi.providers.base import SEVERITIES, normalize_severity, parse_severity_map
from twddi.cache import TTLCache
from twddi.service import build_services
from twddi.web import build_app

SAMPLE = ROOT / "data" / "tw_drugs_sample.csv"
TABLE = ROOT / "data" / "ddi_table_sample.csv"
QUERIES = ["脈優", "素果", "吐納麥", "伯基", "膠保", "可化凝"]


def settings(**kw) -> Settings:
    base = dict(drugbank_mock=True, tw_drug_files=[SAMPLE], surrogate_file=ROOT / "data" / "surrogates.csv",
                ddi_table_files=[TABLE])
    base.update(kw)
    return Settings(**base)


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------- 介面契約
@pytest.mark.parametrize("provider", ["drugbank", "table"])
def test_provider_contract(provider):
    async def go():
        p = build_provider(settings(ddi_provider=provider), TTLCache(None))
        try:
            w, a, none = (await p.find_ingredient("warfarin"), await p.find_ingredient("aspirin"),
                          await p.find_ingredient("xyzzy"))
            ix = await p.interactions([w.id, a.id])
            return p, w, a, none, ix
        finally:
            await p.aclose()

    p, w, a, none, ix = run(go())
    assert isinstance(p, DDIProvider) and p.key == provider
    assert isinstance(w, IngredientHit) and isinstance(a, IngredientHit) and none is None
    assert ix and all(isinstance(i, Interaction) and i.severity in SEVERITIES for i in ix)
    assert {ix[0].a_id, ix[0].b_id} == {w.id, a.id} and ix[0].severity == "major"
    info = p.info()
    assert {"key", "name", "label", "mode", "remote", "missing_phrase", "coverage_phrase"} <= set(info)


def test_switching_provider_keeps_pipeline_results():
    """同一組台灣藥品，換資料來源後：對應、替代藥 *、交互作用組合與嚴重度一致（示範表與模擬 DrugBank 內容相同）。"""
    async def go(provider):
        svc = build_services(settings(ddi_provider=provider))
        try:
            return await svc.checker.check([{"query": q} for q in QUERIES])
        finally:
            await svc.aclose()

    def summary(res):
        return ({(r["a"]["index"], r["b"]["index"], r["severity"]) for r in res["interactions"]},
                [[(g["status"], g["surrogate_inn"]) for g in i["ingredients"]] for i in res["inputs"]],
                len(res["footnotes"]))

    db, tb = run(go("drugbank")), run(go("table"))
    assert summary(db) == summary(tb)
    assert db["provider"]["remote"] is True and tb["provider"]["remote"] is False
    assert tb["api_requests"] == 0 and tb["source"] == "本地 DDI 資料表"
    assert "在 本地 DDI 資料表 未收錄" in tb["footnotes"][0]
    assert "資料表有收錄的藥" in tb["inputs"][2]["ingredients"][0]["surrogate_method"]
    assert "在 DrugBank US 查無上市資料" in db["footnotes"][0]


# ------------------------------------------------------------ 本地資料表
def test_table_chinese_headers_alias_and_severity_map(tmp_path):
    f = tmp_path / "his.csv"
    f.write_text("成分A,成分B,嚴重度,說明,處置\n"
                 "ACETYLSALICYLIC ACID,WARFARIN SODIUM,X,出血風險,避免併用\n"
                 "Clopidogrel,Omeprazole,D,降低活化,改用其他 PPI\n"
                 "Amlodipine,Simvastatin,Q,濃度上升,限劑量\n"
                 ",Warfarin,X,缺藥名,\n", encoding="utf-8")
    s = settings(ddi_provider="table", ddi_table_files=[f], ddi_severity_map="X=major, D=moderate",
                 ddi_table_name="院內 DDI 表")

    async def go():
        p = build_provider(s, TTLCache(None))
        hit = await p.find_ingredient("aspirin")  # 別名：aspirin = acetylsalicylic acid
        w = await p.find_ingredient("warfarin")
        ix = await p.interactions([hit.id, w.id, (await p.find_ingredient("clopidogrel")).id,
                                   (await p.find_ingredient("omeprazole")).id,
                                   (await p.find_ingredient("amlodipine")).id, (await p.find_ingredient("simvastatin")).id])
        return p, hit, ix, await p.selfcheck()

    p, hit, ix, sc = run(go())
    assert hit and hit.matched_by == "alias" and p.name == "院內 DDI 表"
    by = {frozenset((i.a_id, i.b_id)): i for i in ix}
    assert by[frozenset(("acetylsalicylic acid", "warfarin"))].severity == "major"
    clo = by[frozenset(("clopidogrel", "omeprazole"))]
    assert clo.severity == "moderate" and clo.severity_raw == "D" and clo.management == "改用其他 PPI"
    assert by[frozenset(("amlodipine", "simvastatin"))].severity == "unknown"  # Q 未對照 → 未分級
    assert "Q" in sc["severity_warning"] and sc["skipped_rows"] == ["his.csv 第 5 列"]


def test_severity_map_validation_and_defaults():
    assert parse_severity_map("X=major,d=Moderate") == {"x": "major", "d": "moderate"}
    with pytest.raises(ValueError):
        parse_severity_map("X=critical")
    assert normalize_severity("Contraindicated") == "major" and normalize_severity("輕微") == "minor"
    assert normalize_severity("weird") == "unknown"
    assert normalize_severity("C", {"c": "moderate"}) == "moderate"


def test_surrogate_on_missing_off():
    async def go():
        svc = build_services(settings(ddi_provider="table", surrogate_on_missing=False))
        try:
            return await svc.checker.check([{"query": "吐納麥"}, {"query": "伯基"}])
        finally:
            await svc.aclose()

    res = run(go())
    dom = res["inputs"][0]["ingredients"][0]
    assert dom["status"] == "unresolved" and "SURROGATE_ON_MISSING=0" in dom["note"]
    assert not res["footnotes"] and not res["interactions"]


# ---------------------------------------------------------- 自訂轉接頭
class FakeHISProvider(DDIProvider):
    """示範：院內系統的轉接頭只要實作兩個方法。"""
    key, name, remote = "his", "院內 HIS", False

    def __init__(self, s, cache, transport=None):
        self.s = s

    async def find_ingredient(self, name):
        return IngredientHit(id=name.upper(), name=name.title()) if name in ("warfarin", "aspirin") else None

    async def interactions(self, ids):
        return [Interaction(a_id="ASPIRIN", b_id="WARFARIN", severity="major", description="HIS 示範")] \
            if {"ASPIRIN", "WARFARIN"} <= set(ids) else []


def test_custom_provider_by_module_path():
    async def go():
        svc = build_services(settings(ddi_provider="test_providers:FakeHISProvider"))
        try:
            return await svc.checker.check([{"query": "伯基"}, {"query": "可化凝"}])
        finally:
            await svc.aclose()

    res = run(go())
    assert res["source"] == "院內 HIS" and res["interactions"][0]["description"] == "HIS 示範"
    assert res["interactions"][0]["description_annotated"] == "HIS 示範"


def test_provider_from_env_keeps_class_name_case(monkeypatch):
    # README 的寫法：.env 設 DDI_PROVIDER=模組:類別。類別名稱大小寫必須保留，登記名稱則不分大小寫
    monkeypatch.setenv("DDI_PROVIDER", "test_providers:FakeHISProvider")
    s = Settings.from_env()
    assert s.ddi_provider == "test_providers:FakeHISProvider" and not check_settings(s)
    svc = build_services(s)
    assert svc.provider.name == "院內 HIS"
    run(svc.aclose())
    monkeypatch.setenv("DDI_PROVIDER", "Table")
    monkeypatch.setenv("DDI_TABLE_FILES", str(ROOT / "data" / "ddi_table_sample.csv"))
    s = Settings.from_env()
    svc = build_services(s)
    assert not check_settings(s) and svc.provider.key == "table" and not s.persistent_cache
    run(svc.aclose())


def test_bad_provider_settings():
    assert "不存在" in check_settings(Settings(ddi_provider="nope"))
    assert "DDI_TABLE_FILES" in check_settings(Settings(ddi_provider="table"))
    assert "找不到" in check_settings(Settings(ddi_provider="table", ddi_table_files=[ROOT / "no.csv"]))
    assert "critical" in check_settings(Settings(ddi_severity_map="X=critical"))
    assert check_settings(settings(ddi_provider="table")) == ""
    with pytest.raises(ValueError):
        build_provider(Settings(ddi_provider="nope"), TTLCache(None))
    with pytest.raises(ValueError):
        build_provider(Settings(ddi_provider="os:path"), TTLCache(None))  # 不是 DDIProvider
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "DRUGBANK_", "DDI_"))}
    env.update(DDI_PROVIDER="nope", APP_PORT="8798")
    p = subprocess.run([sys.executable, str(ROOT / "run.py")], env=env, cwd=ROOT, capture_output=True, text=True,
                       timeout=30)
    assert p.returncode != 0 and "設定錯誤" in p.stderr


def test_web_health_and_ddi_with_table_provider():
    with TestClient(build_app(settings(ddi_provider="table", app_access_key="k"))) as c:
        h = c.get("/api/health").json()["provider"]
        assert h["key"] == "table" and h["remote"] is False and h["rows"] == 6
        res = c.post("/api/ddi", json={"items": [{"id": "SAMPLE008"}, {"id": "SAMPLE006"}]},
                     headers={"X-Access-Key": "k"}).json()
        assert res["interactions"][0]["severity"] == "major" and res["source"] == "本地 DDI 資料表"
