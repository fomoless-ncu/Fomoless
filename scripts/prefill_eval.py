"""投稿預填的離線評估（#119）：用標好答案的真實文案實際跑模型，量各欄位正確率與等待時間。

會連網路、會花一點錢，所以不放在 pytest 裡，手動執行：

    # 打已部署的投稿 API，不用金鑰。量的是線上那一版的 prompt；每個 IP 一天最多 40 篇
    python scripts/prefill_eval.py --api https://5l7s4o7654.execute-api.ap-east-2.amazonaws.com

    # 直接呼叫模型，量目前程式碼裡的 prompt
    AI_PROVIDER=azure AZURE_OPENAI_BASE_URL=... AZURE_OPENAI_DEPLOYMENT=... \\
    AZURE_OPENAI_API_KEY=... python scripts/prefill_eval.py

文案在 tests/fixtures/prefill_cases.json，取自 Portal 的公開活動，聯絡資訊已遮蔽。`expected` 的寫法：
- 文字欄位寫關鍵片段，填的值有包含就算對；清單代表符合任一個就算對
- null 或空清單：文案沒寫，應該留空
- 沒列的欄位：見仁見智，不計分（標籤都不計分）
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "backend" / "webhook"), str(ROOT / "backend" / "submission")]

from prefill import build_prefill

from shared.privacy import redact_pii

DEFAULT_CASES = ROOT / "tests" / "fixtures" / "prefill_cases.json"
FIELDS = (
    "title",
    "host",
    "speaker",
    "start_at",
    "end_at",
    "location",
    "mode",
    "learning_passport_hours",
    "perks",
    "registration_url",
)
WORKERS = 3


def _normalize(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def matches(field: str, value: Any, expected: Any, *, ignore_year: bool = False) -> bool:
    if field == "learning_passport_hours":
        pairs = [{(h["category"], float(h["hours"])) for h in hours} for hours in (value, expected)]
        return pairs[0] == pairs[1]
    if field in ("start_at", "end_at"):
        return value[4:] == expected[4:] if ignore_year else value == expected
    if field == "mode":
        return value == expected
    options = expected if isinstance(expected, list) else [expected]
    return any(_normalize(option) in _normalize(value) for option in options)


def judge(field: str, value: Any, expected: Any, *, ignore_year: bool = False) -> str:
    """correct 正確（包含該留空的有留空）、wrong 填錯或多填、blank 文案有寫但留空。"""
    if not value:
        return "blank" if expected else "correct"
    return "correct" if expected and matches(field, value, expected, ignore_year=ignore_year) else "wrong"


def score(cases: list[dict], results: list[dict], *, ignore_year: bool = False) -> list[dict]:
    """每個計分的欄位一筆。results 是預填 API 的回傳；讀取失敗的欄位都算留空。"""
    rows = []
    for case, result in zip(cases, results, strict=True):
        warned = {w["field"] for w in result["warnings"]}
        for field in FIELDS:
            if field not in case["expected"]:
                continue
            value = (result["fields"].get(field) or {}).get("value")
            expected = case["expected"][field]
            rows.append(
                {
                    "source": case["source"],
                    "field": field,
                    "outcome": judge(field, value, expected, ignore_year=ignore_year),
                    "warned": field in warned,
                    "value": value,
                    "expected": expected,
                }
            )
    return rows


def report(rows: list[dict], seconds: list[float], failed: int) -> None:
    print(f"{'欄位':<24}{'題數':>6}{'正確':>7}{'填錯':>7}{'留空':>7}   填錯但有提醒")
    for field in (*FIELDS, "全部"):
        group = [r for r in rows if field in (r["field"], "全部")]
        share = {k: sum(r["outcome"] == k for r in group) / len(group) for k in ("correct", "wrong", "blank")}
        warned = sum(r["outcome"] == "wrong" and r["warned"] for r in group)
        print(
            f"{field:<24}{len(group):>8}{share['correct']:>9.0%}{share['wrong']:>9.0%}{share['blank']:>9.0%}{warned:>9}"
        )
    print(
        f"\n等待時間：中位數 {statistics.median(seconds):.1f} 秒，最長 {max(seconds):.1f} 秒；AI 讀取失敗 {failed} 篇"
    )
    print("\n沒答對的：")
    for r in rows:
        if r["outcome"] != "correct":
            print(f"- {r['source']} {r['field']}：填 {r['value']!r}，答案 {r['expected']!r}")


def through_api(base: str, case: dict) -> dict:
    request = urllib.request.Request(
        f"{base.rstrip('/')}/submissions/prefill",
        data=json.dumps({"copy": case["copy"]}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        return json.load(response)


def through_model(extractor: Any, case: dict) -> dict:
    copy = redact_pii(case["copy"]) or ""
    try:
        extraction = extractor.from_copy(copy)
    except Exception as exc:
        print(f"讀取失敗：{case['source']} {type(exc).__name__}", file=sys.stderr)
        extraction = None
    result = build_prefill(
        copy=copy, redacted_copy=copy, extraction=extraction, today=date.fromisoformat(case["today"])
    )
    return result | {"ai_failed": extraction is None}


def main() -> None:
    parser = argparse.ArgumentParser(description="評估投稿預填的準確率")
    parser.add_argument("--api", help="已部署的 API 網址；不填就直接呼叫模型")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--save", type=Path, help="把每篇的回傳存成 JSON，方便之後比較")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))

    extractor = None
    if not args.api:
        from llm.factory import create_host_extractor

        # 本機只讀環境變數，例如 azure-openai-api-key 讀 AZURE_OPENAI_API_KEY
        extractor = create_host_extractor(lambda name: os.environ[name.upper().replace("-", "_")])

    def run(case: dict) -> tuple[dict, float]:
        started = time.perf_counter()
        result = through_api(args.api, case) if args.api else through_model(extractor, case)
        return result, time.perf_counter() - started

    with ThreadPoolExecutor(WORKERS) as pool:
        results, seconds = map(list, zip(*pool.map(run, cases), strict=True))
    if args.save:
        args.save.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.api:
        print("打 API 時伺服器用今天推算年份，跟文案當時不同，所以日期不比年份\n")
    report(score(cases, results, ignore_year=bool(args.api)), seconds, sum(r["ai_failed"] for r in results))


if __name__ == "__main__":
    main()
