"""設定：全部由環境變數（或專案根目錄的 .env）讀取。

API 金鑰只存在伺服器端環境變數，不會送到瀏覽器、不寫進程式碼。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """極簡 .env 讀取（不覆蓋已存在的環境變數）。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def is_loopback(host: str) -> bool:
    import ipaddress
    host = (host or "").strip("[]")
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    if not v:
        return default
    return v.lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    v = _env(name)
    return int(v) if v else default


def _path(name: str, default: str) -> Path:
    p = Path(_env(name, default))
    return p if p.is_absolute() else ROOT / p


def _paths(name: str, default: str = "") -> list[Path]:
    out = []
    for f in _env(name, default).split(","):
        f = f.strip()
        if f:
            p = Path(f)
            out.append(p if p.is_absolute() else ROOT / p)
    return out


@dataclass
class Settings:
    # ---- 交互作用資料來源（轉接頭）----
    # drugbank：DrugBank Clinical API（預設）；table：本地交互作用資料表（院內 HIS 匯出、下載的資料庫檔）
    ddi_provider: str = "drugbank"
    ddi_table_files: list[Path] = field(default_factory=list)  # DDI_PROVIDER=table 時的 CSV/XLSX
    ddi_table_name: str = "本地 DDI 資料表"  # 網頁與註腳顯示的資料來源名稱
    ddi_severity_map: str = ""  # 原始分級 → major/moderate/minor/unknown，例如 "X=major,D=major,C=moderate"

    # ---- DrugBank ----
    drugbank_api_key: str = ""
    drugbank_base_url: str = "https://api.drugbank.com"
    drugbank_region: str = "us"
    # token：用 API key 向 /v1/tokens 換短效 token，之後一律以 Bearer token 呼叫（建議）
    # key  ：直接以 API key 呼叫（僅限伺服器端）
    drugbank_auth_mode: str = "token"
    drugbank_token_path: str = "/v1/tokens"
    drugbank_token_ttl: str = "12"  # 官方範例 {"ttl": 12}（小時）；空白 = 不送 ttl，用 DrugBank 預設
    drugbank_token_reuse_seconds: int = 3000  # token 無法解析到期時間時的重用秒數
    # auto：依序試 /v1/product_concepts、/v1/drug_names（region 以 query 參數傳），
    #       再試路徑式 /v1/{region}/product_concepts、/v1/{region}/drug_names，用第一個成功的
    # 指定路徑：含 {region} = 路徑式；否則以 ?region= 傳區域（DRUGBANK_REGION 空白則不送）
    drugbank_name_search_path: str = "auto"
    drugbank_name_fuzzy: bool = False
    drugbank_ddi_path: str = "/v1/ddi"
    drugbank_ddi_method: str = "GET"  # GET (?drugbank_id=a,b,c) 或 POST ({"drugbank_id": [...]})
    drugbank_ddi_page_size: int = 0  # 0 = 不送 per_page
    drugbank_drug_path: str = "/v1/drugs/{id}"
    drugbank_max_concurrency: int = 4
    drugbank_timeout: int = 20
    drugbank_mock: bool = False

    # ---- 快取（DrugBank 條款限制以 API 結果建立資料庫；預設不落地，確認授權後再開）----
    cache_path: Path = field(default_factory=lambda: ROOT / "cache" / "twddi.sqlite")
    cache_lookup_seconds: int = 0  # 名稱→DrugBank ID、ATC 查詢寫入 SQLite 的秒數；0 = 不寫檔
    cache_ddi_seconds: int = 0  # DDI 結果；0 = 不快取
    memo_seconds: int = 3600  # 程序記憶體內的成分解析暫存（重啟即消失），避免同一成分短時間內重複查詢

    # ---- MedGemma（OpenAI 相容 /v1/chat/completions：vLLM、Ollama、LM Studio、llama.cpp）----
    medgemma_base_url: str = ""  # 例：http://localhost:11434/v1
    medgemma_model: str = "medgemma"
    medgemma_api_key: str = ""
    medgemma_timeout: int = 60

    # ---- 台灣藥品檔 ----
    tw_drug_files: list[Path] = field(default_factory=list)
    surrogate_file: Path = field(default_factory=lambda: ROOT / "data" / "surrogates.csv")
    # atc_first：ATC 前五碼同組中編號最小（通常為該類原型藥）且在美國上市者
    # medgemma_pick：同組美國上市候選中，由 MedGemma 挑藥理最接近者（仍限定同組）
    surrogate_strategy: str = "atc_first"
    # 資料來源查無某成分時是否找替代藥（標 *）。本地交互作用表「沒出現」也可能代表「沒有已知交互作用」，
    # 這種資料來源可設 0：查無即標示未納入檢查
    surrogate_on_missing: bool = True
    barcode_file: Path = field(default_factory=lambda: ROOT / "data" / "barcodes.csv")  # 條碼學習對照（自動新增）
    fuzzy_auto_accept: int = 88  # 本地模糊比對分數 ≥ 此值直接採用
    fuzzy_min_score: int = 70  # 低於此值視為找不到

    # ---- Web ----
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    app_access_key: str = ""  # 設定後，/api/* 需存取碼；APP_HOST 非本機時必填（fail-closed）
    app_allow_open: bool = False  # 明知風險仍要「非本機、無存取碼」開放時才設 1
    app_enable_docs: bool = False  # /api/docs（Swagger）；院內部署建議維持關閉
    app_rate_limit: int = 30  # 每個來源 IP 每分鐘可呼叫 /api/ddi、/api/resolve 的次數；0 = 不限
    app_session_hours: int = 12  # 存取碼登入後 cookie 有效時數
    app_public_url: str = ""  # 手機配對 QR 用的網址，例：https://192.168.1.20:8443
    app_ssl_certfile: str = ""  # 設定後以 HTTPS 提供服務（手機即時相機需要 HTTPS）
    app_ssl_keyfile: str = ""

    @property
    def medgemma_enabled(self) -> bool:
        return bool(self.medgemma_base_url)

    @property
    def persistent_cache(self) -> bool:
        return (self.ddi_provider.strip().lower() == "drugbank" and not self.drugbank_mock
                and (self.cache_lookup_seconds > 0 or self.cache_ddi_seconds > 0))

    def open_access_problem(self) -> str:
        """非本機開放且未設存取碼時回傳說明（fail-closed 用）；沒問題回空字串。"""
        if self.app_access_key or self.app_allow_open or is_loopback(self.app_host):
            return ""
        return (f"APP_HOST={self.app_host} 會讓院內網路其他電腦連入，但未設定 APP_ACCESS_KEY：任何人都能呼叫 API、"
                "消耗 DrugBank 配額。請在 .env 設定 APP_ACCESS_KEY（建議），"
                "或確認風險後設定 APP_ALLOW_OPEN=1。")

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            ddi_provider=_env("DDI_PROVIDER", "drugbank"),  # 不轉小寫：自訂的 模組:類別 大小寫有意義
            ddi_table_files=_paths("DDI_TABLE_FILES"),
            ddi_table_name=_env("DDI_TABLE_NAME", "本地 DDI 資料表"),
            ddi_severity_map=_env("DDI_SEVERITY_MAP"),
            drugbank_api_key=_env("DRUGBANK_API_KEY"),
            drugbank_base_url=_env("DRUGBANK_BASE_URL", "https://api.drugbank.com").rstrip("/"),
            drugbank_region=_env("DRUGBANK_REGION", "us"),
            drugbank_auth_mode=_env("DRUGBANK_AUTH_MODE", "token").lower(),
            drugbank_token_path=_env("DRUGBANK_TOKEN_PATH", "/v1/tokens"),
            drugbank_token_ttl=os.environ.get("DRUGBANK_TOKEN_TTL", "12").strip(),
            drugbank_token_reuse_seconds=_int("DRUGBANK_TOKEN_REUSE_SECONDS", 3000),
            drugbank_name_search_path=_env("DRUGBANK_NAME_SEARCH_PATH", "auto"),
            drugbank_name_fuzzy=_bool("DRUGBANK_NAME_FUZZY", False),
            drugbank_ddi_path=_env("DRUGBANK_DDI_PATH", "/v1/ddi"),
            drugbank_ddi_method=_env("DRUGBANK_DDI_METHOD", "GET").upper(),
            drugbank_ddi_page_size=_int("DRUGBANK_DDI_PAGE_SIZE", 0),
            drugbank_drug_path=_env("DRUGBANK_DRUG_PATH", "/v1/drugs/{id}"),
            drugbank_max_concurrency=_int("DRUGBANK_MAX_CONCURRENCY", 4),
            drugbank_timeout=_int("DRUGBANK_TIMEOUT", 20),
            drugbank_mock=_bool("DRUGBANK_MOCK", False),
            cache_path=_path("CACHE_PATH", "cache/twddi.sqlite"),
            cache_lookup_seconds=_int("CACHE_LOOKUP_SECONDS", 0),
            cache_ddi_seconds=_int("CACHE_DDI_SECONDS", 0),
            memo_seconds=_int("MEMO_SECONDS", 3600),
            medgemma_base_url=_env("MEDGEMMA_BASE_URL").rstrip("/"),
            medgemma_model=_env("MEDGEMMA_MODEL", "medgemma"),
            medgemma_api_key=_env("MEDGEMMA_API_KEY"),
            medgemma_timeout=_int("MEDGEMMA_TIMEOUT", 60),
            tw_drug_files=_paths("TW_DRUG_FILES", "data/tw_drugs_sample.csv"),
            surrogate_file=_path("SURROGATE_FILE", "data/surrogates.csv"),
            surrogate_strategy=_env("SURROGATE_STRATEGY", "atc_first").lower(),
            surrogate_on_missing=_bool("SURROGATE_ON_MISSING", True),
            barcode_file=_path("BARCODE_FILE", "data/barcodes.csv"),
            fuzzy_auto_accept=_int("FUZZY_AUTO_ACCEPT", 88),
            fuzzy_min_score=_int("FUZZY_MIN_SCORE", 70),
            app_host=_env("APP_HOST", "127.0.0.1"),
            app_port=_int("APP_PORT", 8000),
            app_access_key=_env("APP_ACCESS_KEY"),
            app_allow_open=_bool("APP_ALLOW_OPEN", False),
            app_enable_docs=_bool("APP_ENABLE_DOCS", False),
            app_rate_limit=_int("APP_RATE_LIMIT", 30),
            app_session_hours=_int("APP_SESSION_HOURS", 12),
            app_public_url=_env("APP_PUBLIC_URL").rstrip("/"),
            app_ssl_certfile=_env("APP_SSL_CERTFILE"),
            app_ssl_keyfile=_env("APP_SSL_KEYFILE"),
        )
