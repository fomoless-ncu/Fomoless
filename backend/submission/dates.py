"""活動日期、時間的原文換算（#49）：民國年、沒寫年份、星期檢查都用規則，不交給 LLM。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, time

# 西元年後面可以只有空白（書展寫法「2026 11.3」）
_FULL_DATE = re.compile(
    r"(?<!\d)(\d{2,4}(?=\s*[年/.\-])|\d{4}(?=\s))\s*[年/.\-]?\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,4})(?!\d)"
)
_SHORT_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*[月/.]\s*(\d{1,2})(?!\d|\s*[/.]\s*\d)")
_WEEKDAY = re.compile(r"(?:星期|禮拜|週|周|\()\s*([一二三四五六日天])")
_WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_MORNING = ("凌晨", "清晨", "早上", "上午", "am")
_AFTERNOON = ("下午", "傍晚", "晚上", "晚間", "pm")
_MARKER = "|".join((*_MORNING, "中午", *_AFTERNOON))
_TIME = re.compile(
    rf"(?P<before>{_MARKER})?\s*(?<!\d)(?P<hour>\d{{1,2}}|[一二兩三四五六七八九十]{{1,2}})\s*"
    rf"(?:(?::\s*(?P<minute>\d{{2}})|[點時]\s*(?:(?P<minute2>\d{{1,2}})\s*分?|(?P<half>半))?)\s*(?P<after>am|pm)?"
    rf"|(?P<only>am|pm))(?!\d)"
)
_RANGE = re.compile(r"[-–—~〜至到]")
_DIGITS = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _clean(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower().replace("a.m.", "am").replace("p.m.", "pm")


def parse_date(text: str, today: date) -> date | None:
    """換算成西元日期；沒寫年份取最近的未來日期。看不懂就回 None，不猜。"""
    text = _clean(text)
    if match := _FULL_DATE.search(text):
        year, month, day = map(int, match.groups())
        if 100 <= year <= 199:  # 民國年；兩位數年份無法分辨民國或西元，不猜
            year += 1911
        if year < 1912:
            return None
        return _date(year, month, day)
    if match := _SHORT_DATE.search(text):
        month, day = map(int, match.groups())
        candidates = (_date(year, month, day) for year in (today.year, today.year + 1))
        return next((d for d in candidates if d and d >= today), None)
    return None


def parse_start_date(text: str, end_text: str | None, today: date) -> tuple[date | None, bool]:
    """回傳（開始日期, 年份需不需要確認）。

    沒寫年份時：
    - 開始日期已經過了、結束日期還沒過，當作進行中（12/31 貼「11/3 – 1/31」的展覽）
    - 其他照 parse_date 取未來日期；但剛過去的那次比較近時（12/31 貼「9/14」），年份可能猜錯
    星期對得上就等於確認過年份。
    """
    day = parse_date(text, today)
    cleaned = _clean(text)
    if day is None or _FULL_DATE.search(cleaned):
        return day, False
    past = next(
        (d for y in (today.year, today.year - 1) if (d := _date(y, day.month, day.day)) and d < today),
        None,
    )
    if past is None:
        return day, False
    end = parse_date(end_text, past) if end_text else None
    if end and end >= today and not weekday_mismatch(text, past):
        day, unsure = past, True
    else:
        unsure = today - past < day - today
    return day, unsure and not (_WEEKDAY.search(cleaned) and not weekday_mismatch(text, day))


def weekday_mismatch(text: str, value: date) -> bool:
    """原文有寫星期幾，而且和換算後的日期對不上。"""
    match = _WEEKDAY.search(_clean(text))
    return bool(match) and _WEEKDAYS[match.group(1)] != value.weekday()  # type: ignore[union-attr]


def parse_time(text: str) -> time | None:
    match = _TIME.search(_clean(text))
    if not match:
        return None
    raw = match["hour"]
    if raw.isdigit():
        hour = int(raw)
    elif len(raw) == 1:
        hour = _DIGITS[raw]
    elif raw[0] == "十" and raw[1] != "十":
        hour = 10 + _DIGITS[raw[1]]
    else:
        return None
    minute = 30 if match["half"] else int(match["minute"] or match["minute2"] or 0)
    marker = match["before"] or match["after"] or match["only"]
    if hour == 12 and marker in ("晚上", "晚間"):
        return None  # 「晚上 12 點」分不出是當天還是隔天
    if hour == 12 and marker in _MORNING and marker != "上午":
        hour = 0
    elif (marker in _AFTERNOON and hour < 12) or (marker == "中午" and hour <= 2):
        hour += 12
    try:
        return time(hour, minute)
    except ValueError:
        return None


def parse_end_time(text: str, start: time | None) -> time | None:
    """「下午 2 點到 4 點」的結束時間沒有再寫下午，跟著開始時間推到下午。寫成範圍時取後面的時間。"""
    text = next((part for part in reversed(_RANGE.split(_clean(text))) if parse_time(part)), text)
    end = parse_time(text)
    if end is None or start is None or end > start or re.search(_MARKER, _clean(text)) or end.hour >= 12:
        return end
    shifted = end.replace(hour=end.hour + 12)
    return shifted if shifted > start else end


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None
