"""本地交互作用資料表轉接頭（DDI_PROVIDER=table）。

用途：院內 HIS 匯出的 DDI 表、下載的交互作用資料庫檔（CSV / XLSX），不需連外網、不耗 API 配額。
每列一組「藥 A、藥 B」交互作用；欄名自動辨識（大小寫、空白、底線不拘）：

| 用途 | 可辨識的欄名（任一） |
|---|---|
| 藥 A（必要） | drug_a、ingredient_a、drug1、藥品A、成分A、成份A |
| 藥 B（必要） | drug_b、ingredient_b、drug2、藥品B、成分B、成份B |
| 嚴重度 | severity、level、嚴重度、等級、分級 |
| 說明 | description、interaction、summary、說明、交互作用 |
| 處置 | management、recommendation、處置、建議 |
| 證據 | evidence_level、evidence、documentation、證據等級 |
| 詳細說明 | extended_description、details、詳細說明 |

藥名用成分學名（英文）；比對時會去鹽、統一英美拼字與別名（aspirin = acetylsalicylic acid）。
「藥品檔有、資料表從沒出現過」的成分視為「未收錄」→ 主流程依 SURROGATE_ON_MISSING 決定是否找替代藥（標 *）。
嚴重度用 DDI_SEVERITY_MAP 對應到統一分級（例如 "X=major,D=major,C=moderate,B=minor,A=minor"）。
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from ..config import Settings
from ..textnorm import canonical, name_variants, title
from ..tw_drugs import _hkey, _read_rows
from .base import DDIProvider, IngredientHit, Interaction, ProviderError, normalize_severity, parse_severity_map

log = logging.getLogger(__name__)

COLUMNS = {
    "a": ["drug_a", "ingredient_a", "drug1", "藥品A", "成分A", "成份A", "藥物A"],
    "b": ["drug_b", "ingredient_b", "drug2", "藥品B", "成分B", "成份B", "藥物B"],
    "severity": ["severity", "level", "嚴重度", "嚴重程度", "等級", "分級"],
    "description": ["description", "interaction", "summary", "說明", "交互作用", "交互作用說明"],
    "management": ["management", "recommendation", "處置", "建議", "處置建議"],
    "evidence": ["evidence_level", "evidence", "documentation", "證據等級", "證據"],
    "extended": ["extended_description", "details", "詳細說明"],
}


def _columns(headers: list[str]) -> dict[str, str]:
    hk = {_hkey(h): h for h in headers}
    out = {}
    for f, aliases in COLUMNS.items():
        for a in aliases:
            if _hkey(a) in hk:
                out[f] = hk[_hkey(a)]
                break
    return out


class TableProvider(DDIProvider):
    key = "table"
    remote = False
    missing_phrase = "未收錄"
    coverage_phrase = "資料表有收錄的藥"

    def __init__(self, s: Settings, cache=None, transport=None) -> None:
        self.s = s
        self.name = s.ddi_table_name or "本地 DDI 資料表"
        self.severity_map = parse_severity_map(s.ddi_severity_map)
        self._id_of: dict[str, str] = {}  # 任一名稱變體的比對鍵 → 成分 ID
        self._display: dict[str, str] = {}  # 成分 ID → 顯示名稱
        self._pairs: dict[frozenset, list[Interaction]] = defaultdict(list)
        self.rows = 0
        self.skipped: list[str] = []
        self.raw_levels: Counter = Counter()
        files = list(s.ddi_table_files)
        if not files:
            raise ProviderError("DDI_PROVIDER=table 需要設定 DDI_TABLE_FILES（交互作用資料表的 CSV/XLSX 路徑）")
        for f in files:
            self._load(Path(f))
        if not self.rows:
            raise ProviderError(f"交互作用資料表沒有可用的資料列：{', '.join(map(str, files))}")
        log.info("%s：%d 組交互作用、%d 個成分", self.name, self.rows, len(self._display))

    # ------------------------------------------------------------- 載入
    def _ingredient_id(self, raw: str) -> str:
        variants = [canonical(v) for v in name_variants(raw)]
        variants = [v for v in variants if v]
        if not variants:
            return ""
        rid = next((self._id_of[v] for v in variants if v in self._id_of), variants[0])
        for v in variants:
            self._id_of.setdefault(v, rid)
        self._display.setdefault(rid, raw.strip() if not raw.isupper() else title(raw.strip().lower()))
        return rid

    def _load(self, path: Path) -> None:
        if not path.exists():
            raise ProviderError(f"找不到交互作用資料表：{path}")
        rows = _read_rows(path)
        if not rows:
            return
        cols = _columns(list(rows[0].keys()))
        if "a" not in cols or "b" not in cols:
            raise ProviderError(f"{path.name} 缺少藥 A／藥 B 欄位（可用欄名：drug_a/drug_b、成分A/成分B…），"
                                f"目前欄位：{', '.join(rows[0].keys())}")
        get = lambda r, k: str(r.get(cols[k], "") or "").strip() if k in cols else ""  # noqa: E731
        for n, r in enumerate(rows, 2):
            a, b = self._ingredient_id(get(r, "a")), self._ingredient_id(get(r, "b"))
            if not a or not b or a == b:
                if any(str(v or "").strip() for v in r.values()):
                    self.skipped.append(f"{path.name} 第 {n} 列")
                continue
            raw_sev = get(r, "severity")
            self.raw_levels[raw_sev or "（空白）"] += 1
            self._pairs[frozenset((a, b))].append(Interaction(
                a_id=a, b_id=b,
                severity=normalize_severity(raw_sev or "unknown", self.severity_map),
                severity_raw=raw_sev,
                description=get(r, "description"),
                management=get(r, "management"),
                evidence_level=get(r, "evidence"),
                extended_description=get(r, "extended"),
                extra={"file": path.name, "row": n},
            ))
            self.rows += 1

    # --------------------------------------------------------- 轉接頭介面
    @property
    def mode(self) -> str:
        return "table"

    def info(self) -> dict:
        return {**super().info(), "rows": self.rows, "ingredients": len(self._display)}

    async def find_ingredient(self, name: str) -> IngredientHit | None:
        for v in name_variants(name):
            key = canonical(v)
            rid = self._id_of.get(key)
            if rid:
                return IngredientHit(id=rid, name=self._display[rid], matched_by="exact" if key == rid else "alias",
                                     query=v)
        return None

    async def interactions(self, ids: list[str]) -> list[Interaction]:
        out, seen = [], set()
        for a, b in combinations(sorted(set(i for i in ids if i)), 2):
            for it in self._pairs.get(frozenset((a, b)), []):
                key = (it.a_id, it.b_id, it.description, it.severity_raw)
                if key not in seen:
                    seen.add(key)
                    out.append(it)
        return out

    async def selfcheck(self) -> dict:
        levels = {raw: {"count": n, "maps_to": normalize_severity(raw if raw != "（空白）" else "", self.severity_map)}
                  for raw, n in self.raw_levels.most_common()}
        unmapped = [raw for raw, v in levels.items() if v["maps_to"] == "unknown"]
        return {
            **self.info(),
            "files": [str(f) for f in self.s.ddi_table_files],
            "severity_levels": levels,
            "severity_warning": (f"以下原始分級對應為「未分級」，請用 DDI_SEVERITY_MAP 指定：{', '.join(unmapped)}"
                                 if unmapped else "OK"),
            "skipped_rows": self.skipped[:20] + (["…"] if len(self.skipped) > 20 else []),
        }
