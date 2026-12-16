"""DrugBank 轉接頭（DDI_PROVIDER=drugbank，預設）。DrugBank 專屬的端點與欄位都集中在這個檔案。

合規重點
- API key 只放在伺服器環境變數；預設 DRUGBANK_AUTH_MODE=token：
  只在 POST /v1/tokens 時使用 API key 換取短效 token，其餘所有 API 呼叫一律用
  "Authorization: Bearer <token>"；token 到期前自動換發，遇 401 自動重換一次。
- 只送出藥品名稱/DrugBank ID，不送任何病人識別資料。
- 遵守 429 Retry-After；同時連線數有上限。
- 預設不把 API 結果寫入磁碟（CACHE_LOOKUP_SECONDS=0）；DrugBank 條款限制以 API 結果建立資料庫，
  要開快取前請先確認授權範圍。

名稱搜尋端點預設 auto：依序試 /v1/product_concepts、/v1/drug_names（region 以 query 參數傳），
再試路徑式 /v1/{region}/…，用第一個回 200 的，並記住（--selfcheck 會顯示選到哪一個）。
各端點路徑皆可由 .env 覆寫（DRUGBANK_*_PATH），若官方文件與預設不同，改設定即可，不必改程式。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections import Counter
from typing import Any

import httpx
from rapidfuzz import fuzz

from ..cache import TTLCache
from ..config import Settings
from ..textnorm import ATC7_RE, canonical, name_variants, norm
from .base import (DDIProvider, IngredientHit, Interaction, ProviderError, count_request, normalize_severity,
                   parse_severity_map)

log = logging.getLogger(__name__)

REGION_ZH = {"us": "美國", "ca": "加拿大", "eu": "歐盟", "au": "澳洲", "jp": "日本"}


class DrugBankError(ProviderError):
    pass


# 名稱搜尋端點候選（DRUGBANK_NAME_SEARCH_PATH=auto 時依序嘗試）
NAME_SEARCH_CANDIDATES = (
    "/v1/product_concepts",
    "/v1/drug_names",
    "/v1/{region}/product_concepts",
    "/v1/{region}/drug_names",
)


def _jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if exp else None
    except Exception:
        return None


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        m = re.search(r"<([^>]+)>\s*;\s*rel=\"?next\"?", part)
        if m:
            return m.group(1)
    return None


def _dig(d: Any, *keys: str) -> str:
    for k in keys:
        if not isinstance(d, dict):
            return ""
        d = d.get(k)
    return d if isinstance(d, str) else ""


def _as_list(data: Any, keys: tuple[str, ...]) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []


class TokenManager:
    """以 API key 換短效 token，並在記憶體內重用到快到期為止。"""

    def __init__(self, s: Settings) -> None:
        self.s = s
        self._token: str | None = None
        self._exp = 0.0
        self._issued = 0.0
        self._lock = asyncio.Lock()

    def _valid(self) -> bool:
        # 到期前換發：一般提前 120 秒；token 壽命很短時改為提前壽命的 10%
        margin = min(120.0, 0.1 * max(self._exp - self._issued, 0.0))
        return bool(self._token) and time.time() < self._exp - margin

    def invalidate(self) -> None:
        self._token = None

    @property
    def expires_at(self) -> float:
        return self._exp if self._token else 0.0

    async def get(self, http: httpx.AsyncClient) -> str:
        if self._valid():
            return self._token  # type: ignore[return-value]
        async with self._lock:
            if self._valid():
                return self._token  # type: ignore[return-value]
            body: dict[str, Any] = {}
            ttl = self.s.drugbank_token_ttl
            if ttl:
                body["ttl"] = int(ttl) if ttl.isdigit() else ttl
            r = await http.post(
                self.s.drugbank_base_url + self.s.drugbank_token_path,
                headers={
                    "Authorization": self.s.drugbank_api_key,
                    "Content-Type": "application/json",
                    "Cache-Control": "no-cache",
                },
                json=body,
            )
            if r.status_code >= 400:
                raise DrugBankError(f"取得 DrugBank token 失敗：HTTP {r.status_code} {r.text[:300]}")
            data = r.json()
            tok = data.get("token") or data.get("access_token") if isinstance(data, dict) else None
            if not tok:
                raise DrugBankError(f"token 回應格式無法辨識：{str(data)[:300]}")
            exp = _jwt_exp(tok)
            if not exp and isinstance(data, dict) and data.get("expires_in"):
                exp = time.time() + float(data["expires_in"])
            self._token = tok
            self._issued = time.time()
            self._exp = exp or self._issued + self.s.drugbank_token_reuse_seconds
            log.info("DrugBank token 已換發，%d 秒後到期", int(self._exp - time.time()))
            return tok


class DrugBankProvider(DDIProvider):
    key = "drugbank"
    name = "DrugBank"
    remote = True
    missing_phrase = "查無上市資料"

    def __init__(self, s: Settings, cache: TTLCache, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = s
        self.cache = cache
        self.severity_map = parse_severity_map(s.ddi_severity_map)
        self.tokens = TokenManager(s)
        self._sem = asyncio.Semaphore(max(1, s.drugbank_max_concurrency))
        self._http = httpx.AsyncClient(timeout=s.drugbank_timeout, transport=transport, follow_redirects=True)
        p = s.drugbank_name_search_path.strip()
        self.name_path: str | None = None if p.lower() in ("", "auto") else p
        self._discover_lock = asyncio.Lock()
        if not s.drugbank_api_key:
            log.warning("未設定 DRUGBANK_API_KEY")

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------ 顯示用
    @property
    def scope(self) -> str:
        return self.s.drugbank_region.upper()

    @property
    def coverage_phrase(self) -> str:  # type: ignore[override]
        r = self.s.drugbank_region.lower()
        return f"{REGION_ZH.get(r, r.upper())}上市藥"

    @property
    def mode(self) -> str:
        return "mock" if self.s.drugbank_mock else self.s.drugbank_auth_mode

    @property
    def missing_en(self) -> str:  # type: ignore[override]
        return f"is not marketed in the {self.scope}"

    @property
    def coverage_en(self) -> str:  # type: ignore[override]
        return f"{self.scope}-marketed"

    # ---------------------------------------------------------------- core
    async def _auth_header(self) -> str:
        if self.s.drugbank_auth_mode == "key":
            return self.s.drugbank_api_key
        return f"Bearer {await self.tokens.get(self._http)}"

    async def _request(
        self, method: str, path: str, params: dict | None = None, json_body: Any = None
    ) -> tuple[int, Any, httpx.Headers]:
        url = path if path.startswith("http") else self.s.drugbank_base_url + path
        last = ""
        for attempt in range(4):
            headers = {"Accept": "application/json", "Authorization": await self._auth_header()}
            count_request()
            async with self._sem:
                try:
                    r = await self._http.request(method, url, params=params, json=json_body, headers=headers)
                except httpx.HTTPError as e:
                    last = f"{type(e).__name__}: {e}"
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
            if r.status_code == 401 and self.s.drugbank_auth_mode == "token" and attempt == 0:
                self.tokens.invalidate()  # token 過期/失效 → 重換一次
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                try:
                    wait = float(r.headers.get("Retry-After", "") or 1 + attempt)
                except ValueError:
                    wait = 1 + attempt
                await asyncio.sleep(min(wait, 10))
                continue
            try:
                data = r.json() if r.content else None
            except ValueError:
                data = r.text
            return r.status_code, data, r.headers
        raise DrugBankError(f"DrugBank 請求失敗（{method} {url}）：{last}")

    # ------------------------------------------------------------- lookups
    def _name_request(self, template: str, q: str) -> tuple[str, dict[str, Any]]:
        params: dict[str, Any] = {"q": q}
        if "{region}" in template:
            path = template.format(region=self.s.drugbank_region)
        else:
            path = template
            if self.s.drugbank_region:
                params["region"] = self.s.drugbank_region
        if self.s.drugbank_name_fuzzy:
            params["fuzzy"] = "true"
        return path, params

    async def _discover_name_path(self, q: str) -> Any:
        tried: list[str] = []
        for cand in NAME_SEARCH_CANDIDATES:
            path, params = self._name_request(cand, q)
            status, data, _ = await self._request("GET", path, params=params)
            if status < 300:
                self.name_path = cand
                log.info("DrugBank 名稱搜尋端點：%s（自動偵測）", cand)
                return data
            if status == 401:
                raise DrugBankError(f"名稱搜尋 HTTP 401：金鑰或 token 無效（{path}）")
            # 404/405/400/403（不存在、方法不符、參數不符、方案未含此端點）→ 試下一個
            tried.append(f"{path} → HTTP {status}")
        raise DrugBankError("找不到可用的名稱搜尋端點（" + "；".join(tried) +
                            "）。請對照官方文件設定 DRUGBANK_NAME_SEARCH_PATH")

    async def search_names(self, q: str) -> Any:
        if self.name_path is None:
            async with self._discover_lock:
                if self.name_path is None:
                    return await self._discover_name_path(q)
        path, params = self._name_request(self.name_path, q)
        status, data, _ = await self._request("GET", path, params=params)
        if status >= 400:
            raise DrugBankError(f"名稱搜尋失敗 HTTP {status}（{path}；請確認 DRUGBANK_NAME_SEARCH_PATH）：{str(data)[:200]}")
        return data

    async def find_ingredient(self, name: str) -> IngredientHit | None:
        """在 DrugBank（設定的區域，預設 us）找成分。找到代表該區域有上市產品；找不到回 None。"""
        hit = await self._find_ingredient(name)
        return IngredientHit(**hit) if hit else None

    async def _find_ingredient(self, name: str) -> dict | None:
        ck = f"ing2:{self.s.drugbank_region}:{canonical(name)}"
        cached = self.cache.get(ck)
        if cached is not None:
            return cached or None
        result: dict | None = None
        for variant in name_variants(name):
            data = await self.search_names(variant)
            result = self._match_ingredient(variant, data)
            if result:
                break
        self.cache.set(ck, result or {}, self.s.cache_lookup_seconds)
        return result

    @staticmethod
    def _match_ingredient(q: str, data: Any) -> dict | None:
        products = _as_list(data, ("products", "product_concepts", "results", "drug_names", "drugs", "data"))
        qc = canonical(q)
        cands: list[tuple[dict, dict]] = []  # (product, ingredient)
        for p in products:
            if not isinstance(p, dict):
                continue
            ings = p.get("ingredients") or []
            if not ings and p.get("drugbank_id"):
                ings = [p]
            for ing in ings:
                if isinstance(ing, dict) and ing.get("drugbank_id") and ing.get("name"):
                    cands.append((p, ing))
        # 1) 成分名完全相同（去鹽後）
        for _, ing in cands:
            if canonical(ing["name"]) == qc:
                return {"id": ing["drugbank_id"], "name": ing["name"], "matched_by": "exact", "query": q}
        # 2) 高度相似（拼字差異）
        best = max(cands, key=lambda c: fuzz.ratio(canonical(c[1]["name"]), qc), default=None)
        if best and fuzz.ratio(canonical(best[1]["name"]), qc) >= 93:
            ing = best[1]
            return {"id": ing["drugbank_id"], "name": ing["name"], "matched_by": "similar", "query": q}
        # 3) 同義名/品牌名：單方產品名稱含查詢字，且成分一致
        word = re.compile(rf"\b{re.escape(norm(q))}\b")
        votes: Counter = Counter()
        names: dict[str, str] = {}
        for p, ing in cands:
            if len(p.get("ingredients") or [ing]) == 1 and word.search(norm(str(p.get("name", "")))):
                votes[ing["drugbank_id"]] += 1
                names[ing["drugbank_id"]] = ing["name"]
        if votes:
            dbid, n = votes.most_common(1)[0]
            if n >= 1 and n >= 0.6 * sum(votes.values()):
                return {"id": dbid, "name": names[dbid], "matched_by": "synonym", "query": q}
        return None

    async def drug_detail(self, dbid: str) -> dict | None:
        ck = f"drug:{dbid}"
        cached = self.cache.get(ck)
        if cached is not None:
            return cached or None
        status, data, _ = await self._request("GET", self.s.drugbank_drug_path.format(id=dbid))
        if status == 404:
            self.cache.set(ck, {}, self.s.cache_lookup_seconds)
            return None
        if status >= 400:
            raise DrugBankError(f"取得藥物 {dbid} 失敗 HTTP {status}")
        self.cache.set(ck, data, self.s.cache_lookup_seconds)
        return data

    async def atc_codes(self, ref_id: str) -> list[str]:
        data = await self.drug_detail(ref_id)
        found: list[str] = []

        def walk(x: Any, in_atc: bool) -> None:
            if isinstance(x, dict):
                for k, v in x.items():
                    walk(v, in_atc or "atc" in str(k).lower())
            elif isinstance(x, list):
                for v in x:
                    walk(v, in_atc)
            elif isinstance(x, str) and in_atc and ATC7_RE.match(x) and x not in found:
                found.append(x)

        walk(data, False)
        return found

    # ----------------------------------------------------------------- DDI
    async def interactions(self, ids: list[str]) -> list[Interaction]:
        return [self._to_interaction(it) for it in await self.ddi(ids)]

    def _to_interaction(self, it: dict) -> Interaction:
        """DrugBank 回傳欄位 → 統一格式。"""
        raw_sev = str(it.get("severity") or "")
        return Interaction(
            a_id=_dig(it, "product_ingredient", "drugbank_id") or _dig(it, "subject_drug", "drugbank_id"),
            b_id=_dig(it, "affected_product_ingredient", "drugbank_id") or _dig(it, "affected_drug", "drugbank_id"),
            severity=normalize_severity(raw_sev or "unknown", self.severity_map),
            severity_raw=raw_sev,
            description=str(it.get("description") or ""),
            extended_description=str(it.get("extended_description") or ""),
            management=str(it.get("management") or ""),
            evidence_level=str(it.get("evidence_level") or ""),
            action=str(it.get("action") or ""),
        )

    async def ddi(self, dbids: list[str]) -> list[dict]:
        """DrugBank 原始回傳（interactions 清單）。"""
        ids = sorted(set(i for i in dbids if i))
        if len(ids) < 2:
            return []
        ck = "ddi:" + ",".join(ids)
        cached = self.cache.get(ck)
        if cached is not None:
            return cached
        path = self.s.drugbank_ddi_path.format(region=self.s.drugbank_region)
        if self.s.drugbank_ddi_method == "POST":
            status, data, headers = await self._request("POST", path, json_body={"drugbank_id": ids})
        else:
            params: dict[str, Any] = {"drugbank_id": ",".join(ids)}
            if self.s.drugbank_ddi_page_size:
                params["per_page"] = self.s.drugbank_ddi_page_size
            status, data, headers = await self._request("GET", path, params=params)
        if status >= 400:
            raise DrugBankError(f"DDI 查詢失敗 HTTP {status}：{str(data)[:300]}")
        items = list(_as_list(data, ("interactions", "results", "data")))
        nxt, pages = _next_link(headers.get("link")), 1
        while nxt and pages < 20:
            status, data, headers = await self._request("GET", nxt)
            if status >= 400:
                break
            items += _as_list(data, ("interactions", "results", "data"))
            nxt, pages = _next_link(headers.get("link")), pages + 1
        self.cache.set(ck, items, self.s.cache_ddi_seconds)
        return items

    # ----------------------------------------------------------- selfcheck
    async def selfcheck(self) -> dict:
        out: dict[str, Any] = {"provider": self.key, "auth_mode": self.s.drugbank_auth_mode,
                               "base_url": self.s.drugbank_base_url}
        if self.s.drugbank_auth_mode == "token":
            self.tokens.invalidate()
            await self.tokens.get(self._http)
            out["token"] = f"OK，{int(self.tokens.expires_at - time.time())} 秒後到期"
        data = await self.search_names("simvastatin")
        path, params = self._name_request(self.name_path or "", "simvastatin")
        out["name_search"] = {
            "endpoint": path, "params": params,
            "auto_detected": self.s.drugbank_name_search_path.lower() in ("", "auto"),
            "sample": json.dumps(data, ensure_ascii=False)[:600],
        }
        a = await self.find_ingredient("simvastatin")
        b = await self.find_ingredient("amlodipine")
        out["simvastatin"], out["amlodipine"] = (a.to_dict() if a else None), (b.to_dict() if b else None)
        if self.s.drugbank_region.lower() == "us":
            # domperidone 未在美國上市：若仍搜得到，代表區域過濾沒有生效，「非美國上市 → 替代藥」判斷會失準
            d = await self.find_ingredient("domperidone")
            out["region_check"] = ("OK（domperidone 在 US 查無，區域過濾有效）" if not d else
                                   "警告：domperidone 在 US 搜得到，區域過濾可能沒有生效，請確認 region 參數或改用路徑式端點")
        if a and b:
            items = await self.ddi([a.id, b.id])
            out["ddi_count"] = len(items)
            out["ddi_sample"] = json.dumps(items[:1], ensure_ascii=False)[:1500]
        return out


DrugBankClient = DrugBankProvider  # 舊名稱相容
