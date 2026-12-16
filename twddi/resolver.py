"""台灣藥品 → DrugBank 對應（含非美國上市藥的替代藥邏輯）。

流程（每個成分）：
1. 以學名（含去鹽、INN/USAN 別名）在 DrugBank 設定區域（預設 us）搜尋 → 找到 = 直接查詢
2. 找不到時（可選）請 MedGemma 給美國慣用名再試一次
3. 仍找不到 = 視為未在美國上市 → 找替代藥（結果標 *）：
   a. data/surrogates.csv 人工對照表（臨床藥師審核過的優先）
   b. ATC 前五碼同組、且在美國上市者，依 ATC 編號排序取第一個（…01 通常為該類最早/原型藥）
      SURROGATE_STRATEGY=medgemma_pick 時改由 MedGemma 在「同組美國上市候選」中挑藥理最接近者
   c. 同組沒有候選時，請 MedGemma 建議同機轉藥，並經 DrugBank 驗證在美國上市、比對 ATC
"""
from __future__ import annotations

import asyncio
import csv
import dataclasses
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .drugbank import DrugBankClient
from .medgemma import MedGemma
from .textnorm import ATC7_RE, canonical, title
from .tw_drugs import TWDrug, TWDrugTable

log = logging.getLogger(__name__)


@dataclass
class ResolvedIngredient:
    inn: str
    atc: str = ""
    atc_source: str = ""
    status: str = "unresolved"  # direct | surrogate | unresolved
    drugbank_id: str = ""
    drugbank_name: str = ""
    matched_by: str = ""
    surrogate_inn: str = ""
    surrogate_atc: str = ""
    surrogate_method: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["display"] = title(self.inn)
        return d


@dataclass
class ResolvedInput:
    query: str
    label: str
    tw: TWDrug | None
    match_method: str
    match_score: float | None = None
    ingredients: list[ResolvedIngredient] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def has_surrogate(self) -> bool:
        return any(i.status == "surrogate" for i in self.ingredients)

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "label": self.label + ("*" if self.has_surrogate else ""),
            "tw": self.tw.to_dict() if self.tw else None,
            "match_method": self.match_method,
            "match_score": self.match_score,
            "ingredients": [i.to_dict() for i in self.ingredients],
            "notes": self.notes,
        }


def load_surrogates(path: Path) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    if not path.exists():
        return out
    lines = [ln for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    for r in csv.DictReader(lines):
        src, dst = canonical(r.get("ingredient") or ""), canonical(r.get("surrogate") or "")
        if src and dst:
            out[src] = (dst, (r.get("note") or "").strip())
    return out


class Resolver:
    def __init__(self, s: Settings, table: TWDrugTable, db: DrugBankClient, llm: MedGemma) -> None:
        self.s, self.table, self.db, self.llm = s, table, db, llm
        self.surrogates = load_surrogates(s.surrogate_file)
        self._memo: dict[str, tuple[float, ResolvedIngredient]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------- search
    async def search(self, q: str, limit: int = 12, use_ai: bool = False) -> list[dict]:
        out = []
        for d, score in self.table.search(q, limit):
            out.append({**d.to_dict(), "score": score, "ai": False})
        if use_ai and self.llm.enabled and (not out or out[0]["score"] < self.s.fuzzy_auto_accept):
            n = await self.llm.normalize_drug(q)
            names = n["generic_names"]
            if names:
                prods = self.table.by_ingredients(names)
                ai_items = [{**d.to_dict(), "score": None, "ai": True} for d in prods[:limit]]
                if not ai_items:  # 台灣藥品檔沒有 → 以學名直接查
                    ai_items = [{"id": None, "query": " + ".join(names), "label": f"{q} → {' + '.join(names)}",
                                 "ingredients": names, "atc": n["atc"], "score": None, "ai": True}]
                seen = {x["id"] for x in ai_items}
                out = ai_items + [x for x in out if x["id"] not in seen]
        return out[:limit]

    # ------------------------------------------------------------- inputs
    async def resolve_input(self, item: dict) -> ResolvedInput:
        q = str(item.get("query") or "").strip()
        tw = self.table.get(str(item["id"])) if item.get("id") else None
        method, score, notes = ("table" if tw else ""), None, []
        names: list[str] = []
        atc_hint = ""
        if not tw and q:
            res = self.table.search(q, 3)
            top = res[0] if res else None
            if top and top[1] >= self.s.fuzzy_auto_accept:
                tw, score, method = top[0], top[1], "table"
            else:
                if self.llm.enabled:
                    n = await self.llm.normalize_drug(q)
                    if n["generic_names"]:
                        prods = self.table.by_ingredients(n["generic_names"])
                        notes.append(f"MedGemma 判讀「{q}」為 {' + '.join(n['generic_names'])}")
                        if prods:
                            tw, method = prods[0], "medgemma+table"
                        else:
                            names, atc_hint, method = n["generic_names"], n["atc"], "medgemma"
                if not tw and not names and top and top[1] >= self.s.fuzzy_min_score:
                    tw, score, method = top[0], top[1], "table_fuzzy"
                    notes.append(f"「{q}」以模糊比對對應到 {top[0].label}（分數 {top[1]}），請確認")
                if not tw and not names:
                    c = canonical(q)
                    if c:
                        names, method = [c], "free_text"
        if tw:
            names = tw.ingredients or ([canonical(tw.name_en)] if tw.name_en else [])
            atc_hint = tw.atc if len(names) == 1 else ""
        label = tw.label if tw else q
        if not names:
            notes.append(f"找不到「{q}」，未納入檢查")
        ings = await asyncio.gather(*(self.resolve_ingredient(n, atc_hint if len(names) == 1 else "") for n in names))
        return ResolvedInput(query=q or (tw.label if tw else ""), label=label, tw=tw, match_method=method,
                             match_score=score, ingredients=list(ings), notes=notes)

    # -------------------------------------------------------- ingredients
    async def resolve_ingredient(self, inn: str, atc_hint: str = "") -> ResolvedIngredient:
        key = canonical(inn)
        hit = self._memo.get(key)
        if hit and time.time() - hit[0] < 3600:
            return dataclasses.replace(hit[1])
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:  # 同一成分同時只解析一次
            hit = self._memo.get(key)
            if hit and time.time() - hit[0] < 3600:
                return dataclasses.replace(hit[1])
            r = await self._resolve_ingredient(key, atc_hint)
            self._memo[key] = (time.time(), r)
            return dataclasses.replace(r)

    async def _resolve_ingredient(self, inn: str, atc_hint: str) -> ResolvedIngredient:
        r = ResolvedIngredient(inn=inn)
        atc = self.table.atc_for_ingredient(inn)
        r.atc, r.atc_source = (atc, "台灣藥品檔") if atc else (atc_hint, "台灣藥品檔" if atc_hint else "")
        try:
            found = await self.db.find_ingredient(inn)
            if not found and self.llm.enabled:
                n = await self.llm.normalize_drug(inn)
                for g in n["generic_names"]:
                    if canonical(g) != inn:
                        found = await self.db.find_ingredient(g)
                        if found:
                            r.note = f"MedGemma 名稱轉換：{inn} → {g}"
                            break
                if not r.atc and ATC7_RE.match(n["atc"] or ""):
                    r.atc, r.atc_source = n["atc"], "MedGemma 推測"
            if found:
                r.status, r.drugbank_id, r.drugbank_name, r.matched_by = (
                    "direct", found["drugbank_id"], found["name"], found["matched_by"])
                return r
            sub = await self.find_surrogate(inn, r.atc)
        except Exception as e:  # 單一成分失敗不影響其他藥
            log.exception("解析 %s 失敗", inn)
            r.note = f"查詢失敗：{e}"
            return r
        if sub:
            r.status = "surrogate"
            r.drugbank_id, r.drugbank_name = sub["drugbank_id"], sub["drugbank_name"]
            r.surrogate_inn, r.surrogate_atc, r.surrogate_method = sub["inn"], sub["atc"], sub["method"]
            r.note = sub.get("note", "")
        else:
            r.note = r.note or f"DrugBank（{self.s.drugbank_region.upper()}）查無此成分，且找不到替代藥" + (
                "" if r.atc else "（缺 ATC 碼）")
        return r

    async def find_surrogate(self, inn: str, atc: str) -> dict | None:
        inn = canonical(inn)
        # a. 人工對照表
        if inn in self.surrogates:
            dst, note = self.surrogates[inn]
            h = await self.db.find_ingredient(dst)
            if h:
                return {"inn": dst, "atc": self.table.atc_for_ingredient(dst), "drugbank_id": h["drugbank_id"],
                        "drugbank_name": h["name"], "method": "人工對照表（surrogates.csv）", "note": note}
            log.warning("surrogates.csv：%s → %s 在 DrugBank 查無", inn, dst)
        # b. ATC 前五碼同組
        if len(atc) >= 5:
            group = [(g, c) for g, c in self.table.atc5_group(atc) if g != inn][:12]
            hits = await asyncio.gather(*(self.db.find_ingredient(g) for g, _ in group), return_exceptions=True)
            us = [(g, c, h) for (g, c), h in zip(group, hits) if isinstance(h, dict) and h]
            if us:
                if self.s.surrogate_strategy == "medgemma_pick" and self.llm.enabled and len(us) > 1:
                    pick = await self.llm.pick_surrogate(inn, atc, [(g, c) for g, c, _ in us])
                    if pick:
                        for g, c, h in us:
                            if canonical(pick[0]) == g:
                                return {"inn": g, "atc": c, "drugbank_id": h["drugbank_id"], "drugbank_name": h["name"],
                                        "method": f"ATC 前五碼 {atc[:5]} 同組，MedGemma 依藥理挑選：{pick[1]}"}
                g, c, h = us[0]
                return {"inn": g, "atc": c, "drugbank_id": h["drugbank_id"], "drugbank_name": h["name"],
                        "method": f"ATC 前五碼 {atc[:5]} 同組中編號最小的美國上市藥（通常為該類原型藥）"}
        # c. MedGemma 建議 + DrugBank 驗證
        if self.llm.enabled:
            cands, reason = await self.llm.suggest_prototype(inn, atc)
            for c in cands:
                if canonical(c) == inn:
                    continue
                h = await self.db.find_ingredient(c)
                if not h:
                    continue
                catc = self.table.atc_for_ingredient(c)
                if not catc:
                    try:
                        codes = await self.db.atc_codes(h["drugbank_id"])
                        catc = codes[0] if codes else ""
                    except Exception:
                        catc = ""
                same = bool(atc and catc and catc[:5] == atc[:5])
                method = ("MedGemma 建議（ATC 前五碼相同）" if same
                          else "MedGemma 建議之藥理相近藥（ATC 前五碼不同或未知，請特別確認）")
                return {"inn": canonical(c), "atc": catc, "drugbank_id": h["drugbank_id"], "drugbank_name": h["name"],
                        "method": method + (f"：{reason}" if reason else "")}
        return None
