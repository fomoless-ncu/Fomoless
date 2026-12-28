"""scripts/query_eval.py 的測試：標準答案本身要合法，計分邏輯要正確。不連網路。"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.activity_query import ActivityQuery  # noqa: E402
from scripts.query_eval import DEFAULT_CASES, alternatives, normalize, score  # noqa: E402
from shared.models import TAG_CATALOG  # noqa: E402

CASES = json.loads(DEFAULT_CASES.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["text"])
def test_expected_answers_are_valid_queries(case):
    """標錯的標籤會被 ActivityQuery 默默丟掉，評估就會失真，所以這裡先擋。"""
    raw = case["expected"] if isinstance(case["expected"], list) else [case["expected"]]
    for expected in raw:
        assert set(expected.get("tags", [])) <= set(TAG_CATALOG), expected
        assert normalize(expected)["period"] == expected["period"]


def test_cases_cover_every_query_field():
    """每個查詢欄位至少有一題測到（title 除外：prompt 規定不把主題當成活動名稱，很難寫出自然的題目）。

    欄位清單從 ActivityQuery 自動取得：之後新增查詢欄位卻沒補題目，這個測試就會失敗。
    """
    fields = {
        key
        for case in CASES
        for option in alternatives(case)
        for key, value in option.items()
        if value not in (None, [], "all", "this_week")
    }
    missing = set(ActivityQuery.model_fields) - {"title"} - fields
    assert not missing, f"這些查詢欄位沒有題目：{sorted(missing)}"


def test_score_counts_exact_matches_and_alternatives():
    cases = [
        {"text": "a", "expected": {"period": "this_week", "tags": ["講座"]}},
        {"text": "b", "expected": [{"period": "next_week", "tags": ["餐點"]}, {"period": "next_week", "perks": ["便當"]}]},
    ]
    results = [normalize({"period": "this_week", "tags": ["講座"]}), normalize({"period": "next_week", "perks": ["便當"]})]

    report = score(cases, results)

    assert report["exact"] == 2
    assert report["misses"] == []


def test_score_reports_field_differences_and_errors():
    cases = [
        {"text": "錯一欄", "expected": {"period": "this_week", "host": "文學院"}},
        {"text": "逾時", "expected": {"period": "this_week"}},
    ]
    results = [normalize({"period": "this_week", "host": "管理學院"}), TimeoutError()]

    report = score(cases, results)

    assert report["exact"] == 0
    assert report["misses"][0] == {"text": "錯一欄", "diff": {"host": ("文學院", "管理學院")}}
    assert report["misses"][1] == {"text": "逾時", "error": "TimeoutError"}
    assert report["fields"]["host"] == (0, 1)
    assert report["parsed"] == 1


def test_failed_cases_count_against_field_accuracy():
    """兩題都指定 host，一題答對、一題逾時：host 是 1/2，不是 1/1。"""
    cases = [
        {"text": "答對", "expected": {"period": "this_week", "host": "文學院"}},
        {"text": "逾時", "expected": {"period": "next_week", "host": "文學院"}},
    ]
    results = [normalize({"period": "this_week", "host": "文學院"}), TimeoutError()]

    report = score(cases, results)

    assert report["fields"]["host"] == (1, 2)
    assert report["fields"]["period"] == (1, 2)
    assert "tags" not in report["fields"]          # 答案沒指定的欄位，失敗時也不計
    assert (report["parsed"], report["exact"]) == (1, 1)


def test_field_accuracy_ignores_fields_both_left_empty():
    """兩邊都是 null 的欄位不計分，避免分數被灌高。"""
    cases = [{"text": "a", "expected": {"period": "this_week", "tags": ["講座"]}}]

    report = score(cases, [normalize({"period": "this_week", "tags": ["講座"]})])

    assert set(report["fields"]) == {"period", "tags"}


def test_tag_order_does_not_matter():
    assert normalize({"period": "this_week", "tags": ["抽獎", "講座"]}) == normalize(
        {"period": "this_week", "tags": ["講座", "抽獎"]}
    )
