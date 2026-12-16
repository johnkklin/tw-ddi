"""條碼解析、對應、學習、手機/POS 配對通道。"""
from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from twddi.barcode import BarcodeIndex, extract_gtins, gtin_valid, parse
from twddi.config import ROOT, Settings
from twddi.scanhub import ScanHub
from twddi.tw_drugs import TWDrugTable
from twddi.web import build_app

SAMPLE = ROOT / "data" / "tw_drugs_sample.csv"


def test_gtin_and_parse_variants():
    assert gtin_valid("4719999000019") and not gtin_valid("4719999000018")
    assert parse("4719999000019").gtin == "04719999000019"
    # GS1 DataMatrix 原始字串：(01) GTIN-14、(17) 效期、GS 分隔、(10) 批號
    p = parse("]d2010471999900001917271231\x1d10AB12\x1d21XYZ")
    assert (p.kind, p.gtin, p.expiry, p.lot, p.serial) == ("gs1", "04719999000019", "2027-12-31", "AB12", "XYZ")
    # 人可讀括號格式（zxing 預設輸出）
    p = parse("(01)04719999000019(17)270600(10)LOT9")
    assert (p.gtin, p.expiry, p.lot) == ("04719999000019", "2027-06", "LOT9")
    # 掃描器把 GS 設成 <GS> 字樣
    assert parse("0104719999000019<GS>10AB").lot == "AB"
    assert parse("*AC12345100*").cleaned == "AC12345100"
    assert parse("A001;B002;C003").tokens == ["A001", "B002", "C003"]
    assert extract_gtins("盒裝；4719999000019、鋁箔 4719999000026、錯誤 4719999000018") == [
        "04719999000019", "04719999000026"]


def test_lookup_and_learn(tmp_path):
    table = TWDrugTable.load([SAMPLE])
    idx = BarcodeIndex(table, tmp_path / "barcodes.csv")
    r = idx.lookup("4719999000019")
    assert r["matches"][0]["id"] == "SAMPLE001" and "GTIN" in r["matches"][0]["via"]
    assert idx.lookup("]d2010471999900005717290101\x1d10X1")["matches"][0]["id"] == "SAMPLE009"
    assert idx.lookup("sample004")["matches"][0]["id"] == "SAMPLE004"  # 院內碼/健保碼標籤
    multi = idx.lookup("RX|SAMPLE001|SAMPLE006|王小明")  # 藥袋 QR：多個代碼 + 其他文字
    assert [m["id"] for m in multi["matches"]] == ["SAMPLE001", "SAMPLE006"] and not multi["learnable"]
    unk = idx.lookup("4710000000004")
    assert unk["unknown"] and unk["learnable"]
    idx.learn("4710000000004", "SAMPLE003")
    assert BarcodeIndex(table, tmp_path / "barcodes.csv").lookup("04710000000004")["matches"][0]["id"] == "SAMPLE003"
    try:
        idx.learn("姓名:王小明;藥:SAMPLE001", "SAMPLE001")
        raise AssertionError("不應儲存可能含個資的內容")
    except ValueError:
        pass


def test_scanhub_stream():
    async def go():
        hub = ScanHub()
        c = hub.create()
        assert hub.get(c.id, "wrong") is None
        gen = hub.stream(hub.get(c.id, c.token))
        assert (await gen.__anext__()).startswith("event: ready")
        await hub.publish(c, {"code": "X"})
        msg = await gen.__anext__()
        await gen.aclose()
        return msg

    assert '"code": "X"' in asyncio.run(go())


def test_api_barcode_and_channel(tmp_path):
    s = Settings(drugbank_mock=True, tw_drug_files=[SAMPLE], surrogate_file=ROOT / "data" / "surrogates.csv",
                 barcode_file=tmp_path / "b.csv", app_access_key="k")
    with TestClient(build_app(s)) as c:
        h = {"X-Access-Key": "k"}
        assert c.get("/api/barcode", params={"code": "4719999000026"}, headers=h).json()["matches"][0]["id"] == "SAMPLE002"
        assert c.post("/api/barcode/learn", json={"code": "4710000000004", "id": "SAMPLE007"}, headers=h).status_code == 200
        assert c.post("/api/scan/channel").status_code == 401  # 建立通道需要存取碼
        ch = c.post("/api/scan/channel", headers=h).json()
        assert ch["url"].endswith(f"/scan?c={ch['channel']}#t={ch['token']}") and ch["qr"].startswith("data:image/svg")
        # 手機/POS 只憑通道 token，不需存取碼
        assert c.post(f"/api/scan/{ch['channel']}", json={"code": "4719999000019"}).status_code == 403
        r = c.post(f"/api/scan/{ch['channel']}", content="4710000000004",
                   headers={"X-Channel-Token": ch["token"], "X-Scan-Source": "pos"}).json()
        assert r["matches"][0]["id"] == "SAMPLE007"
        st = c.get(f"/api/scan/{ch['channel']}", headers={"X-Channel-Token": ch["token"]}).json()
        assert st == {"ok": True, "desktop_connected": False}
        assert c.get("/scan").status_code == 200 and c.get("/static/scanner.js").status_code == 200
