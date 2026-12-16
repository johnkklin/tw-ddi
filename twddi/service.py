"""DDI 查詢主流程：台灣藥品 → 交互作用資料來源（轉接頭）→ 結果翻譯回台灣藥品（替代藥標 *）。

這裡只處理統一格式（providers.base.Interaction），不認得任何一家資料來源的欄位名稱。
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import dataclass

import httpx

from .barcode import BarcodeIndex
from .cache import TTLCache
from .config import Settings
from .providers import DDIProvider, Interaction, build_provider, request_counter
from .medgemma import MedGemma
from .resolver import SURROGATE_BASIS_ZH, ResolvedIngredient, ResolvedInput, Resolver
from .textnorm import title
from .tw_drugs import TWDrugTable

SEV_ORDER = {"major": 0, "moderate": 1, "minor": 2}
SEV_ZH = {"major": "重大", "moderate": "中度", "minor": "輕微"}


@dataclass
class Services:
    settings: Settings
    table: TWDrugTable
    cache: TTLCache
    provider: DDIProvider
    llm: MedGemma
    resolver: Resolver
    checker: "DDIChecker"
    barcodes: BarcodeIndex

    async def aclose(self) -> None:
        await self.provider.aclose()
        await self.llm.aclose()


def build_services(s: Settings, db_transport: httpx.AsyncBaseTransport | None = None,
                   llm_transport: httpx.AsyncBaseTransport | None = None) -> Services:
    table = TWDrugTable.load(s.tw_drug_files)
    # 兩種快取期限都是 0（預設）時不建立 SQLite 檔，API 結果不落地
    cache = TTLCache(s.cache_path if s.persistent_cache else None)
    provider = build_provider(s, cache, transport=db_transport)  # DDI_PROVIDER 決定用哪個轉接頭
    llm = MedGemma(s, transport=llm_transport)
    resolver = Resolver(s, table, provider, llm)
    return Services(s, table, cache, provider, llm, resolver, DDIChecker(s, resolver, provider, llm),
                    BarcodeIndex(table, s.barcode_file))


class DDIChecker:
    def __init__(self, s: Settings, resolver: Resolver, provider: DDIProvider, llm: MedGemma) -> None:
        self.s, self.resolver, self.provider, self.llm = s, resolver, provider, llm

    async def check(self, items: list[dict], translate: bool = False) -> dict:
        counter = {"n": 0}
        token = request_counter.set(counter)
        try:
            out = await self._check(items, translate)
        finally:
            request_counter.reset(token)
        out["api_requests"] = counter["n"]
        return out

    async def _check(self, items: list[dict], translate: bool) -> dict:
        t0 = time.perf_counter()
        inputs: list[ResolvedInput] = list(await asyncio.gather(*(self.resolver.resolve_input(it) for it in items)))
        t_resolve = time.perf_counter() - t0

        occ: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for i, inp in enumerate(inputs):
            for j, ing in enumerate(inp.ingredients):
                if ing.ref_id:
                    occ[ing.ref_id].append((i, j))

        errors: list[str] = []
        raw: list[Interaction] = []
        if len(occ) >= 2:
            try:
                raw = await self.provider.interactions(list(occ))
            except Exception as e:
                errors.append(f"{self.provider.name} DDI 查詢失敗：{e}")

        rows, seen = [], set()
        for it in raw:
            for ia, ja in occ.get(it.a_id, []):
                for ib, jb in occ.get(it.b_id, []):
                    if ia == ib:  # 同一複方內的成分彼此不列
                        continue
                    key = (frozenset([(ia, ja), (ib, jb)]), it.description)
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
            "source": self.provider.name + ("（MOCK 示範資料）" if self.provider.mode == "mock" else ""),
            "region": self.provider.scope,
            "provider": self.provider.info(),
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
            "ingredient": title(ing.inn), "ref_id": ing.ref_id, "ref_name": ing.ref_name,
            "surrogate": star, "atc": ing.atc,
            "surrogate_atc": ing.surrogate_atc if star else "",
            "surrogate_confidence": ing.surrogate_confidence if star else "",
        }

    def _row(self, it: Interaction, inputs: list[ResolvedInput], a_ij: tuple[int, int], b_ij: tuple[int, int]) -> dict:
        a, b = self._side(inputs, a_ij), self._side(inputs, b_ij)
        return {
            "severity": it.severity,
            "severity_zh": SEV_ZH.get(it.severity, "未分級"),
            "severity_raw": it.severity_raw,
            "a": a, "b": b,
            "marked": a["surrogate"] or b["surrogate"],
            "description": it.description,
            "description_annotated": self._annotate(it.description, [a, b]),
            "extended_description": it.extended_description,
            "management": it.management,
            "evidence_level": it.evidence_level,
            "action": it.action,
        }

    @staticmethod
    def _annotate(text: str, sides: list[dict]) -> str:
        """把資料來源的成分名後面加註台灣品名；替代藥加 * 並註明代替哪個成分。"""
        for s in sorted(sides, key=lambda x: -len(x["ref_name"] or "")):
            name = s["ref_name"]
            if not name:
                continue
            tag = (f"{name}*〔代替 {s['ingredient']}：{s['tw_short']}〕" if s["surrogate"]
                   else f"{name}〔{s['tw_short']}〕")
            text = re.sub(rf"(?<![\w〔]){re.escape(name)}(?![\w*〔])", lambda _m, t=tag: t, text, count=1,
                              flags=re.I)
        return text

    # ------------------------------------------------------- warnings etc.
    def _warnings(self, inputs: list[ResolvedInput], occ: dict[str, list[tuple[int, int]]]) -> list[str]:
        src = self.provider.name
        w: list[str] = []
        for i, inp in enumerate(inputs):  # 需要確認的自動對應放最前面
            if inp.confirm:
                w.append(f"請確認對應：第 {i + 1} 項「{inp.query}」→ {inp.label}（{inp.confirm_reason}）")
        for inp in inputs:
            w += inp.notes
            for ing in inp.ingredients:
                if ing.status == "unresolved":
                    w.append(f"「{inp.label}」成分 {title(ing.inn)}：{ing.note or '無法對應 ' + src}，未納入交互作用檢查")
        for dbid, places in occ.items():
            idxs = sorted({i for i, _ in places})
            if len(idxs) < 2:
                continue
            ings = [inputs[i].ingredients[j] for i, j in places]
            labels = "、".join(inputs[i].label for i in idxs)
            if any(x.status == "surrogate" for x in ings):
                w.append(f"{labels} 對應到同一個 {src} 藥物（{ings[0].ref_name}，含替代藥 *）："
                         f"可能為同類重複用藥，且兩者之間的交互作用無法由 {src} 評估")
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
                        f"* {inp.label}：成分 {title(ing.inn)}（ATC {ing.atc or '未知'}）在 {self.provider.label} "
                        f"{self.provider.missing_phrase}，改以 {title(ing.surrogate_inn)}"
                        f"（ATC {ing.surrogate_atc or '未知'}）代替查詢。"
                        f"替代依據：{SURROGATE_BASIS_ZH.get(ing.surrogate_basis, '未知')}，"
                        f"信心：{ing.surrogate_confidence or '低'}（{ing.surrogate_method}）。"
                        "此為推估結果，請以臨床判斷確認。"
                    )
        return out
