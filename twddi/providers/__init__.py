"""交互作用資料來源轉接頭的登記處。

DDI_PROVIDER 可以是：
- 登記名稱：drugbank（預設）、table
- 自訂轉接頭的「模組:類別」，例如 his_adapter:HISProvider（模組要在 Python 路徑上），
  類別繼承 twddi.providers.base.DDIProvider，建構子為 (settings, cache, transport=None)。
"""
from __future__ import annotations

import importlib

from ..cache import TTLCache
from ..config import Settings
from .base import DDIProvider, IngredientHit, Interaction, ProviderError, request_counter

REGISTRY = {
    "drugbank": ("twddi.providers.drugbank", "DrugBankProvider"),
    "table": ("twddi.providers.table", "TableProvider"),
}

__all__ = ["DDIProvider", "IngredientHit", "Interaction", "ProviderError", "REGISTRY", "build_provider",
           "check_settings", "request_counter"]


def check_settings(s: Settings) -> str:
    """啟動前檢查轉接頭設定；有問題回傳說明，沒問題回空字串（不連網、不載入資料表）。"""
    from .base import parse_severity_map
    key = (s.ddi_provider or "").strip()
    if ":" not in key and key.lower() not in REGISTRY:
        return f"DDI_PROVIDER={key!r} 不存在；可用：{', '.join(REGISTRY)}，或自訂的 模組:類別"
    if key.lower() == "table":
        if not s.ddi_table_files:
            return "DDI_PROVIDER=table 需要設定 DDI_TABLE_FILES（交互作用資料表的 CSV/XLSX 路徑）"
        missing = [str(f) for f in s.ddi_table_files if not f.exists()]
        if missing:
            return "找不到交互作用資料表：" + "、".join(missing)
    try:
        parse_severity_map(s.ddi_severity_map)
    except ValueError as e:
        return str(e)
    return ""


def build_provider(s: Settings, cache: TTLCache, transport=None) -> DDIProvider:
    key = (s.ddi_provider or "drugbank").strip()
    if ":" in key:
        module, cls_name = key.split(":", 1)
    elif key.lower() in REGISTRY:
        module, cls_name = REGISTRY[key.lower()]
    else:
        raise ValueError(f"DDI_PROVIDER={key!r} 不存在；可用：{', '.join(REGISTRY)}，或自訂的 模組:類別")
    if module == REGISTRY["drugbank"][0] and s.drugbank_mock:
        from .. import mock_drugbank
        transport = transport or mock_drugbank.transport()
        s.drugbank_api_key = s.drugbank_api_key or mock_drugbank.MOCK_API_KEY
    try:
        cls = getattr(importlib.import_module(module), cls_name)
    except (ImportError, AttributeError) as e:
        raise ValueError(f"無法載入 DDI_PROVIDER={key!r}：{e}") from e
    if not (isinstance(cls, type) and issubclass(cls, DDIProvider)):
        raise ValueError(f"DDI_PROVIDER={key!r} 不是 DDIProvider 的子類別")
    return cls(s, cache, transport=transport)
