"""以模擬 DrugBank + 假 MedGemma 測試整條流程：python -m pytest -q"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from twddi import mock_drugbank
from twddi.config import ROOT, Settings
from twddi.service import build_services
from twddi.textnorm import canonical, name_variants, split_ingredients
from twddi.web import build_app

FAKE_LLM = {
    "院內PLX": {"generic_names": ["clopidogrel"], "atc": "B01AC04", "confidence": 0.9},
    "Takecab": {"generic_names": ["vonoprazan"], "atc": "A02BC08", "confidence": 0.9},
}


def fake_llm_handler(request: httpx.Request) -> httpx.Response:
    prompt = json.loads(request.content)["messages"][0]["content"]
    if "Input:" in prompt:
        q = prompt.rsplit("Input:", 1)[1].strip()
        reply = json.dumps(FAKE_LLM.get(q, {"generic_names": [], "atc": ""}))
    elif "JSON array" in prompt:
        n = int(prompt.split("JSON array of ")[1].split()[0])
        reply = json.dumps([f"中文翻譯{i + 1}" for i in range(n)], ensure_ascii=False)
    else:
        reply = '{"candidates": [], "reason": ""}'
    return httpx.Response(200, json={"choices": [{"message": {"content": f"```json\n{reply}\n```"}}]})


def settings(**kw) -> Settings:
    base = dict(drugbank_mock=True, tw_drug_files=[ROOT / "data" / "tw_drugs_sample.csv"],
                surrogate_file=ROOT / "data" / "surrogates.csv")
    base.update(kw)
    return Settings(**base)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ textnorm
def test_split_and_canonical():
    assert split_ingredients("AMLODIPINE BESYLATE 6.94MG;ATORVASTATIN CALCIUM 10.85MG") == [
        "amlodipine besylate", "atorvastatin calcium"]
    assert split_ingredients("ACETAMINOPHEN (EQ TO PARACETAMOL) 500MG") == ["acetaminophen"]
    assert [canonical(x) for x in split_ingredients("AMOXICILLIN 500MG/CLAVULANATE POTASSIUM 125MG")] == [
        "amoxicillin", "clavulanate"]
    assert split_ingredients("LACTULOSE 10G/15ML") == ["lactulose"]
    assert canonical("CLOPIDOGREL BISULFATE") == "clopidogrel"
    assert canonical("Aluminium hydroxide") == "aluminum hydroxide"
    assert "valproic acid" in name_variants("SODIUM VALPROATE")
    assert "acetylsalicylic acid" in name_variants("aspirin")


# ------------------------------------------------------------------- search
@pytest.mark.parametrize("q,expect", [("脈優", "NORVASC"), ("norvsc", "NORVASC"), ("plavx", "PLAVIX"),
                                      ("保栓", "PLAVIX"), ("clopidogrel", "PLAVIX"), ("SAMPLE006", "COUMADIN")])
def test_search(q, expect):
    svc = build_services(settings())
    top = svc.table.search(q, 3)[0]
    assert expect in top[0].name_en and top[1] >= 88
    run(svc.aclose())


# ---------------------------------------------------------------------- DDI
def test_direct_surrogate_and_mapping_back():
    async def go():
        svc = build_services(settings())
        try:
            return await svc.checker.check([{"query": q} for q in ["脈優", "素果", "吐納麥", "伯基", "膠保", "可化凝"]])
        finally:
            await svc.aclose()

    res = run(go())
    by_q = {i["query"]: i for i in res["inputs"]}
    assert by_q["脈優"]["ingredients"][0]["status"] == "direct"
    dom = by_q["吐納麥"]["ingredients"][0]
    assert dom["status"] == "surrogate" and dom["surrogate_inn"] == "metoclopramide" and dom["surrogate_atc"] == "A03FA01"
    assert by_q["吐納麥"]["label"].endswith("*")
    assert by_q["膠保"]["ingredients"][0]["surrogate_inn"] == "sucralfate"
    assert by_q["伯基"]["ingredients"][0]["ref_name"] == "Acetylsalicylic acid"  # aspirin 別名
    sev = [r["severity"] for r in res["interactions"]]
    assert sev == sorted(sev, key=lambda s: {"major": 0, "moderate": 1, "minor": 2}[s])
    rebam = [r for r in res["interactions"] if "Sucralfate" in r["description"]][0]
    assert rebam["marked"] and rebam["a"]["label"].endswith("*")
    assert "Sucralfate*〔代替 Rebamipide：膠保膜衣錠〕" in rebam["description_annotated"]
    assert "Warfarin〔可化凝錠〕" in rebam["description_annotated"]
    assert len(res["footnotes"]) == 2


def test_combination_product_and_duplicates():
    async def go():
        svc = build_services(settings())
        try:
            return await svc.checker.check([{"query": "脂脈優"}, {"query": "素果"}, {"query": "脈優"}])
        finally:
            await svc.aclose()

    res = run(go())
    caduet = res["inputs"][0]
    assert [g["inn"] for g in caduet["ingredients"]] == ["amlodipine", "atorvastatin"]
    pairs = {(r["a"]["index"], r["b"]["index"]) for r in res["interactions"]}
    assert (0, 1) in pairs  # 複方中的 amlodipine ↔ 素果
    assert all(r["a"]["index"] != r["b"]["index"] for r in res["interactions"])
    assert any("重複成分" in w for w in res["warnings"])
    assert any("C10AA" in w and "併用" in w for w in res["warnings"])


def test_token_refresh_on_401():
    async def go():
        svc = build_services(settings())
        try:
            await svc.provider.find_ingredient("warfarin")
            before = mock_drugbank.stats["token_requests"]
            svc.provider.tokens._token, svc.provider.tokens._exp = "revoked-token", 9e12  # 模擬 token 被撤銷
            hit = await svc.provider.find_ingredient("metformin")
            return before, mock_drugbank.stats["token_requests"], hit
        finally:
            await svc.aclose()

    before, after, hit = run(go())
    assert hit.id == "DB00331"
    assert after == before + 1


def test_medgemma_paths():
    async def go():
        svc = build_services(settings(medgemma_base_url="http://fake/v1"),
                             llm_transport=httpx.MockTransport(fake_llm_handler))
        try:
            return await svc.checker.check([{"query": "院內PLX"}, {"query": "Takecab"}, {"query": "樂酸克"}],
                                           translate=True)
        finally:
            await svc.aclose()

    res = run(go())
    plx, tak = res["inputs"][0], res["inputs"][1]
    assert plx["match_method"] == "medgemma+table" and "PLAVIX" in plx["tw"]["name_en"]
    v = tak["ingredients"][0]
    assert v["status"] == "surrogate" and v["surrogate_inn"] == "omeprazole"  # 同 ATC A02BC → A02BC01
    assert all(r.get("description_zh", "").startswith("中文翻譯") for r in res["interactions"])


# ---------------------------------------------------------------------- web
def test_web_api_and_access_key():
    app = build_app(settings(app_access_key="secret"))
    with TestClient(app) as c:
        assert c.get("/api/health").json()["provider"]["mode"] == "mock"
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 401
        h = {"X-Access-Key": "secret"}
        r = c.get("/api/search", params={"q": "脈優"}, headers=h).json()["results"]
        assert r[0]["id"] == "SAMPLE001"
        res = c.post("/api/ddi", json={"items": [{"id": "SAMPLE004"}, {"id": "SAMPLE005"}]}, headers=h).json()
        assert res["interactions"][0]["severity"] == "major"
        assert c.get("/").status_code == 200
