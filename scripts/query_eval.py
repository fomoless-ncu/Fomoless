"""LLM 活動查詢解析的離線評估：用標好答案的例句實際呼叫 Azure／Gemini，量正確率與延遲。

會連網路、會花一點錢，所以不放在 pytest 裡；設定好和 webhook 相同的環境變數後手動執行：

    AI_PROVIDER=azure AZURE_OPENAI_BASE_URL=... AZURE_OPENAI_DEPLOYMENT=... \\
    AZURE_OPENAI_API_KEY=... python scripts/query_eval.py

    AI_PROVIDER=gemini GEMINI_MODEL=... GEMINI_API_KEY=... python scripts/query_eval.py

例句在 tests/fixtures/query_cases.json。`expected` 只寫有指定的欄位，其他欄位應該是預設值（null／空清單）；
兩種答案都合理的題目，`expected` 寫成清單，符合任一個就算對。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.activity_query import ActivityQuery  # noqa: E402

DEFAULT_CASES = ROOT / "tests" / "fixtures" / "query_cases.json"


def normalize(query: dict[str, Any]) -> dict[str, Any]:
    """補上預設值、清單排序，讓「同樣的查詢條件」比對起來相等。"""
    data = ActivityQuery.model_validate(query).model_dump()
    return {key: sorted(value) if isinstance(value, list) else value for key, value in data.items()}


def alternatives(case: dict) -> list[dict[str, Any]]:
    expected = case["expected"]
    return [normalize(item) for item in (expected if isinstance(expected, list) else [expected])]


def best_match(actual: dict[str, Any], options: list[dict[str, Any]]) -> dict[str, Any]:
    """挑和實際結果最接近的那個答案，用來算各欄位正確率。"""
    return max(options, key=lambda option: sum(actual.get(key) == value for key, value in option.items()))


def score(cases: list[dict], results: list[dict[str, Any] | Exception]) -> dict[str, Any]:
    """計算完全符合率、各欄位正確率與答錯清單。

    欄位正確率只算「答案或實際結果其中一邊不是預設值」的欄位，避免一堆 null 對 null 把分數灌高。
    逾時或解析失敗的題目，答案裡有指定的欄位也算進分母、記為答錯：
    學生在這些題目一樣拿不到正確條件，跳過會高估正確率。
    """
    defaults = normalize({"period": "this_week"})
    exact = 0
    parsed = 0
    field_total: Counter[str] = Counter()
    field_correct: Counter[str] = Counter()
    misses: list[dict[str, Any]] = []

    for case, result in zip(cases, results, strict=True):
        options = alternatives(case)
        if isinstance(result, Exception):
            misses.append({"text": case["text"], "error": type(result).__name__})
            for key, value in options[0].items():
                if key == "period" or value != defaults[key]:
                    field_total[key] += 1
            continue
        parsed += 1
        if result in options:
            exact += 1
        else:
            expected = best_match(result, options)
            diff = {k: (expected[k], result[k]) for k in expected if expected[k] != result[k]}
            misses.append({"text": case["text"], "diff": diff})
        expected = best_match(result, options)
        for key in expected:
            if key == "period" or expected[key] != defaults[key] or result[key] != defaults[key]:
                field_total[key] += 1
                field_correct[key] += expected[key] == result[key]

    return {
        "total": len(cases),
        "exact": exact,
        "parsed": parsed,
        "fields": {key: (field_correct[key], field_total[key]) for key in sorted(field_total)},
        "misses": misses,
    }


def get_secret(name: str) -> str:
    """和 webhook 的本機模式相同：azure-openai-api-key → 環境變數 AZURE_OPENAI_API_KEY。"""
    env_name = name.upper().replace("-", "_")
    if not os.environ.get(env_name):
        raise SystemExit(f"請設定環境變數 {env_name}")
    return os.environ[env_name]


def main() -> int:
    parser = argparse.ArgumentParser(description="LLM 活動查詢解析離線評估")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    args = parser.parse_args()

    from llm.factory import create_query_parser

    query_parser = create_query_parser(get_secret)
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    print(f"供應商 {os.environ.get('AI_PROVIDER')}，{len(cases)} 題")

    results: list[dict[str, Any] | Exception] = []
    latencies: list[float] = []
    for case in cases:
        started = time.perf_counter()
        try:
            results.append(normalize(query_parser.parse(case["text"]).model_dump()))
        except Exception as error:  # 逾時、API 錯誤、回應不符合 schema 都算答錯
            results.append(error)
        latencies.append((time.perf_counter() - started) * 1000)

    report = score(cases, results)
    print(f"\n## 完全符合：{report['exact']}/{report['total']}（{report['exact'] / report['total']:.0%}）")
    print(f"## 解析成功：{report['parsed']}/{report['total']}（逾時、API 錯誤、不符合 schema 算失敗）")
    print("\n## 各欄位正確率（解析失敗的題目，答案有指定的欄位算答錯）")
    for key, (correct, total) in report["fields"].items():
        print(f"  {key:<28} {correct}/{total}")
    print("\n## 答錯的題目")
    for miss in report["misses"]:
        detail = miss.get("error") or "、".join(f"{k}：答案 {e!r}，實際 {a!r}" for k, (e, a) in miss["diff"].items())
        print(f"  ✗ {miss['text']}　{detail}")
    ordered = sorted(latencies)
    p95 = ordered[min(len(ordered) - 1, round(len(ordered) * 0.95) - 1)]
    print(f"\n## 延遲：p50 {statistics.median(ordered):.0f} ms、p95 {p95:.0f} ms、最大 {ordered[-1]:.0f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
