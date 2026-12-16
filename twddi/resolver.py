"""台灣藥品 → 交互作用資料來源（轉接頭）對應，含替代藥邏輯。

流程（每個成分）：
1. 以學名（含去鹽、INN/USAN 別名）在資料來源搜尋（DrugBank：設定區域，預設 us）→ 找到 = 直接查詢
2. 找不到時（可選）請 MedGemma 給美國慣用名再試一次
3. 仍找不到 = 資料來源沒收錄（DrugBank US：未在美國上市）→ 找替代藥（結果標 *）：
   a. data/surrogates.csv 人工對照表（臨床藥師審核過的優先）
   b. ATC 前五碼同組、且在美國上市者，依 ATC 編號排序取第一個（…01 通常為該類最早/原型藥）
      SURROGATE_STRATEGY=medgemma_pick 時改由 MedGemma 在「同組美國上市候選」中挑藥理最接近者
   c. 同組沒有候選時，請 MedGemma 建議同機轉藥，並經資料來源驗證有收錄、比對 ATC
   SURROGATE_ON_MISSING=0 時不找替代藥，直接標示未納入檢查。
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
from .providers import DDIProvider, IngredientHit
from .medgemma import MedGemma
from .textnorm import ATC7_RE, canonical, has_cjk, norm, title
from .tw_drugs import TWDrug, TWDrugTable

log = logging.getLogger(__name__)

# 輸入 → 台灣藥品的對應方式（顯示給使用者）
MATCH_ZH = {
    "id": "指定藥品",
    "code": "代碼完全相同",
    "prefix": "名稱開頭相符",
    "substring": "名稱部分相符",
    "fuzzy": "模糊比對",
    "medgemma": "MedGemma 判讀",
    "free_text": "藥品檔查無，以輸入文字直接查詢",
    "": "找不到",
}
# 替代藥依據 → 信心等級
SURROGATE_CONFIDENCE = {"manual": "高", "atc": "中", "atc_ai": "中低", "ai_same_atc": "中低", "ai": "低"}
SURROGATE_BASIS_ZH = {"manual": "人工對照", "atc": "ATC 同組規則", "atc_ai": "ATC 同組＋AI 挑選",
                      "ai_same_atc": "AI 建議（ATC 前五碼相同）", "ai": "AI 建議（ATC 不同組或未知）"}


@dataclass
class ResolvedIngredient:
    inn: str
    atc: str = ""
    atc_source: str = ""
    status: str = "unresolved"  # direct | surrogate | unresolved
    ref_id: str = ""  # 資料來源的 ID（DrugBank：DB00682）
    ref_name: str = ""  # 資料來源使用的名稱
    matched_by: str = ""
    surrogate_inn: str = ""
    surrogate_atc: str = ""
    surrogate_method: str = ""
    surrogate_basis: str = ""  # manual | atc | atc_ai | ai_same_atc | ai
    surrogate_confidence: str = ""  # 高 | 中 | 中低 | 低
    note: str = ""

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["display"] = title(self.inn)
        d["surrogate_basis_zh"] = SURROGATE_BASIS_ZH.get(self.surrogate_basis, "")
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
    match_kind: str = ""  # id | code | prefix | substring | fuzzy | medgemma | free_text
    confirm: bool = False  # 自動對應、未經使用者確認且可能對錯 → 結果頁要求確認
    confirm_reason: str = ""
    confirmed: bool = False  # 使用者已在介面確認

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
            "match_kind": self.match_kind,
            "match_zh": MATCH_ZH.get(self.match_kind, self.match_kind),
            "confirm": self.confirm,
            "confirm_reason": self.confirm_reason,
            "confirmed": self.confirmed,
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
    def __init__(self, s: Settings, table: TWDrugTable, provider: DDIProvider, llm: MedGemma) -> None:
        self.s, self.table, self.provider, self.llm = s, table, provider, llm
        self.surrogates = load_surrogates(s.surrogate_file)
        self._memo: dict[str, tuple[float, ResolvedIngredient]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------- search
    def assess(self, q: str, res: list[tuple[TWDrug, float, str]], idx: int = 0) -> tuple[bool, str]:
        """自動採用 res[idx] 時，是否需要使用者確認（可能對錯藥）與原因。"""
        if not res or idx >= len(res):
            return True, "藥品檔查無"
        d, score, kind = res[idx]
        if kind == "code":
            return False, ""
        reasons = []
        if idx > 0:
            reasons.append("不是搜尋第一順位")
        if kind == "fuzzy":
            reasons.append(f"模糊比對 {score:g} 分，可能是名稱相近的其他藥")
        qn = norm(q)
        if kind in ("prefix", "substring") and len(qn) < (2 if has_cjk(qn) else 4):
            reasons.append("輸入太短")
        # 同一分數層級（例如都是名稱開頭相符）卻是不同成分 → 輸入有歧義（如 "Lip" → Lipitor / Lipanthyl）
        mine = tuple(d.ingredients)
        others = {tuple(x.ingredients) for j, (x, sc, _) in enumerate(res)
                  if j != idx and sc >= max(score - 1, self.s.fuzzy_auto_accept)} - {mine}
        if others:
            reasons.append(f"另有 {len(others)} 種不同成分的相近品項")
        return bool(reasons), "、".join(reasons)

    async def search(self, q: str, limit: int = 12, use_ai: bool = False) -> list[dict]:
        out = []
        res = self.table.search_detailed(q, max(limit, 5))
        for k, (d, score, kind) in enumerate(res[:limit]):
            item = {**d.to_dict(), "score": score, "match": kind, "ai": False}
            if k == 0:  # 批次加入時會自動採用第一名，先告訴介面要不要請使用者確認
                item["confirm"], item["confirm_reason"] = self.assess(q, res, 0)
            out.append(item)
        if use_ai and self.llm.enabled and (not out or out[0]["score"] < self.s.fuzzy_auto_accept):
            n = await self.llm.normalize_drug(q)
            names = n["generic_names"]
            if names:
                prods = self.table.by_ingredients(names)
                why = "MedGemma 判讀，請確認"
                ai_items = [{**d.to_dict(), "score": None, "match": "medgemma", "ai": True,
                             "confirm": True, "confirm_reason": why} for d in prods[:limit]]
                if not ai_items:  # 台灣藥品檔沒有 → 以學名直接查
                    ai_items = [{"id": None, "query": " + ".join(names), "label": f"{q} → {' + '.join(names)}",
                                 "ingredients": names, "atc": n["atc"], "score": None, "match": "medgemma",
                                 "ai": True, "confirm": True, "confirm_reason": why}]
                seen = {x["id"] for x in ai_items}
                out = ai_items + [x for x in out if x["id"] not in seen]
        return out[:limit]

    # ------------------------------------------------------------- inputs
    async def resolve_input(self, item: dict) -> ResolvedInput:
        q = str(item.get("query") or "").strip()
        tw = self.table.get(str(item["id"])) if item.get("id") else None
        method, score, notes = ("table" if tw else ""), None, []
        kind, confirm, why = ("id" if tw else ""), False, ""
        names: list[str] = []
        atc_hint = ""
        if tw and q:
            # 介面自動對應（批次貼上、條碼品名比對）的品項：帶原始輸入，依同一套規則評估是否要確認
            res = self.table.search_detailed(q, 5)
            idx = next((k for k, r in enumerate(res) if r[0].id == tw.id), None)
            if idx is None:
                kind, confirm, why = "id", True, "輸入文字與所選藥品不相符"
            else:
                score, kind = res[idx][1], res[idx][2]
                confirm, why = self.assess(q, res, idx)
        elif not tw and q:
            res = self.table.search_detailed(q, 5)
            top = res[0] if res else None
            if top and top[1] >= self.s.fuzzy_auto_accept:
                tw, score, kind = top[0], top[1], top[2]
                method = "table" if kind != "fuzzy" else "table_fuzzy"
                confirm, why = self.assess(q, res, 0)
            else:
                if self.llm.enabled:
                    n = await self.llm.normalize_drug(q)
                    if n["generic_names"]:
                        prods = self.table.by_ingredients(n["generic_names"])
                        notes.append(f"MedGemma 判讀「{q}」為 {' + '.join(n['generic_names'])}")
                        kind, confirm, why = "medgemma", True, "由 MedGemma 判讀"
                        if prods:
                            tw, method = prods[0], "medgemma+table"
                        else:
                            names, atc_hint, method = n["generic_names"], n["atc"], "medgemma"
                if not tw and not names and top and top[1] >= self.s.fuzzy_min_score:
                    tw, score, kind, method = top[0], top[1], top[2], "table_fuzzy"
                    confirm, why = True, f"{MATCH_ZH.get(top[2], top[2])} {top[1]:g} 分，未達自動採用門檻"
                if not tw and not names:
                    c = canonical(q)
                    if c:
                        names, method, kind = [c], "free_text", "free_text"
                        confirm, why = True, "藥品檔查無，以輸入文字直接當成分名查詢"
        confirmed = bool(item.get("confirmed")) and confirm
        if confirmed:
            confirm = False
        if tw:
            names = tw.ingredients or ([canonical(tw.name_en)] if tw.name_en else [])
            atc_hint = tw.atc if len(names) == 1 else ""
        label = tw.label if tw else q
        if not names:
            notes.append(f"找不到「{q}」，未納入檢查")
        ings = await asyncio.gather(*(self.resolve_ingredient(n, atc_hint if len(names) == 1 else "") for n in names))
        return ResolvedInput(query=q or (tw.label if tw else ""), label=label, tw=tw, match_method=method,
                             match_score=score, ingredients=list(ings), notes=notes, match_kind=kind,
                             confirm=confirm and any(i.status != "unresolved" for i in ings),  # 查無的另有警示
                             confirm_reason=why, confirmed=confirmed)

    # -------------------------------------------------------- ingredients
    async def resolve_ingredient(self, inn: str, atc_hint: str = "") -> ResolvedIngredient:
        key = canonical(inn)
        ttl = self.s.memo_seconds
        hit = self._memo.get(key)
        if hit and time.time() - hit[0] < ttl:
            return dataclasses.replace(hit[1])
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:  # 同一成分同時只解析一次
            hit = self._memo.get(key)
            if hit and time.time() - hit[0] < ttl:
                return dataclasses.replace(hit[1])
            r = await self._resolve_ingredient(key, atc_hint)
            if ttl > 0 and not r.note.startswith("查詢失敗"):
                self._memo[key] = (time.time(), r)
            return dataclasses.replace(r)

    async def _resolve_ingredient(self, inn: str, atc_hint: str) -> ResolvedIngredient:
        r = ResolvedIngredient(inn=inn)
        atc = self.table.atc_for_ingredient(inn)
        r.atc, r.atc_source = (atc, "台灣藥品檔") if atc else (atc_hint, "台灣藥品檔" if atc_hint else "")
        try:
            found = await self.provider.find_ingredient(inn)
            if not found and self.llm.enabled:
                n = await self.llm.normalize_drug(inn)
                for g in n["generic_names"]:
                    if canonical(g) != inn:
                        found = await self.provider.find_ingredient(g)
                        if found:
                            r.note = f"MedGemma 名稱轉換：{inn} → {g}"
                            break
                if not r.atc and ATC7_RE.match(n["atc"] or ""):
                    r.atc, r.atc_source = n["atc"], "MedGemma 推測"
            if found:
                r.status, r.ref_id, r.ref_name, r.matched_by = "direct", found.id, found.name, found.matched_by
                return r
            sub = await self.find_surrogate(inn, r.atc) if self.s.surrogate_on_missing else None
        except Exception as e:  # 單一成分失敗不影響其他藥
            log.exception("解析 %s 失敗", inn)
            r.note = f"查詢失敗：{e}"
            return r
        if sub:
            r.status = "surrogate"
            r.ref_id, r.ref_name = sub["ref_id"], sub["ref_name"]
            r.surrogate_inn, r.surrogate_atc, r.surrogate_method = sub["inn"], sub["atc"], sub["method"]
            r.surrogate_basis = sub["basis"]
            r.surrogate_confidence = SURROGATE_CONFIDENCE.get(sub["basis"], "低")
            r.note = sub.get("note", "")
        else:
            pv = self.provider
            where = f"{pv.name}（{pv.scope}）" if pv.scope else pv.name
            if not self.s.surrogate_on_missing:
                r.note = r.note or f"{where}查無此成分（未啟用替代藥：SURROGATE_ON_MISSING=0）"
            else:
                r.note = r.note or f"{where}查無此成分，且找不到替代藥" + ("" if r.atc else "（缺 ATC 碼）")
        return r

    async def find_surrogate(self, inn: str, atc: str) -> dict | None:
        inn = canonical(inn)
        # a. 人工對照表
        if inn in self.surrogates:
            dst, note = self.surrogates[inn]
            h = await self.provider.find_ingredient(dst)
            if h:
                return {"inn": dst, "atc": self.table.atc_for_ingredient(dst), "ref_id": h.id,
                        "ref_name": h.name, "method": "人工對照表（surrogates.csv）", "note": note,
                        "basis": "manual"}
            log.warning("surrogates.csv：%s → %s 在 %s 查無", inn, dst, self.provider.label)
        # b. ATC 前五碼同組
        if len(atc) >= 5:
            group = [(g, c) for g, c in self.table.atc5_group(atc) if g != inn][:12]
            hits = await asyncio.gather(*(self.provider.find_ingredient(g) for g, _ in group), return_exceptions=True)
            us = [(g, c, h) for (g, c), h in zip(group, hits) if isinstance(h, IngredientHit)]
            if us:
                if self.s.surrogate_strategy == "medgemma_pick" and self.llm.enabled and len(us) > 1:
                    pv = self.provider
                    pick = await self.llm.pick_surrogate(inn, atc, [(g, c) for g, c, _ in us],
                                                         missing=pv.missing_en, coverage=pv.coverage_en)
                    if pick:
                        for g, c, h in us:
                            if canonical(pick[0]) == g:
                                return {"inn": g, "atc": c, "ref_id": h.id, "ref_name": h.name,
                                        "method": f"ATC 前五碼 {atc[:5]} 同組，MedGemma 依藥理挑選：{pick[1]}",
                                        "basis": "atc_ai"}
                g, c, h = us[0]
                return {"inn": g, "atc": c, "ref_id": h.id, "ref_name": h.name,
                        "method": f"ATC 前五碼 {atc[:5]} 同組中編號最小的{self.provider.coverage_phrase}（通常為該類原型藥）",
                        "basis": "atc"}
        # c. MedGemma 建議 + 資料來源驗證
        if self.llm.enabled:
            cands, reason = await self.llm.suggest_prototype(inn, atc, missing=self.provider.missing_en,
                                                             coverage=self.provider.coverage_en)
            for c in cands:
                if canonical(c) == inn:
                    continue
                h = await self.provider.find_ingredient(c)
                if not h:
                    continue
                catc = self.table.atc_for_ingredient(c)
                if not catc:
                    try:
                        codes = await self.provider.atc_codes(h.id)
                        catc = codes[0] if codes else ""
                    except Exception:
                        catc = ""
                same = bool(atc and catc and catc[:5] == atc[:5])
                method = ("MedGemma 建議（ATC 前五碼相同）" if same
                          else "MedGemma 建議之藥理相近藥（ATC 前五碼不同或未知，請特別確認）")
                return {"inn": canonical(c), "atc": catc, "ref_id": h.id, "ref_name": h.name,
                        "method": method + (f"：{reason}" if reason else ""), "basis": "ai_same_atc" if same else "ai"}
        return None
