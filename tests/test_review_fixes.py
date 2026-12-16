"""Code review 後的修正：端點自動偵測、快取不落地、存取控制、節流、CSV 防注入、對應確認、替代藥信心等級。"""
from __future__ import annotations

import asyncio
import csv
import json
import os
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import twddi.web
from twddi import mock_drugbank
from twddi.barcode import BarcodeIndex, csv_safe, csv_unsafe, parse
from twddi.config import ROOT, Settings
from twddi.providers.drugbank import DrugBankProvider, TokenManager
from twddi.cache import TTLCache
from twddi.service import build_services
from twddi.tw_drugs import TWDrugTable
from twddi.web import SESSION_COOKIE, build_app

SAMPLE = ROOT / "data" / "tw_drugs_sample.csv"


def settings(**kw) -> Settings:
    base = dict(drugbank_mock=True, tw_drug_files=[SAMPLE], surrogate_file=ROOT / "data" / "surrogates.csv")
    base.update(kw)
    return Settings(**base)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- DrugBank 端點
def test_name_search_autodetect_prefers_product_concepts():
    async def go():
        svc = build_services(settings())
        try:
            hit = await svc.provider.find_ingredient("simvastatin")
            return svc.provider.name_path, hit
        finally:
            await svc.aclose()

    path, hit = run(go())
    assert path == "/v1/product_concepts" and hit.id == "DB00641"


def test_name_search_autodetect_falls_back_and_region_query():
    seen: list[httpx.URL] = []
    inner = mock_drugbank.make_handler(("product_concepts",))

    def spy(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return inner(request)

    async def go():
        svc = build_services(settings(), db_transport=httpx.MockTransport(spy))
        try:
            hit = await svc.provider.find_ingredient("warfarin")
            dom = await svc.provider.find_ingredient("domperidone")  # 非美國上市：region=us 必須查無
            return svc.provider.name_path, hit, dom
        finally:
            await svc.aclose()

    path, hit, dom = run(go())
    assert path == "/v1/drug_names" and hit.id == "DB00682" and dom is None
    names = [u for u in seen if u.path.endswith("/drug_names")]
    assert names and all(u.params.get("region") == "us" for u in names)


def test_name_search_explicit_path_style_and_total_failure():
    async def go():
        svc = build_services(settings(drugbank_name_search_path="/v1/{region}/drug_names"))
        bad = build_services(settings(), db_transport=mock_drugbank.transport(("product_concepts", "drug_names")))
        try:
            ok = await svc.provider.find_ingredient("metformin")
            res = await bad.checker.check([{"id": "SAMPLE001"}, {"id": "SAMPLE002"}])
            return ok, res
        finally:
            await svc.aclose()
            await bad.aclose()

    ok, res = run(go())
    assert ok.id == "DB00331"
    note = res["inputs"][0]["ingredients"][0]["note"]
    assert "找不到可用的名稱搜尋端點" in note and "DRUGBANK_NAME_SEARCH_PATH" in note


def test_token_ttl_body_and_adaptive_margin():
    bodies = []

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tokens"):
            bodies.append(json.loads(request.content))
        return mock_drugbank.handler(request)

    async def go():
        svc = build_services(settings(), db_transport=httpx.MockTransport(spy))
        try:
            await svc.provider.find_ingredient("amlodipine")
        finally:
            await svc.aclose()

    run(go())
    assert bodies == [{"ttl": 12}]  # 官方範例；DRUGBANK_TOKEN_TTL 可改
    tm = TokenManager(settings())
    now = time.time()
    tm._token, tm._issued, tm._exp = "t", now, now + 60  # 60 秒短效 token：不應每次都重換
    assert tm._valid()
    tm._issued, tm._exp = now - 55, now + 5  # 剩 5 秒 < 壽命 10% → 換發
    assert not tm._valid()
    tm._issued, tm._exp = now - 3600, now + 7200  # 長效 token：提前 120 秒換發
    assert tm._valid()
    tm._exp = now + 100
    assert not tm._valid()


def test_selfcheck_reports_endpoint_and_region():
    async def go():
        svc = build_services(settings())
        try:
            return await svc.provider.selfcheck()
        finally:
            await svc.aclose()

    out = run(go())
    assert out["name_search"]["endpoint"] == "/v1/product_concepts" and out["name_search"]["params"]["region"] == "us"
    assert out["region_check"].startswith("OK")


# ------------------------------------------------------------------ 快取
def test_default_cache_does_not_persist(tmp_path):
    async def go(s):
        cache = TTLCache(s.cache_path if s.persistent_cache else None)
        db = DrugBankProvider(s, cache, transport=mock_drugbank.transport())
        try:
            await db.find_ingredient("warfarin")
        finally:
            await db.aclose()

    base = dict(drugbank_mock=False, drugbank_api_key=mock_drugbank.MOCK_API_KEY)
    s0 = Settings(cache_path=tmp_path / "a.sqlite", **base)
    assert s0.cache_lookup_seconds == 0 and not s0.persistent_cache
    run(go(s0))
    assert not (tmp_path / "a.sqlite").exists()
    s1 = Settings(cache_path=tmp_path / "b.sqlite", cache_lookup_seconds=60, **base)
    run(go(s1))
    assert (tmp_path / "b.sqlite").exists()


def test_drugbank_request_count_reported():
    async def go():
        svc = build_services(settings())
        try:
            a = await svc.checker.check([{"id": "SAMPLE001"}, {"id": "SAMPLE002"}])
            b = await svc.checker.check([{"id": "SAMPLE001"}, {"id": "SAMPLE002"}])
            return a["api_requests"], b["api_requests"]
        finally:
            await svc.aclose()

    first, second = run(go())
    assert first >= 3 and second == 1  # 第二次成分已在記憶體暫存，只剩 DDI 查詢


# ------------------------------------------------------------- 存取控制
def test_fail_closed_settings_and_run_py():
    assert Settings(app_host="0.0.0.0").open_access_problem()
    assert not Settings(app_host="0.0.0.0", app_access_key="k").open_access_problem()
    assert not Settings(app_host="0.0.0.0", app_allow_open=True).open_access_problem()
    assert not Settings(app_host="127.0.0.1").open_access_problem()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "DRUGBANK_"))}
    env.update(APP_HOST="0.0.0.0", APP_ACCESS_KEY="", APP_ALLOW_OPEN="0", APP_PORT="8799")
    p = subprocess.run([sys.executable, str(ROOT / "run.py")], env=env, cwd=ROOT, capture_output=True,
                       text=True, timeout=30)
    assert p.returncode != 0 and "拒絕啟動" in p.stderr


def test_no_key_only_loopback_clients():
    app = build_app(settings())
    with TestClient(app, client=("192.168.1.50", 50000)) as c:
        r = c.get("/api/search", params={"q": "脈優"})
        assert r.status_code == 403 and "APP_ACCESS_KEY" in r.json()["detail"]
        assert c.get("/api/health").status_code == 200
    with TestClient(build_app(settings()), client=("127.0.0.1", 50000)) as c:
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 200
        ch = c.post("/api/scan/channel").json()
    with TestClient(build_app(settings(app_allow_open=True)), client=("192.168.1.50", 50000)) as c:
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 200
    assert ch["channel"]


def test_cookie_session_login_and_logout():
    with TestClient(build_app(settings(app_access_key="secret"))) as c:
        assert c.get("/api/health").json()["signed_in"] is False
        assert c.post("/api/session", json={"key": "nope"}).status_code == 401
        r = c.post("/api/session", json={"key": "secret"})
        cookie = r.headers["set-cookie"].lower()
        assert r.status_code == 200 and "httponly" in cookie and "samesite=strict" in cookie and "path=/api" in cookie
        assert "secret" not in r.headers["set-cookie"]  # cookie 不含存取碼本身
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 200  # 不必再帶標頭
        assert c.get("/api/health").json()["signed_in"] is True
        c.delete("/api/session")
        c.cookies.clear()
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 401
        # 偽造或過期的 cookie 無效
        c.cookies.set(SESSION_COOKIE, f"{int(time.time()) + 999}.deadbeef", path="/api")
        assert c.get("/api/search", params={"q": "脈優"}).status_code == 401


def test_rate_limit_and_length_limits():
    with TestClient(build_app(settings(app_access_key="k", app_rate_limit=3))) as c:
        h = {"X-Access-Key": "k"}
        body = {"items": [{"id": "SAMPLE001"}, {"id": "SAMPLE002"}]}
        codes = [c.post("/api/ddi", json=body, headers=h).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
    with TestClient(build_app(settings(app_access_key="k", app_rate_limit=2))) as c:
        codes = [c.get("/api/search", params={"q": "x"}, headers={"X-Access-Key": "bad"}).status_code for _ in range(3)]
        assert codes == [401, 401, 429]  # 猜存取碼也會被節流
    with TestClient(build_app(settings(app_access_key="k"))) as c:
        h = {"X-Access-Key": "k"}
        assert c.get("/api/search", params={"q": "a" * 101}, headers=h).status_code == 422
        assert c.post("/api/resolve", json={"items": [{"query": "a" * 201}]}, headers=h).status_code == 422


def test_docs_off_by_default_and_security_headers():
    with TestClient(build_app(settings(app_allow_open=True))) as c:
        assert c.get("/api/docs").status_code == 404 and c.get("/api/openapi.json").status_code == 404
        for page in ("/", "/scan"):
            r = c.get(page)
            csp = r.headers["content-security-policy"]
            assert "script-src 'self' 'wasm-unsafe-eval'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
            assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
            assert "<script>" not in r.text and "<script type=\"module\">" not in r.text  # 沒有 inline script
    with TestClient(build_app(settings(app_allow_open=True, app_enable_docs=True))) as c:
        assert c.get("/api/docs").status_code == 200


def test_frontend_does_not_store_access_key():
    js = (ROOT / "twddi" / "static" / "app.js").read_text(encoding="utf-8")
    assert "localStorage.setItem" not in js and "X-Access-Key" not in js


def test_web_module_import_is_lazy():
    assert "app" not in vars(twddi.web)  # import 不會建立 app、不讀 .env


# --------------------------------------------------------------- 條碼學習檔
def test_barcode_csv_formula_injection(tmp_path):
    assert csv_safe("=HYPERLINK(1)") == "'=HYPERLINK(1)" and csv_safe("ABC") == "ABC"
    assert csv_unsafe("'=X") == "=X" and csv_unsafe("'abc") == "'abc"
    assert not BarcodeIndex.learnable(parse("-2+3")) and not BarcodeIndex.learnable(parse("=1+1"))
    assert BarcodeIndex.learnable(parse("AB-1234")) and BarcodeIndex.learnable(parse("(01)04719999000019"))
    src = tmp_path / "drugs.csv"
    src.write_text("藥品代號,藥品中文名稱,藥品英文名稱,成份,ATC代碼\n"
                   "-X01,=HYPERLINK(\"http://x\"),@SUM(A1),WARFARIN 5MG,B01AA03\n", encoding="utf-8")
    table = TWDrugTable.load([src])
    learned = tmp_path / "barcodes.csv"
    idx = BarcodeIndex(table, learned)
    drug = table.drugs[0]
    idx.learn("HOSP12345", drug.id)
    rows = list(csv.reader(learned.read_text(encoding="utf-8").splitlines()))
    assert all(not cell.startswith(("=", "+", "-", "@")) for row in rows for cell in row)
    again = BarcodeIndex(table, learned)  # 重新讀回仍對應到原藥品
    assert again.lookup("HOSP12345")["matches"][0]["id"] == drug.id


# ------------------------------------------------------- 對應確認與信心等級
def test_match_confirmation_flags():
    async def go():
        svc = build_services(settings())
        try:
            res = await svc.checker.check([
                {"query": "norvsc"},  # 錯字 → 模糊比對
                {"query": "SAMPLE006"},  # 代碼完全相同
                {"id": "SAMPLE004", "query": "plavx", "confirmed": True},  # 介面已確認
                {"query": "amlo"},  # 開頭相符但有不同成分的品項（Norvasc / Caduet）
            ])
            search = await svc.resolver.search("norvsc", 5)
            return res, search
        finally:
            await svc.aclose()

    res, search = run(go())
    a, b, c, d = res["inputs"]
    assert a["confirm"] and a["match_kind"] == "fuzzy" and "模糊比對" in a["confirm_reason"]
    assert not b["confirm"] and b["match_kind"] == "code"
    assert not c["confirm"] and c["confirmed"]
    assert d["confirm"] and "不同成分" in d["confirm_reason"]
    confirm_w = [w for w in res["warnings"] if w.startswith("請確認對應")]
    assert len(confirm_w) == 2 and res["warnings"][0].startswith("請確認對應：第 1 項「norvsc」")
    assert search[0]["match"] == "fuzzy" and search[0]["confirm"] is True


def test_surrogate_basis_confidence_and_full_atc():
    async def go():
        svc = build_services(settings())
        try:
            return await svc.checker.check([{"id": "SAMPLE009"}, {"id": "SAMPLE008"}])
        finally:
            await svc.aclose()

    res = run(go())
    dom = res["inputs"][0]["ingredients"][0]
    assert dom["surrogate_basis"] == "atc" and dom["surrogate_confidence"] == "中"
    assert dom["atc"] == "A03FA03" and dom["surrogate_atc"] == "A03FA01"
    assert "替代依據：ATC 同組規則，信心：中" in res["footnotes"][0]
    assert "A03FA03" in res["footnotes"][0] and "A03FA01" in res["footnotes"][0]
    row = res["interactions"][0]
    side = row["a"] if row["a"]["surrogate"] else row["b"]
    assert side["surrogate_confidence"] == "中" and side["surrogate_atc"] == "A03FA01"
