"""MedGemma 用戶端（OpenAI 相容 /chat/completions：vLLM、Ollama、LM Studio、llama.cpp server 皆可）。

用途（皆為輔助，結果一律再經本地藥品檔或交互作用資料來源驗證）：
1. normalize_drug：中文商品名/錯字/院內簡稱 → 英文學名（本地模糊比對分數不足時才呼叫）
2. pick_surrogate / suggest_prototype：非美國上市藥 → 藥理相近的美國上市藥
3. translate：DDI 說明翻成繁體中文（選用）
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger(__name__)


def _extract_json(text: str) -> Any:
    if not text:
        return None
    text = re.sub(r"^.*<unused95>", "", text, flags=re.S)  # MedGemma thinking 區段
    text = re.sub(r"```(?:json)?", "", text).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    for pat in (r"\{.*\}", r"\[.*\]"):
        m = re.search(pat, text, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                continue
    return None


class MedGemma:
    def __init__(self, s: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = s
        self._http = httpx.AsyncClient(timeout=s.medgemma_timeout, transport=transport)
        self._memo: dict[str, Any] = {}

    @property
    def enabled(self) -> bool:
        return self.s.medgemma_enabled

    async def aclose(self) -> None:
        await self._http.aclose()

    async def chat(self, prompt: str, max_tokens: int = 400) -> str:
        headers = {"Content-Type": "application/json"}
        if self.s.medgemma_api_key:
            headers["Authorization"] = f"Bearer {self.s.medgemma_api_key}"
        payload = {
            "model": self.s.medgemma_model,
            # Gemma 系列沒有 system role，指令直接放在 user 訊息
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        r = await self._http.post(f"{self.s.medgemma_base_url}/chat/completions", json=payload, headers=headers)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""

    async def _ask_json(self, key: str, prompt: str, max_tokens: int = 400) -> Any:
        if not self.enabled:
            return None
        if key in self._memo:
            return self._memo[key]
        try:
            data = _extract_json(await self.chat(prompt, max_tokens))
        except Exception as e:  # LLM 失敗不可影響主流程
            log.warning("MedGemma 呼叫失敗：%s", e)
            return None
        self._memo[key] = data
        return data

    # -------------------------------------------------------------- tasks
    async def normalize_drug(self, query: str) -> dict:
        prompt = (
            "You are a clinical pharmacist in Taiwan. Identify the medication in the input. "
            "It may be a Taiwan brand name in Traditional Chinese or English, a hospital abbreviation, "
            "a misspelling, or a generic name.\n"
            'Return ONLY JSON: {"generic_names": ["<English generic name (INN), lowercase, no salt, no dose>"], '
            '"atc": "<WHO ATC 7-character code, or empty>", "confidence": <0 to 1>}\n'
            "For combination products list every active ingredient. If you do not know, return an empty list.\n"
            f"Input: {query}"
        )
        data = await self._ask_json(f"norm:{query}", prompt)
        if not isinstance(data, dict):
            return {"generic_names": [], "atc": "", "confidence": 0}
        names = [str(x).strip().lower() for x in data.get("generic_names") or [] if str(x).strip()]
        return {"generic_names": names, "atc": str(data.get("atc") or "").strip().upper(),
                "confidence": data.get("confidence", 0)}

    # missing / coverage 由轉接頭提供（DrugBank US："is not marketed in the US" / "US-marketed"）
    async def pick_surrogate(self, inn: str, atc: str, candidates: list[tuple[str, str]],
                             missing: str = "is not marketed in the US",
                             coverage: str = "US-marketed") -> tuple[str, str] | None:
        listing = "\n".join(f"{i + 1}. {name} (ATC {code})" for i, (name, code) in enumerate(candidates))
        prompt = (
            f'The drug "{inn}" (ATC {atc}) {missing}, so a {coverage} drug must stand in for it '
            "in a drug-drug interaction database lookup.\n"
            f"Candidates (same ATC level-4 group {atc[:5]}, all {coverage}):\n{listing}\n"
            f"Choose the candidate whose pharmacology (mechanism of action, CYP/transporter pathways, "
            f"pharmacodynamic effects) is most similar to {inn}, so that its interaction profile best "
            "approximates it.\n"
            'Return ONLY JSON: {"choice": "<candidate name exactly as listed>", "reason": "<one short sentence>"}'
        )
        data = await self._ask_json(f"pick:{inn}:{atc}:{listing}", prompt, 200)
        if isinstance(data, dict) and data.get("choice"):
            return str(data["choice"]).strip().lower(), str(data.get("reason") or "")
        return None

    async def suggest_prototype(self, inn: str, atc: str, missing: str = "is not marketed in the US",
                                coverage: str = "US-marketed") -> tuple[list[str], str]:
        prompt = (
            f'The drug "{inn}" (ATC {atc or "unknown"}) {missing}. Name up to 3 {coverage} drugs '
            "of the same pharmacological class and mechanism (prefer the class prototype and the same ATC level-4 "
            "group) whose drug-drug interaction profile best approximates it.\n"
            'Return ONLY JSON: {"candidates": ["<English generic name>"], "reason": "<one short sentence>"}'
        )
        data = await self._ask_json(f"proto:{inn}:{atc}", prompt, 200)
        if isinstance(data, dict):
            return [str(x).strip().lower() for x in data.get("candidates") or [] if str(x).strip()], str(
                data.get("reason") or "")
        return [], ""

    async def translate(self, texts: list[str]) -> list[str]:
        out: list[str] = []
        for i in range(0, len(texts), 12):
            chunk = texts[i:i + 12]
            numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(chunk))
            prompt = (
                "Translate each drug-drug interaction statement into Traditional Chinese as used in Taiwan "
                "clinical practice. Keep drug names in English. Do not add information.\n"
                f"Return ONLY a JSON array of {len(chunk)} strings in the same order.\n{numbered}"
            )
            data = await self._ask_json(f"tr:{numbered}", prompt, 300 * len(chunk))
            if isinstance(data, list) and len(data) == len(chunk):
                out += [str(x) for x in data]
            else:
                out += [""] * len(chunk)
        return out

    async def selfcheck(self) -> dict:
        if not self.enabled:
            return {"enabled": False}
        try:
            reply = await self.chat('Reply with JSON {"ok": true}', 20)
            return {"enabled": True, "model": self.s.medgemma_model, "reply": reply[:200],
                    "normalize_test": await self.normalize_drug("脈優")}
        except Exception as e:
            return {"enabled": True, "error": str(e)}
