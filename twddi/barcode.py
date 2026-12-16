"""條碼解析與藥品對應。

支援
- EAN-13 / EAN-8 / UPC-A / GTIN-14（藥盒常見）→ 統一成 GTIN-14，驗證檢查碼
- GS1 DataMatrix / GS1-128：(01)GTIN、(17)效期、(10)批號、(21)序號；
  可處理 GS(0x1D) 分隔、括號格式 "(01)…(17)…"、AIM 前綴 "]d2" "]C1"
- 院內標籤（Code128/Code39/QR）內容為健保代碼、院內碼、許可證字號
- 藥袋/處方 QR 內含多個代碼：自動切開逐一比對

對應順序：人工學習對照（data/barcodes.csv）→ 藥品檔條碼欄 → 藥品代碼完全相同
→ 內容切段逐一比對 → 英文品名高分比對。
條碼內容只在本機伺服器比對，不送到 DrugBank / MedGemma，也不寫入紀錄。
"""
from __future__ import annotations

import csv
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .textnorm import has_cjk, nfkc

if TYPE_CHECKING:
    from .tw_drugs import TWDrug, TWDrugTable

GS = "\x1d"
_AIM_RE = re.compile(r"^\][A-Za-z][0-9A-Za-z]")
_GS_SUBST = ("<GS>", "{GS}", "[GS]", "^]", "␝")
# GS1 AI：固定長度 / 可變長度（最大長度）
_FIXED = {"00": 18, "01": 14, "02": 14, "11": 6, "12": 6, "13": 6, "15": 6, "16": 6, "17": 6, "20": 2}
_VAR = {"10": 20, "21": 20, "22": 20, "30": 8, "37": 8, "240": 30, "241": 30, "250": 30, "710": 20,
        "711": 20, "712": 20, "713": 20, "714": 20, "715": 20}
# 開頭必須是英數字或 "("（GS1 括號格式）：避免 - = + @ 開頭被試算表當成公式
_LEARNABLE_RE = re.compile(r"^[A-Za-z0-9(][A-Za-z0-9\-_.()/\x1d]{2,47}$")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(v: str) -> str:
    """寫入 CSV 前中和公式注入（用 Excel 開啟 barcodes.csv 時不會執行）。"""
    v = str(v)
    return "'" + v if v.startswith(_FORMULA_START) else v


def csv_unsafe(v: str) -> str:
    v = (v or "").strip()
    return v[1:] if v.startswith("'") and v[1:].startswith(_FORMULA_START) else v


def gtin_valid(d: str) -> bool:
    if not d.isdigit() or len(d) not in (8, 12, 13, 14):
        return False
    body, check = d[:-1], int(d[-1])
    total = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def to_gtin14(d: str) -> str:
    d = d.strip()
    return d.zfill(14) if gtin_valid(d) else ""


def extract_gtins(text: str) -> list[str]:
    """從任意文字（例如 TFDA「包裝與國際條碼」欄）抓出有效 GTIN。"""
    out = []
    for m in re.findall(r"(?<!\d)(\d{8}|\d{12,14})(?!\d)", nfkc(text or "")):
        g = to_gtin14(m)
        if g and g not in out:
            out.append(g)
    return out


def _yymmdd(v: str) -> str:
    if len(v) != 6 or not v.isdigit():
        return ""
    yy, mm, dd = int(v[:2]), v[2:4], v[4:]
    year = 2000 + yy if yy < 70 else 1900 + yy
    return f"{year}-{mm}" + ("" if dd == "00" else f"-{dd}")


def _parse_gs1(s: str) -> dict[str, str]:
    ais: dict[str, str] = {}
    if "(" in s and ")" in s:  # 括號（人可讀）格式
        for ai, val in re.findall(r"\((\d{2,4})\)([^(]*)", s):
            ais[ai] = val.strip().strip(GS)
        return ais
    i = 0
    while i < len(s):
        if s[i] == GS:
            i += 1
            continue
        ai = next((s[i:i + n] for n in (2, 3) if s[i:i + n] in _FIXED or s[i:i + n] in _VAR), None)
        if ai is None:
            break
        start = i + len(ai)
        if ai in _FIXED:
            ais[ai] = s[start:start + _FIXED[ai]]
            i = start + _FIXED[ai]
        else:
            end = s.find(GS, start)
            end = len(s) if end == -1 else end
            ais[ai] = s[start:min(end, start + _VAR[ai])]
            i = end
    return ais


@dataclass
class ParsedCode:
    raw: str
    cleaned: str
    kind: str  # gs1 | gtin | text
    gtin: str = ""
    expiry: str = ""
    lot: str = ""
    serial: str = ""
    tokens: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """學習對照用的鍵：有 GTIN 用 GTIN-14，否則用去空白大寫內容。"""
        return self.gtin or self.cleaned.upper()

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("raw")
        return d


def parse(raw: str) -> ParsedCode:
    s = nfkc(raw or "")
    for sub in _GS_SUBST:
        s = s.replace(sub, GS)
    s = s.strip().strip("\r\n\t ")
    s = _AIM_RE.sub("", s)
    s = s.lstrip(GS)
    if s.startswith("*") and s.endswith("*") and len(s) > 2:  # Code39 起訖字元
        s = s[1:-1]
    cleaned = s.replace(GS, "")
    compact = re.sub(r"\s", "", cleaned)
    if re.fullmatch(r"\d{8}|\d{12,14}", compact) and gtin_valid(compact):
        return ParsedCode(raw, compact, "gtin", gtin=compact.zfill(14))
    if s.startswith("(01)") or (re.match(r"^0[12]\d{14}", s) and gtin_valid(s[2:16])):
        ais = _parse_gs1(s)
        g = ais.get("01") or ais.get("02") or ""
        if gtin_valid(g):
            return ParsedCode(raw, compact, "gs1", gtin=g.zfill(14), expiry=_yymmdd(ais.get("17", "")),
                              lot=ais.get("10", ""), serial=ais.get("21", ""))
    tokens = [t for t in re.split(r"[\s;,|\t\x1d]+", s) if len(t) >= 3]
    return ParsedCode(raw, compact, "text", tokens=tokens if len(tokens) > 1 else [])


class BarcodeIndex:
    def __init__(self, table: "TWDrugTable", learned_file: Path) -> None:
        self.table = table
        self.path = learned_file
        self._lock = threading.Lock()
        self.learned: dict[str, str] = {}  # key -> drug id
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        lines = [ln for ln in self.path.read_text(encoding="utf-8-sig").splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        for r in csv.DictReader(lines):
            key = csv_unsafe(r.get("barcode") or "").upper()
            did = csv_unsafe(r.get("drug_id") or "")
            if key and did:
                self.learned[key] = did

    def __len__(self) -> int:
        return len(self.learned)

    # ---------------------------------------------------------------- lookup
    def _by_value(self, v: str) -> tuple["TWDrug | None", str]:
        v = v.strip()
        if not v:
            return None, ""
        g = to_gtin14(v) if v.isdigit() else ""
        for key, via in ((g, "學習對照（GTIN）"), (v.upper(), "學習對照")):
            if key and key in self.learned:
                d = self.table.get(self.learned[key])
                if d:
                    return d, via
        if g:
            d = self.table.by_gtin(g)
            if d:
                return d, "藥品檔條碼（GTIN）"
        d = self.table.by_code(v)
        if d:
            return d, "藥品代碼"
        return None, ""

    def lookup(self, raw: str) -> dict:
        p = parse(raw)
        matches: list[dict] = []
        seen: set[str] = set()

        def add(d: "TWDrug | None", via: str, confirm: bool = False) -> None:
            if d and d.id not in seen:
                seen.add(d.id)
                matches.append({**d.to_dict(), "via": via, "confirm": confirm})

        if p.gtin:
            add(*self._by_value(p.gtin))
            if not matches:  # 有些院內把 EAN-13 本身當院內碼
                add(*self._by_value(p.gtin.lstrip("0")))
        if not matches and p.cleaned:
            add(*self._by_value(p.cleaned))
        if not matches and p.tokens:
            for t in p.tokens:
                add(*self._by_value(t))
        if not matches and p.kind == "text" and not p.tokens and re.search(r"[A-Za-z]{4,}", p.cleaned):
            res = self.table.search(p.cleaned, 1)
            if res and res[0][1] >= 92:
                add(res[0][0], f"品名比對（{res[0][1]}）", confirm=True)  # 非條碼精確對應，介面要求確認
        return {
            "code": p.cleaned,
            "parsed": p.to_dict(),
            "matches": matches,
            "unknown": not matches,
            "learnable": self.learnable(p),
        }

    # ----------------------------------------------------------------- learn
    @staticmethod
    def learnable(p: ParsedCode) -> bool:
        # 只學「看起來像產品代碼」的內容；避免把可能含病人資料的長字串（例如藥袋 QR）寫入檔案
        return bool(p.gtin) or (bool(_LEARNABLE_RE.match(p.cleaned)) and not has_cjk(p.cleaned) and not p.tokens)

    def learn(self, raw: str, drug_id: str) -> dict:
        p = parse(raw)
        d = self.table.get(drug_id)
        if not d:
            raise ValueError("找不到指定的藥品")
        if not self.learnable(p):
            raise ValueError("此條碼內容不像產品代碼（可能含其他資訊），不予儲存")
        key = p.key.upper()
        with self._lock:
            new = not self.path.exists()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["barcode", "drug_id", "code", "name", "created"])
                w.writerow([csv_safe(x) for x in (key, d.id, d.code, d.label, time.strftime("%Y-%m-%d %H:%M"))])
            self.learned[key] = d.id
        return {"barcode": key, "drug": d.to_dict()}
