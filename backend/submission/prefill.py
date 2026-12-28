"""把文案、海報、QR code 的擷取結果合併成表單預填值（#49）。

原則：事實要能在原文找到才預填；兩邊不同就並列，不替主辦方選。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time
from typing import Any, NamedTuple

from dates import parse_date, parse_end_time, parse_time, weekday_mismatch
from poster import web_url

from llm.host_submission import SELECTABLE_TAGS, HostExtraction
from shared.models import LEARNING_PASSPORT_CATEGORIES, TAIPEI
from shared.privacy import MASK, contains_pii

COPY, POSTER, QR_CODE = "文案", "海報", "QR code"
FIELDS = (
    "title",
    "host",
    "speaker",
    "start_at",
    "end_at",
    "location",
    "mode",
    "tags",
    "learning_passport_hours",
    "perks",
    "registration_url",
    "description",
)
REQUIRED = ("title", "host", "start_at", "mode")
MAX_PREFILL_TAGS = 5
# 和 Event 的欄位長度一致；超過多半是抄錯段落，留給主辦方填
TEXT_LIMITS = {"title": 120, "host": 60, "speaker": 100, "location": 120, "perks": 200}


class Candidate(NamedTuple):
    value: Any
    src: str
    evidence: str | None = None

    def as_dict(self) -> dict:
        return self._asdict()


def _normalize(text: str) -> str:
    """比對用：全形半形、大小寫、空白的差異都不算不同。"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


class _Reader:
    """讀一個來源的擷取結果。text 是模型看到的文案；海報沒有文字可以比對，傳 None。"""

    def __init__(self, extraction: HostExtraction, src: str, text: str | None, today: date):
        self.data, self.src, self.today = extraction, src, today
        self.text = None if text is None else _normalize(text)
        self.warnings: list[dict] = []

    def quoted(self, value: str | None) -> str | None:
        """原文裡找不到的片段（模型改寫或編造）與被遮蔽的個資都丟掉。"""
        value = (value or "").strip()
        if not value or MASK in value or (self.text is not None and _normalize(value) not in self.text):
            return None
        return value

    def _warn(self, field: str, message: str) -> None:
        self.warnings.append({"field": field, "message": f"{self.src}{message}"})

    def _times(self) -> dict[str, Candidate]:
        raw_date, raw_time = self.quoted(self.data.start_date), self.quoted(self.data.start_time)
        day = parse_date(raw_date, self.today) if raw_date else None
        clock = parse_time(raw_time) if raw_time else None
        if day is None or raw_date is None:
            if raw_date or raw_time:
                self._warn("start_at", f"寫「{raw_date or raw_time}」，看不出完整日期，請自己填")
            return {}
        if weekday_mismatch(raw_date, day):
            self._warn("start_at", f"寫「{raw_date}」，但 {day:%Y/%m/%d} 不是那個星期，請確認日期")
        if day < self.today:
            self._warn("start_at", f"的日期 {day:%Y/%m/%d} 已經過了，請確認年份")
        if clock is None or raw_time is None:
            self._warn("start_at", f"只看得出日期 {day:%Y/%m/%d}，請補上開始時間")
            return {}
        start = datetime.combine(day, clock, TAIPEI)
        found = {"start_at": Candidate(start.isoformat(), self.src, f"{raw_date} {raw_time}")}

        raw_end_date, raw_end = self.quoted(self.data.end_date), self.quoted(self.data.end_time)
        end_day = parse_date(raw_end_date, day) if raw_end_date else day
        same_day_start: time | None = clock if end_day == day else None
        end_clock = parse_end_time(raw_end, same_day_start) if raw_end else None
        if end_day and end_clock:
            end = datetime.combine(end_day, end_clock, TAIPEI)
            if end >= start:
                found["end_at"] = Candidate(end.isoformat(), self.src, raw_end)
            else:
                self._warn("end_at", "的結束時間早於開始時間，請自己填")
        return found

    def read(self) -> dict[str, Candidate]:
        found = self._times()
        for key, limit in TEXT_LIMITS.items():
            value = self.quoted(getattr(self.data, key))
            if value and len(value) <= limit:
                found[key] = Candidate(value, self.src, value)
        if self.text is None and (description := self.quoted(self.data.description)):
            found["description"] = Candidate(description[:3000], self.src)
        if (url := self.quoted(self.data.registration_url)) and web_url(url):
            found["registration_url"] = Candidate(url, self.src, url)
        if self.data.mode and (evidence := self.quoted(self.data.mode.evidence)):
            found["mode"] = Candidate(self.data.mode.value, self.src, evidence)

        tags = {t.tag: e for t in self.data.tags if t.tag in SELECTABLE_TAGS and (e := self.quoted(t.evidence))}
        if tags:
            found["tags"] = Candidate(list(tags)[:MAX_PREFILL_TAGS], self.src, "、".join(dict.fromkeys(tags.values())))

        hours, evidences = [], []
        for entry in self.data.learning_passport_hours:
            evidence = self.quoted(entry.evidence)
            # 時數會影響畢業門檻：數字和類別都要出現在依據裡
            if (
                evidence
                and entry.category in LEARNING_PASSPORT_CATEGORIES
                and 0 < entry.hours <= 100
                and re.search(rf"(?<![\d.]){re.escape(f'{entry.hours:g}')}(?![\d.])", _normalize(evidence))
                and _normalize(entry.category) in _normalize(evidence)
            ):
                hours.append({"category": entry.category, "hours": entry.hours})
                evidences.append(evidence)
        if hours:
            found["learning_passport_hours"] = Candidate(hours, self.src, "、".join(evidences))
        return found


def _same(key: str, a: Any, b: Any) -> bool:
    if key == "registration_url":  # 路徑有分大小寫，不能忽略
        return a.rstrip("/") == b.rstrip("/")
    if isinstance(a, str):
        return _normalize(a) == _normalize(b)
    return sorted(map(str, a)) == sorted(map(str, b))


def _merge(key: str, candidates: list[Candidate]) -> dict:
    """相同的值合併並列出所有來源；不同就回傳 conflict，順序是文案優先。"""
    distinct: list[Candidate] = []
    for candidate in candidates:
        for i, seen in enumerate(distinct):
            if _same(key, seen.value, candidate.value):
                distinct[i] = seen._replace(src=f"{seen.src}、{candidate.src}")
                break
        else:
            distinct.append(candidate)
    if len(distinct) == 1:
        return distinct[0].as_dict()
    if key == "tags":  # 標籤可以多個，取聯集就好，不算衝突
        merged = list(dict.fromkeys(tag for c in distinct for tag in c.value))[:MAX_PREFILL_TAGS]
        return Candidate(
            merged, "、".join(c.src for c in distinct), "、".join(c.evidence or "" for c in distinct)
        ).as_dict()
    return {"conflict": [c.as_dict() for c in distinct]}


def build_prefill(
    *,
    copy: str,
    redacted_copy: str,
    from_copy: HostExtraction | None,
    from_poster: HostExtraction | None,
    qr_urls: list[str],
    today: date,
) -> dict:
    """回傳 fields、missing_fields、conflicts、warnings；任何來源都可以缺。"""
    readings: list[dict[str, Candidate]] = []
    warnings: list[dict] = []
    for extraction, src, text in ((from_copy, COPY, redacted_copy), (from_poster, POSTER, None)):
        if extraction is not None:
            reader = _Reader(extraction, src, text, today)
            readings.append(reader.read())
            warnings += reader.warnings

    fields: dict[str, dict] = {}
    for key in FIELDS:
        candidates = [r[key] for r in readings if key in r]
        if key == "description" and copy.strip():  # 說明一律用文案原文，不用模型寫的
            candidates = [Candidate(copy.strip(), "文案原文")]
        if key == "registration_url" and qr_urls:
            # QR code 是解碼出來的，比模型從圖上讀的網址可靠
            candidates = [c for c in candidates if c.src != POSTER] + [Candidate(url, QR_CODE, url) for url in qr_urls]
        if candidates:
            fields[key] = _merge(key, candidates)

    if contains_pii(fields.get("description", {}).get("value")):
        warnings.append(
            {"field": "description", "message": "活動說明含聯絡資訊，發布後所有人都看得到，請確認要不要保留"}
        )
    return {
        "fields": fields,
        "missing_fields": [k for k in REQUIRED if k not in fields],
        "conflicts": [k for k, v in fields.items() if "conflict" in v],
        "warnings": warnings,
    }
