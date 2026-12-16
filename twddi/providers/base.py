"""交互作用資料來源的「轉接頭」介面。

主流程（resolver / service / web）只認這裡定義的統一格式；每個資料來源各寫一個轉接頭，
把自己的回傳欄位翻成這個格式。換資料來源 = 換轉接頭（.env 的 DDI_PROVIDER），主流程不用改。

一個轉接頭只要做三件事：
1. find_ingredient(成分名) → IngredientHit 或 None（None = 這個資料來源沒收錄 → 主流程改找替代藥，標 *）
2. interactions([ID, ...]) → [Interaction, ...]
3. atc_codes(ID) → [ATC 碼, ...]（可省略，回空清單）
"""
from __future__ import annotations

import contextvars
from dataclasses import asdict, dataclass, field
from typing import Any

SEVERITIES = ("major", "moderate", "minor", "unknown")

# 各家分級 → 統一分級（大小寫不拘）。要改對應請設 DDI_SEVERITY_MAP，例如 "X=major,D=major,C=moderate"
DEFAULT_SEVERITY_MAP = {
    "major": "major", "moderate": "moderate", "minor": "minor", "unknown": "unknown",
    "contraindicated": "major", "severe": "major", "serious": "major", "high": "major",
    "medium": "moderate", "low": "minor",
    "禁忌": "major", "重大": "major", "嚴重": "major", "中度": "moderate", "中等": "moderate",
    "輕微": "minor", "輕度": "minor",
}

# 每次 DDI 檢查呼叫外部 API 的次數（介面顯示配額用量）；轉接頭每送出一個請求呼叫一次 count_request()
request_counter: contextvars.ContextVar[dict | None] = contextvars.ContextVar("provider_requests", default=None)


def count_request() -> None:
    counter = request_counter.get()
    if counter is not None:
        counter["n"] = counter.get("n", 0) + 1


class ProviderError(RuntimeError):
    """資料來源查詢失敗（連線、授權、格式）。"""


def parse_severity_map(spec: str) -> dict[str, str]:
    """"X=major,D=major" → {"x": "major", "d": "major"}；值不合法時丟出 ValueError。"""
    out: dict[str, str] = {}
    for part in (spec or "").split(","):
        if not part.strip():
            continue
        if "=" not in part:
            raise ValueError(f"DDI_SEVERITY_MAP 格式錯誤：{part!r}（應為 原分級=major|moderate|minor|unknown）")
        k, v = (x.strip() for x in part.split("=", 1))
        if v.lower() not in SEVERITIES:
            raise ValueError(f"DDI_SEVERITY_MAP：{k} 的對應值 {v!r} 不是 {'/'.join(SEVERITIES)}")
        out[k.lower()] = v.lower()
    return out


def normalize_severity(raw: str, overrides: dict[str, str] | None = None) -> str:
    key = str(raw or "").strip().lower()
    if overrides and key in overrides:
        return overrides[key]
    return DEFAULT_SEVERITY_MAP.get(key, "unknown")


@dataclass
class IngredientHit:
    """資料來源裡對應到的成分。"""
    id: str  # 資料來源的 ID（DrugBank：DB00682；本地資料表：正規化後的成分名）
    name: str  # 資料來源使用的名稱（用來在說明文字中加註台灣品名）
    matched_by: str = "exact"  # exact | similar | synonym | alias
    query: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Interaction:
    """一筆交互作用（統一格式）。a 影響 b 的方向依資料來源，主流程不依賴方向。"""
    a_id: str
    b_id: str
    severity: str  # major | moderate | minor | unknown（已正規化）
    description: str = ""
    severity_raw: str = ""  # 資料來源原始分級（例如 X、contraindicated），顯示給使用者對照
    management: str = ""
    extended_description: str = ""
    evidence_level: str = ""
    action: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class DDIProvider:
    """所有轉接頭的共同介面。新增資料來源：繼承此類別、實作下列方法，再到 providers/__init__.py 登記。"""

    key = "base"  # DDI_PROVIDER 的值
    name = "?"  # 顯示名稱，例如 "DrugBank"
    remote = True  # 是否呼叫外部 API（決定介面要不要顯示請求次數）

    # ---- 顯示用文字（主流程的警示、註腳、網頁都用這些，不寫死某一家）----
    @property
    def scope(self) -> str:
        """資料範圍，例如 "US"；沒有區域概念回空字串。"""
        return ""

    @property
    def label(self) -> str:
        """「在 ___ 查無」的 ___，例如 "DrugBank US"。"""
        return f"{self.name} {self.scope}".strip()

    missing_phrase = "未收錄"  # find_ingredient 回 None 的意思，例如 DrugBank US：「查無上市資料」
    coverage_phrase = "資料來源有收錄的藥"  # 替代藥的範圍，例如「美國上市藥」
    # 給 MedGemma 的英文說法（替代藥挑選）
    missing_en = "is not covered by the reference interaction database"
    coverage_en = "database-listed"

    @property
    def mode(self) -> str:
        """連線方式，例如 token / key / mock / table。"""
        return ""

    def info(self) -> dict:
        return {"key": self.key, "name": self.name, "scope": self.scope, "label": self.label, "mode": self.mode,
                "remote": self.remote, "missing_phrase": self.missing_phrase, "coverage_phrase": self.coverage_phrase}

    # ---- 必須實作 ----
    async def find_ingredient(self, name: str) -> IngredientHit | None:
        raise NotImplementedError

    async def interactions(self, ids: list[str]) -> list[Interaction]:
        raise NotImplementedError

    # ---- 可選 ----
    async def atc_codes(self, ref_id: str) -> list[str]:
        return []

    async def selfcheck(self) -> dict:
        return self.info()

    async def aclose(self) -> None:
        return None
