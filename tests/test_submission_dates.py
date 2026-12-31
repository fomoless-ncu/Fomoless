"""投稿的日期與時間換算（backend/submission/dates.py）。"""

from datetime import date, time

import pytest
from dates import parse_date, parse_end_time, parse_time, weekday_mismatch

TODAY = date(2026, 12, 28)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2027/1/8（五）", date(2027, 1, 8)),
        ("2027-01-08", date(2027, 1, 8)),
        ("115年12月30日", date(2026, 12, 30)),
        ("民國116.1.8", date(2027, 1, 8)),
        ("１２／３０（三）", date(2026, 12, 30)),
        ("12/28", date(2026, 12, 28)),  # 今天也算
        ("1月8日", date(2027, 1, 8)),  # 沒寫年份：取最近的未來日期
        ("12/18", date(2027, 12, 18)),
        ("2026 11.3", date(2026, 11, 3)),  # 書展寫法：年份後面只有空白，月日用點
        ("2027 1.31（日）", date(2027, 1, 31)),
        ("2026.11.3", date(2026, 11, 3)),
        ("1.31", date(2027, 1, 31)),
        ("2026年 11.3", date(2026, 11, 3)),
        ("27.1.8", None),
        ("1.8.2027", None),
        ("27/1/8", None),  # 兩位數年份分不出民國或西元
        ("1/8/2027", None),
        ("2/30", None),
        ("13/1", None),
        ("下週五", None),
        ("", None),
    ],
)
def test_parse_date(text, expected):
    assert parse_date(text, TODAY) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("19:00", time(19)),
        ("19：30–21：00", time(19, 30)),
        ("下午2點", time(14)),
        ("下午兩點半", time(14, 30)),
        ("晚上 7:30", time(19, 30)),
        ("晚上十一點", time(23)),
        ("上午10時15分", time(10, 15)),
        ("中午12點", time(12)),
        ("中午1點", time(13)),
        ("上午12:00", time(12)),
        ("7:00 PM", time(19)),
        ("PM 7:00", time(19)),
        ("7pm", time(19)),
        ("12:30 am", time(0, 30)),
        ("12 p.m.", time(12)),
        ("晚上12點", None),
        ("25:00", None),
        ("19:75", None),
        ("晚上", None),
    ],
)
def test_parse_time(text, expected):
    assert parse_time(text) == expected


def test_end_time_follows_afternoon_start():
    assert parse_end_time("4點", time(14)) == time(16)
    assert parse_end_time("9:00", time(19)) == time(21)
    assert parse_end_time("21:00", time(19)) == time(21)
    assert parse_end_time("上午9:00", time(19)) == time(9)  # 有寫上午就照原文
    assert parse_end_time("11:00", time(9)) == time(11)


@pytest.mark.parametrize(
    ("text", "start", "expected"),
    [
        ("10:10-11:00", time(10, 10), time(11)),
        ("晚上7:00–9:00", time(19), time(21)),
        ("下午2點到4點", time(14), time(16)),
        ("9:00 ～ 17:00", time(9), time(17)),
        ("17:00 報到", time(9), time(17)),  # 「到」不一定是範圍
        ("21:00（20:30 截止入場）", time(19), time(21)),
    ],
)
def test_end_time_uses_the_later_half_of_a_range(text, start, expected):
    assert parse_end_time(text, start) == expected


def test_weekday_mismatch():
    assert not weekday_mismatch("2027/1/8（五）", date(2027, 1, 8))
    assert weekday_mismatch("2027/1/8（四）", date(2027, 1, 8))
    assert not weekday_mismatch("2027/1/8", date(2027, 1, 8))
