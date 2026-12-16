"""模擬 DrugBank（DRUGBANK_MOCK=1）：沒有金鑰時可展示/測試整條流程。

資料是為了展示流程而寫的「示範資料」，交互作用說明都標註 [MOCK]，不可作臨床判讀。
同時模擬 token 流程：/v1/tokens 需 API key，其餘端點需 Bearer token。
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import parse_qs

import httpx

MOCK_API_KEY = "mock-key"

# drugbank_id: (name, [US 產品名], ATC)
US_DRUGS = {
    "DB00381": ("Amlodipine", ["Norvasc"], "C08CA01"),
    "DB00641": ("Simvastatin", ["Zocor"], "C10AA01"),
    "DB01076": ("Atorvastatin", ["Lipitor"], "C10AA05"),
    "DB00758": ("Clopidogrel", ["Plavix"], "B01AC04"),
    "DB00338": ("Omeprazole", ["Prilosec"], "A02BC01"),
    "DB00682": ("Warfarin", ["Coumadin", "Jantoven"], "B01AA03"),
    "DB00331": ("Metformin", ["Glucophage"], "A10BA02"),
    "DB00945": ("Acetylsalicylic acid", ["Bayer Aspirin", "Aspirin Low Dose"], "B01AC06"),
    "DB00364": ("Sucralfate", ["Carafate"], "A02BX02"),
    "DB01233": ("Metoclopramide", ["Reglan"], "A03FA01"),
}
# 非美國上市（drug_names 搜不到，但 /v1/drugs/{id} 有資料）
NON_US = {
    "DB01184": ("Domperidone", "A03FA03"),
}

INTERACTIONS = [
    ("DB00381", "DB00641", "moderate", "increase_serum_concentration",
     "[MOCK] Amlodipine can increase the serum concentration of Simvastatin.",
     "[MOCK] 示範文字：限制 Simvastatin 劑量並監測肌肉症狀。"),
    ("DB00381", "DB01076", "minor", "increase_serum_concentration",
     "[MOCK] Amlodipine can increase the serum concentration of Atorvastatin.",
     "[MOCK] 示範文字：一般不需調整。"),
    ("DB00338", "DB00758", "major", "decrease_therapeutic_efficacy",
     "[MOCK] Omeprazole can decrease the therapeutic efficacy of Clopidogrel.",
     "[MOCK] 示範文字：考慮改用其他 PPI。"),
    ("DB00945", "DB00682", "major", "increase_bleeding",
     "[MOCK] The risk or severity of bleeding can be increased when Acetylsalicylic acid is combined with Warfarin.",
     "[MOCK] 示範文字：監測出血徵象與 INR。"),
    ("DB00364", "DB00682", "moderate", "decrease_absorption",
     "[MOCK] Sucralfate can cause a decrease in the absorption of Warfarin.",
     "[MOCK] 示範文字：間隔 2 小時以上服用。"),
    ("DB01233", "DB00945", "minor", "increase_absorption",
     "[MOCK] Metoclopramide can increase the absorption rate of Acetylsalicylic acid.",
     "[MOCK] 示範文字：臨床意義通常有限。"),
]


def _fake_jwt(ttl: int = 3600) -> str:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'none'})}.{b64({'exp': int(time.time()) + ttl, 'mock': True})}.sig"


_issued: set[str] = set()
stats = {"token_requests": 0, "api_requests": 0}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    auth = request.headers.get("authorization", "")
    if path.endswith("/tokens") and request.method == "POST":
        if auth != MOCK_API_KEY:
            return httpx.Response(401, json={"error": "Invalid API key"})
        stats["token_requests"] += 1
        tok = _fake_jwt()
        _issued.add(tok)
        return httpx.Response(201, json={"token": tok})

    stats["api_requests"] += 1
    if not (auth == MOCK_API_KEY or (auth.startswith("Bearer ") and auth[7:] in _issued)):
        return httpx.Response(401, json={"error": "Unauthorized"})

    qs = parse_qs(request.url.query.decode())
    if path.endswith("/drug_names"):
        q = (qs.get("q", [""])[0]).lower()
        products = []
        for dbid, (name, brands, _) in US_DRUGS.items():
            for b in brands:
                if q and (q in b.lower() or q in name.lower()):
                    products.append({"name": b, "ingredients": [{"drugbank_id": dbid, "name": name}]})
        return httpx.Response(200, json={"products": products})

    if "/drugs/" in path:
        dbid = path.rstrip("/").split("/")[-1]
        if dbid in US_DRUGS:
            name, _, atc = US_DRUGS[dbid]
        elif dbid in NON_US:
            name, atc = NON_US[dbid]
        else:
            return httpx.Response(404, json={"error": "Not found"})
        return httpx.Response(200, json={
            "drugbank_id": dbid, "name": name,
            "atc_codes": [{"code": atc, "levels": [{"code": atc[:5], "name": "level 4"}]}],
        })

    if path.endswith("/ddi"):
        if request.method == "POST":
            ids = set(json.loads(request.content or b"{}").get("drugbank_id", []))
        else:
            ids = set(",".join(qs.get("drugbank_id", [])).split(","))
        out = []
        for a, b, sev, action, desc, mgmt in INTERACTIONS:
            if a in ids and b in ids:
                out.append({
                    "product_ingredient": {"drugbank_id": a, "name": (US_DRUGS.get(a) or NON_US[a])[0]},
                    "affected_product_ingredient": {"drugbank_id": b, "name": (US_DRUGS.get(b) or NON_US[b])[0]},
                    "description": desc, "extended_description": "", "action": action,
                    "severity": sev, "evidence_level": "level_2", "management": mgmt,
                })
        return httpx.Response(200, json={"interactions": out, "total_results": len(out)})

    return httpx.Response(404, json={"error": f"mock: unknown path {path}"})


def transport() -> httpx.MockTransport:
    return httpx.MockTransport(handler)
