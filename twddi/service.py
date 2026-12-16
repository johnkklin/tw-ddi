"""DDI 查詢主流程：台灣藥品 → DrugBank → 結果翻譯回台灣藥品（替代藥標 *）。"""
from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import dataclass

import httpx

from . import mock_drugbank
from .barcode import BarcodeIndex
from .cache import TTLCache
from .config import Settings
from .drugbank import DrugBankClient, request_counter
from .medgemma import MedGemma
from .resolver import SURROGATE_BASIS_ZH, ResolvedIngredient, ResolvedInput, Resolver
from .textnorm import title
from .tw_drugs import TWDrugTable

SEV_ORDER = {"major": 0, "moderate": 1, "minor": 2}
SEV_ZH = {"major": "重大", "moderate": "中度", "minor": "輕微"}


def _dig(d: dict, *keys: str) -> str:
    for k in keys:
        if not isinstance(d, dict):
            return ""
        d = d.get(k)  # type: ignore[assignment]
    return d if isinstance(d, str) else ""


@dataclass
class Services:
    settings: Settings
    table: TWDrugTable
    cache: TTLCache
    db: DrugBankClient
    llm: MedGemma
    resolver: Resolver
    checker: "DDIChecker"
    barcodes: BarcodeIndex

    async def aclose(self) -> None:
        await self.db.aclose()
        await self.llm.aclose()


def build_services(s: Settings, db_transport: httpx.AsyncBaseTransport | None = None,
                   llm_transport: httpx.AsyncBaseTransport | None = None) -> Services:
    if s.drugbank_mock:
        db_transport = db_transport or mock_drugbank.transport()
        s.drugbank_api_key = s.drugbank_api_key or mock_drugbank.MOCK_API_KEY
    table = TWDrugTable.load(s.tw_drug_files)
    # 兩種快取期限都是 0（預設）時不建立 SQLite 檔，API 結果不落地
    cache = TTLCache(s.cache_path if s.persistent_cache else None)
    db = DrugBankClient(s, cache, transport=db_transport)
    llm = MedGemma(s, transport=llm_transport)
    resolver = Resolver(s, table, db, llm)
    return Services(s, table, cache, db, llm, resolver, DDIChecker(s, resolver, db, llm),
                    BarcodeIndex(table, s.barcode_file))


class DDIChecker:
    def __init__(self, s: Settings, resolver: Resolver, db: DrugBankClient, llm: MedGemma) -> None:
        self.s, self.resolver, self.db, self.llm = s, resolver, db, llm

    async def check(self, items: list[dict], translate: bool = False) -> dict:
        counter = {"n": 0}
        token = request_counter.set(counter)
        try:
            out = await self._check(items, translate)
        finally:
            request_counter.reset(token)
        out["drugbank_requests"] = counter["n"]
        return out

    async def _check(self, items: list[dict], translate: bool) -> dict:
        t0 = time.perf_counter()
        inputs: list[ResolvedInput] = list(await asyncio.gather(*(self.resolver.resolve_input(it) for it in items)))
        t_resolve = time.perf_counter() - t0

        occ: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for i, inp in enumerate(inputs):
            for j, ing in enumerate(inp.ingredients):
                if ing.drugbank_id:
                    occ[ing.drugbank_id].append((i, j))

        errors: list[str] = []
        raw: list[dict] = []
        if len(occ) >= 2:
            try:
                raw = await self.db.ddi(list(occ))
            except Exception as e:
                errors.append(f"DrugBank DDI 查詢失敗：{e}")

        rows, seen = [], set()
        for it in raw:
            a = _dig(it, "product_ingredient", "drugbank_id") or _dig(it, "subject_drug", "drugbank_id")
            b = _dig(it, "affected_product_ingredient", "drugbank_id") or _dig(it, "affected_drug", "drugbank_id")
            for ia, ja in occ.get(a, []):
                for ib, jb in occ.get(b, []):
                    if ia == ib:  # 同一複方內的成分彼此不列
                        continue
                    key = (frozenset([(ia, ja), (ib, jb)]), it.get("description"))
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append(self._row(it, inputs, (ia, ja), (ib, jb)))
        rows.sort(key=lambda r: (SEV_ORDER.get(r["severity"], 9), r["a"]["index"], r["b"]["index"]))

        if translate and self.llm.enabled and rows:
            zh = await self.llm.translate([r["description"] for r in rows])
            for r, z in zip(rows, zh):
                r["description_zh"] = z

        counts = defaultdict(int)
        for r in rows:
            counts[r["severity"]] += 1
        return {
            "inputs": [x.to_dict() for x in inputs],
            "interactions": rows,
            "counts": dict(counts),
            "warnings": self._warnings(inputs, occ),
            "footnotes": self._footnotes(inputs),
            "errors": errors,
            "source": "DrugBank" + ("（MOCK 示範資料）" if self.s.drugbank_mock else ""),
            "region": self.s.drugbank_region.upper(),
            "timing_ms": {"resolve": round(t_resolve * 1000), "total": round((time.perf_counter() - t0) * 1000)},
        }

    # ---------------------------------------------------------------- rows
    @staticmethod
    def _side(inputs: list[ResolvedInput], ij: tuple[int, int]) -> dict:
        inp = inputs[ij[0]]
        ing: ResolvedIngredient = inp.ingredients[ij[1]]
        star = ing.status == "surrogate"
        label = inp.label + (f"（{title(ing.inn)}）" if len(inp.ingredients) > 1 else "")
        return {
            "index": ij[0], "label": label + ("*" if star else ""), "tw_label": inp.label,
            "tw_short": inp.tw.short if inp.tw else inp.label,
            "ingredient": title(ing.inn), "drugbank_id": ing.drugbank_id, "drugbank_name": ing.drugbank_name,
            "surrogate": star, "atc": ing.atc,
            "surrogate_atc": ing.surrogate_atc if star else "",
            "surrogate_confidence": ing.surrogate_confidence if star else "",
        }

    def _row(self, it: dict, inputs: list[ResolvedInput], a_ij: tuple[int, int], b_ij: tuple[int, int]) -> dict:
        a, b = self._side(inputs, a_ij), self._side(inputs, b_ij)
        sev = str(it.get("severity") or "unknown").lower()
        desc = str(it.get("description") or "")
        return {
            "severity": sev,
            "severity_zh": SEV_ZH.get(sev, "未分級"),
            "a": a, "b": b,
            "marked": a["surrogate"] or b["surrogate"],
            "description": desc,
            "description_annotated": self._annotate(desc, [a, b]),
            "extended_description": it.get("extended_description") or "",
            "management": it.get("management") or "",
            "evidence_level": it.get("evidence_level") or "",
            "action": it.get("action") or "",
        }

    @staticmethod
    def _annotate(text: str, sides: list[dict]) -> str:
        """把 DrugBank 成分名後面加註台灣品名；替代藥加 * 並註明代替哪個成分。"""
        for s in sorted(sides, key=lambda x: -len(x["drugbank_name"] or "")):
            name = s["drugbank_name"]
            if not name:
                continue
            tag = (f"{name}*〔代替 {s['ingredient']}：{s['tw_short']}〕" if s["surrogate"]
                   else f"{name}〔{s['tw_short']}〕")
            text = re.sub(rf"(?<![\w〔]){re.escape(name)}(?![\w*〔])", lambda _m, t=tag: t, text, count=1,
                              flags=re.I)
        return text

    # ------------------------------------------------------- warnings etc.
    @staticmethod
    def _warnings(inputs: list[ResolvedInput], occ: dict[str, list[tuple[int, int]]]) -> list[str]:
        w: list[str] = []
        for i, inp in enumerate(inputs):  # 需要確認的自動對應放最前面
            if inp.confirm:
                w.append(f"請確認對應：第 {i + 1} 項「{inp.query}」→ {inp.label}（{inp.confirm_reason}）")
        for inp in inputs:
            w += inp.notes
            for ing in inp.ingredients:
                if ing.status == "unresolved":
                    w.append(f"「{inp.label}」成分 {title(ing.inn)}：{ing.note or '無法對應 DrugBank'}，未納入交互作用檢查")
        for dbid, places in occ.items():
            idxs = sorted({i for i, _ in places})
            if len(idxs) < 2:
                continue
            ings = [inputs[i].ingredients[j] for i, j in places]
            labels = "、".join(inputs[i].label for i in idxs)
            if any(x.status == "surrogate" for x in ings):
                w.append(f"{labels} 對應到同一個 DrugBank 藥物（{ings[0].drugbank_name}，含替代藥 *）："
                         f"可能為同類重複用藥，且兩者之間的交互作用無法由 DrugBank 評估")
            else:
                w.append(f"重複成分：{title(ings[0].inn)} 同時出現在 {labels}")
        by_atc5: dict[str, set[int]] = defaultdict(set)
        ing_by_atc5: dict[str, set[str]] = defaultdict(set)
        for i, inp in enumerate(inputs):
            for ing in inp.ingredients:
                if len(ing.atc) >= 5:
                    by_atc5[ing.atc[:5]].add(i)
                    ing_by_atc5[ing.atc[:5]].add(ing.inn)
        for atc5, idxs in by_atc5.items():
            if len(idxs) >= 2 and len(ing_by_atc5[atc5]) >= 2:
                w.append(f"同類藥物（ATC {atc5}）併用，請確認是否為治療需要：" + "、".join(inputs[i].label for i in sorted(idxs)))
        return w

    def _footnotes(self, inputs: list[ResolvedInput]) -> list[str]:
        out = []
        for inp in inputs:
            for ing in inp.ingredients:
                if ing.status == "surrogate":
                    out.append(
                        f"* {inp.label}：成分 {title(ing.inn)}（ATC {ing.atc or '未知'}）在 DrugBank "
                        f"{self.s.drugbank_region.upper()} 查無上市資料，改以 {title(ing.surrogate_inn)}"
                        f"（ATC {ing.surrogate_atc or '未知'}）代替查詢。"
                        f"替代依據：{SURROGATE_BASIS_ZH.get(ing.surrogate_basis, '未知')}，"
                        f"信心：{ing.surrogate_confidence or '低'}（{ing.surrogate_method}）。"
                        "此為推估結果，請以臨床判斷確認。"
                    )
        return out
