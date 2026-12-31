"""投稿預填的評估（scripts/prefill_eval.py）：答案檔格式與計分。不呼叫 LLM。"""

import json
from datetime import date

import pytest
from dates import parse_start_date

from scripts.prefill_eval import DEFAULT_CASES, FIELDS, judge, score
from shared.privacy import contains_pii

CASES = json.loads(DEFAULT_CASES.read_text(encoding="utf-8"))


def test_cases_are_usable():
    assert len(CASES) >= 20
    for case in CASES:
        assert set(case["expected"]) <= set(FIELDS), case["source"]
        assert not contains_pii(case["copy"]), case["source"]


@pytest.mark.parametrize(
    ("field", "value", "expected", "outcome"),
    [
        ("title", "《為了自由》座談", "為了自由", "correct"),
        ("host", "教務處", ["推廣教育", "教務處"], "correct"),
        ("title", "別的活動", "為了自由", "wrong"),
        ("title", None, "為了自由", "blank"),
        ("perks", None, None, "correct"),
        ("perks", "餐盒", None, "wrong"),  # 文案沒寫卻填了
        ("learning_passport_hours", None, [], "correct"),
        (
            "learning_passport_hours",
            [{"category": "人文藝術", "hours": 2.0}],
            [{"category": "人文藝術", "hours": 1}],
            "wrong",
        ),
        ("start_at", "2027-12-08T19:00:00+08:00", "2026-12-08T19:00:00+08:00", "wrong"),
    ],
)
def test_judge(field, value, expected, outcome):
    assert judge(field, value, expected) == outcome


def test_year_can_be_ignored():
    dates = ("2027-12-08T19:00:00+08:00", "2026-12-08T19:00:00+08:00")
    assert judge("start_at", *dates, ignore_year=True) == "correct"


def test_score_only_counts_labelled_fields_and_keeps_warnings():
    case = {"source": "a", "copy": "", "expected": {"title": "講座", "host": None}}
    result = {
        "fields": {"title": {"value": "演唱會"}, "perks": {"value": "餐盒"}},
        "warnings": [{"field": "title", "message": "請確認"}],
    }
    rows = score([case], [result])
    assert [(r["field"], r["outcome"], r["warned"]) for r in rows] == [
        ("title", "wrong", True),
        ("host", "correct", False),
    ]


@pytest.mark.parametrize(
    "text", ["10/29（四）", "11/23（一）", "11月24日(二)", "12月2日（星期三）", "12/10（四）", "12 月 13 日（星期日）"]
)
def test_real_dates_without_year_stay_in_the_year_they_were_posted(text):
    """活動剛結束才貼文案，不會變成明年。"""
    case = next(c for c in CASES if text in c["copy"])
    day, unsure = parse_start_date(text, None, date(2026, 12, 31), case["copy"])
    assert day and day.isoformat() == case["expected"]["start_at"][:10]
    assert not unsure
