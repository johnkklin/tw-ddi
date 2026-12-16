"""台灣藥品檔：載入（健保用藥品項 / TFDA 許可證 / 院內藥檔）＋ 本地模糊搜尋。

欄位名稱以別名對應，CSV（UTF-8 / Big5 / CP950）與 XLSX 都可讀。
本地搜尋全部在記憶體內完成，數萬筆約數毫秒，不需呼叫任何外部服務。
"""
from __future__ import annotations

import csv
import io
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz, process

from .barcode import extract_gtins
from .textnorm import canonical, has_cjk, norm, norm_atc, split_ingredients

log = logging.getLogger(__name__)

COLUMN_ALIASES: dict[str, list[str]] = {
    "code": ["code", "藥品代號", "藥品代碼", "健保代碼", "健保碼", "健保藥品代碼", "許可證字號", "院內碼", "藥碼", "醫令碼"],
    "name_zh": ["name_zh", "中文品名", "藥品中文名稱", "中文名稱", "中文名", "中文商品名"],
    "name_en": ["name_en", "英文品名", "藥品英文名稱", "英文名稱", "英文名", "商品名", "brand", "brandname"],
    "ingredients": ["ingredients", "主成分略述", "成份", "成分", "成分名稱", "藥品成分", "學名", "generic", "genericname", "inn"],
    "atc": ["atc", "atccode", "atc代碼", "atc碼", "atc分類", "atc_code"],
    "form": ["form", "劑型"],
    "strength": ["strength", "規格", "規格量", "含量"],
    "cancel": ["註銷狀態"],
    "barcode": ["barcode", "barcodes", "gtin", "ean", "條碼", "國際條碼", "商品條碼", "包裝與國際條碼", "藥品條碼"],
}


def _hkey(h: str) -> str:
    return re.sub(r"[\s_\-]", "", (h or "").strip().lower().lstrip("\ufeff"))


@dataclass
class TWDrug:
    id: str
    code: str
    name_zh: str
    name_en: str
    ingredients: list[str]  # canonical（去鹽、小寫）
    ingredients_raw: str
    atc: str
    form: str = ""
    strength: str = ""
    source: str = ""
    gtins: list[str] = field(default_factory=list)
    key_lat: str = field(default="", repr=False)
    key_en: str = field(default="", repr=False)
    key_zh: str = field(default="", repr=False)

    @property
    def short(self) -> str:
        """簡短品名（中文品名優先，不含規格）。"""
        base = self.name_zh or self.name_en or self.ingredients_raw
        return re.split(r"\s*\d", base, maxsplit=1)[0].strip() or base

    @property
    def label(self) -> str:
        return " ".join(x for x in (self.name_zh, self.name_en) if x) or self.ingredients_raw

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "code": self.code,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "label": self.label,
            "short": self.short,
            "ingredients": self.ingredients,
            "atc": self.atc,
            "form": self.form,
            "strength": self.strength,
        }


def _read_rows(path: Path) -> list[dict[str, str]]:
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        try:
            import openpyxl  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("讀取 xlsx 需要 openpyxl：pip install openpyxl") from e
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        header = [str(h or "") for h in next(rows)]
        return [
            {header[i]: ("" if v is None else str(v)) for i, v in enumerate(r) if i < len(header)}
            for r in rows
        ]
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp950", "big5hkscs"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    sample = "\n".join(lines[:5])
    delim = "\t" if sample.count("\t") > sample.count(",") else ","
    return list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim))


def _map_columns(headers: list[str]) -> dict[str, str]:
    hk = {_hkey(h): h for h in headers}
    mapping: dict[str, str] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for a in aliases:
            if _hkey(a) in hk:
                mapping[field_name] = hk[_hkey(a)]
                break
    return mapping


class TWDrugTable:
    def __init__(self) -> None:
        self.drugs: list[TWDrug] = []
        self.by_id: dict[str, TWDrug] = {}
        self._ing_index: dict[str, list[int]] = defaultdict(list)
        self._ing_atc: dict[str, str] = {}
        self._atc5_members: dict[str, dict[str, str]] = defaultdict(dict)  # atc5 -> {ingredient: atc7}
        self._keys_lat: list[str] = []
        self._keys_zh: list[str] = []
        self._keys_brand: list[str] = []
        self._by_code: dict[str, TWDrug] = {}
        self._by_gtin: dict[str, TWDrug] = {}
        self._keys_ing: list[str] = []

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, files: list[Path]) -> "TWDrugTable":
        t = cls()
        seen: set[tuple] = set()
        for path in files:
            if not path.exists():
                log.warning("台灣藥品檔不存在：%s", path)
                continue
            rows = _read_rows(path)
            if not rows:
                continue
            cmap = _map_columns(list(rows[0].keys()))
            if "ingredients" not in cmap and "name_en" not in cmap:
                log.warning("%s：找不到成分/英文品名欄位，欄位=%s", path.name, list(rows[0].keys())[:20])
                continue
            n0 = len(t.drugs)
            for i, r in enumerate(rows):
                g = lambda f: (r.get(cmap[f]) or "").strip() if f in cmap else ""  # noqa: E731
                if g("cancel") and "註銷" in g("cancel"):
                    continue
                ing_raw = g("ingredients")
                ings = [canonical(x) for x in split_ingredients(ing_raw)]
                ings = [x for j, x in enumerate(ings) if x and x not in ings[:j]]
                name_zh, name_en = g("name_zh"), g("name_en")
                if not ings and not name_en:
                    continue
                dedup = (name_zh, name_en.upper(), tuple(ings), g("strength"))
                if dedup in seen:
                    continue
                seen.add(dedup)
                code = g("code") or f"{path.stem}-{i}"
                did = code if code not in t.by_id else f"{code}#{i}"
                d = TWDrug(
                    id=did, code=code, name_zh=name_zh, name_en=name_en, ingredients=ings,
                    ingredients_raw=ing_raw, atc=norm_atc(g("atc")), form=g("form"),
                    strength=g("strength"), source=path.name, gtins=extract_gtins(g("barcode")),
                )
                t._add(d)
            log.info("載入 %s：%d 筆", path.name, len(t.drugs) - n0)
        t._finalize()
        return t

    def _add(self, d: TWDrug) -> None:
        idx = len(self.drugs)
        self.drugs.append(d)
        self.by_id[d.id] = d
        self._by_code.setdefault(d.code.strip().upper(), d)
        for gt in d.gtins:
            self._by_gtin.setdefault(gt, d)
        for ing in d.ingredients:
            self._ing_index[ing].append(idx)

    def _finalize(self) -> None:
        # 單方藥品提供「成分 → ATC」對照；用來補齊缺 ATC 的列與找同 ATC 前五碼的藥
        votes: dict[str, Counter] = defaultdict(Counter)
        for d in self.drugs:
            if len(d.ingredients) == 1 and len(d.atc) == 7:
                votes[d.ingredients[0]][d.atc] += 1
        self._ing_atc = {ing: c.most_common(1)[0][0] for ing, c in votes.items()}
        for d in self.drugs:
            if not d.atc and len(d.ingredients) == 1:
                d.atc = self._ing_atc.get(d.ingredients[0], "")
        for ing, atc in self._ing_atc.items():
            self._atc5_members[atc[:5]][ing] = atc
        for d in self.drugs:
            d.key_lat = norm(" ".join([d.name_en, " ".join(d.ingredients), d.code]))
            d.key_zh = norm(d.name_zh)
            d.key_en = norm(d.name_en)
        self._keys_lat = [d.key_lat for d in self.drugs]
        self._keys_zh = [d.key_zh for d in self.drugs]
        self._keys_brand = [(d.key_en.split() or [""])[0] for d in self.drugs]
        self._keys_ing = [" ".join(d.ingredients) for d in self.drugs]

    # ---------------------------------------------------------------- query
    def __len__(self) -> int:
        return len(self.drugs)

    def get(self, drug_id: str) -> TWDrug | None:
        return self.by_id.get(drug_id)

    def by_code(self, code: str) -> TWDrug | None:
        return self._by_code.get((code or "").strip().upper())

    def by_gtin(self, gtin14: str) -> TWDrug | None:
        return self._by_gtin.get(gtin14)

    @property
    def gtin_count(self) -> int:
        return len(self._by_gtin)

    def atc_for_ingredient(self, ing: str) -> str:
        return self._ing_atc.get(canonical(ing), "")

    def atc5_group(self, atc5: str) -> list[tuple[str, str]]:
        """同 ATC 前五碼的單方成分 [(ingredient, atc7)]，依 ATC 編號排序（01 通常為該類最早/原型藥）。"""
        members = self._atc5_members.get(atc5[:5], {})
        return sorted(members.items(), key=lambda kv: (kv[1], kv[0]))

    def by_ingredients(self, ings: list[str]) -> list[TWDrug]:
        ings_c = [canonical(x) for x in ings if x]
        if not ings_c:
            return []
        hits = [self.drugs[i] for i in self._ing_index.get(ings_c[0], [])]
        exact = [d for d in hits if sorted(d.ingredients) == sorted(ings_c)]
        return exact or hits

    def search(self, q: str, limit: int = 12) -> list[tuple[TWDrug, float]]:
        return [(d, sc) for d, sc, _ in self.search_detailed(q, limit)]

    def search_detailed(self, q: str, limit: int = 12) -> list[tuple[TWDrug, float, str]]:
        """回傳 (藥品, 分數, 比對方式)；比對方式：code / prefix / substring / fuzzy。"""
        qn = norm(q)
        if not qn or not self.drugs:
            return []
        scores: dict[int, float] = {}
        kinds: dict[int, str] = {}

        def bump(i: int, s: float, kind: str) -> None:
            if s > scores.get(i, 0):
                scores[i] = s
                kinds[i] = kind

        cjk = has_cjk(qn)
        # 1) 代碼完全相同、字串包含（最快、最可靠）
        for i, d in enumerate(self.drugs):
            if qn == d.code.lower():
                bump(i, 100, "code")
            elif cjk:
                if qn in d.key_zh:
                    bump(i, *((96, "prefix") if d.key_zh.startswith(qn) else (93, "substring")))
            else:
                if d.key_en and d.key_en.startswith(qn):
                    bump(i, 97, "prefix")
                elif any(ing.startswith(qn) for ing in d.ingredients):
                    bump(i, 95, "prefix")
                elif len(qn) >= 3 and qn in d.key_lat:
                    bump(i, 90, "substring")
        # 2) 模糊比對（錯字、少字、順序不同）
        if len(scores) < limit and 100 not in scores.values():
            if cjk:
                passes = [(self._keys_zh, fuzz.partial_ratio, 89.0)]
            else:
                # 商品名/學名錯字（norvsc → norvasc）分數較可信；整串 WRatio 作為補充
                passes = [(self._keys_brand, fuzz.ratio, 92.0), (self._keys_ing, fuzz.ratio, 92.0),
                          (self._keys_lat, fuzz.WRatio, 85.0)]
            for keys, scorer, cap in passes:
                for _, s, i in process.extract(qn, keys, scorer=scorer, limit=limit * 4, score_cutoff=55):
                    bump(i, min(float(s), cap), "fuzzy")
        ranked = sorted(
            scores.items(),
            key=lambda kv: (-kv[1], len(self.drugs[kv[0]].ingredients), len(self.drugs[kv[0]].label)),
        )
        return [(self.drugs[i], round(s, 1), kinds[i]) for i, s in ranked[:limit]]
