"""命令列版本。

  python -m twddi.cli 脈優 素果 吐納麥        # 查交互作用
  python -m twddi.cli --search 保栓          # 只做台灣藥品模糊搜尋
  python -m twddi.cli --selfcheck            # 檢查交互作用資料來源（DrugBank token／端點）與 MedGemma 連線
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from .config import Settings
from .service import build_services

COLOR = {"major": "\033[91m", "moderate": "\033[93m", "minor": "\033[94m"}
RESET = "\033[0m"


async def main_async(args: argparse.Namespace) -> int:
    s = Settings.from_env()
    if args.mock:
        s.drugbank_mock = True
    if args.provider:
        s.ddi_provider = args.provider
    try:
        svc = build_services(s)
    except (ValueError, RuntimeError) as e:  # 轉接頭設定錯誤（DDI_PROVIDER、資料表路徑、分級對照）
        print(f"設定錯誤：{e}", file=sys.stderr)
        return 2
    try:
        if args.selfcheck:
            out = {"tw_drugs": len(svc.table), "provider": await svc.provider.selfcheck(),
                   "medgemma": await svc.llm.selfcheck()}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.search:
            for r in await svc.resolver.search(args.search, 15, use_ai=args.ai):
                print(f"{r.get('score') or 'AI':>5}  {r['label']}  [{' + '.join(r['ingredients'])}] {r.get('atc') or ''}")
            return 0
        if len(args.drugs) < 2:
            print("請輸入至少兩個藥品", file=sys.stderr)
            return 2
        res = await svc.checker.check([{"query": d} for d in args.drugs], translate=args.translate)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        tty = sys.stdout.isatty()
        print("== 藥品對應 ==")
        for inp in res["inputs"]:
            parts = []
            ref = lambda g: g["ref_name"] + ("" if g["ref_id"].lower() == g["ref_name"].lower() else f" ({g['ref_id']})")  # noqa: E731
            for ing in inp["ingredients"]:
                if ing["status"] == "direct":
                    parts.append(f"{ing['display']}→{ref(ing)}")
                elif ing["status"] == "surrogate":
                    parts.append(f"{ing['display']}→*{ref(ing)}［替代，信心{ing['surrogate_confidence'] or '低'}］")
                else:
                    parts.append(f"{ing['display']}→無法對應")
            how = inp["match_zh"] + (f" {inp['match_score']:g}" if inp["match_score"] is not None else "")
            flag = "，請確認" if inp["confirm"] else ""
            print(f"  {inp['query']} ⇒ {inp['label']}〔{how}{flag}〕：" + "；".join(parts))
        print(f"\n== 交互作用（{res['source']}，{len(res['interactions'])} 筆）==")
        for r in res["interactions"]:
            c = COLOR.get(r["severity"], "") if tty else ""
            print(f"{c}[{r['severity_zh']}]{RESET if tty else ''} {r['a']['label']} ↔ {r['b']['label']}")
            print(f"    {r['description_annotated']}")
            if r.get("description_zh"):
                print(f"    {r['description_zh']}")
            if r["management"]:
                print(f"    處置：{r['management']}")
        for w in res["warnings"]:
            print(f"! {w}")
        for f in res["footnotes"]:
            print(f)
        for e in res["errors"]:
            print(f"錯誤：{e}", file=sys.stderr)
        print(f"\n耗時 {res['timing_ms']['total']} ms")
        return 0
    finally:
        await svc.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description="台灣藥品 DDI 查詢（DrugBank 或其他交互作用資料來源）")
    p.add_argument("drugs", nargs="*", help="藥品（中文/英文商品名、學名、健保代碼皆可）")
    p.add_argument("--search", help="只做台灣藥品模糊搜尋")
    p.add_argument("--ai", action="store_true", help="搜尋時允許呼叫 MedGemma")
    p.add_argument("--translate", action="store_true", help="以 MedGemma 將說明翻成中文")
    p.add_argument("--json", action="store_true", help="輸出 JSON")
    p.add_argument("--selfcheck", action="store_true", help="檢查交互作用資料來源與 MedGemma 連線")
    p.add_argument("--provider", help="交互作用資料來源（覆寫 DDI_PROVIDER）：drugbank、table 或 模組:類別")
    p.add_argument("--mock", action="store_true", help="使用模擬 DrugBank（不需金鑰）")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
