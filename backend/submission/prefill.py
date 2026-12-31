"""把文案的擷取結果轉成表單預填值（#49）。原則：事實要能在原文找到才預填。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from dates import (
    CHINESE_DIGITS,
    has_end_time,
    parse_date,
    parse_end_time,
    parse_start_date,
    parse_time,
    weekday_mismatch,
)

from llm.host_submission import SELECTABLE_TAGS, HostExtraction
from shared.models import LEARNING_PASSPORT_CATEGORIES, TAIPEI
from shared.privacy import MASK, contains_pii

MAX_PREFILL_TAGS = 5
# 和 Event 的欄位長度一致；超過多半是抄錯段落，留給主辦方填
TEXT_LIMITS = {"title": 120, "host": 60, "speaker": 100, "location": 120, "perks": 200}
# 模型抄主辦單位時，有時會連欄位名稱一起抄
_HOST_LABEL = re.compile(r"^(?:主辦|承辦)(?:單位)?(?:\s*[:：]\s*|\s+)")


class Candidate(NamedTuple):
    value: Any
    evidence: str | None = None


def _normalize(text: str) -> str:
    """比對用：全形半形、大小寫、空白的差異都不算不同。"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _states_hours(evidence: str, hours: float) -> bool:
    """依據裡有寫這個時數：「2小時」或「兩小時」。"""
    if re.search(rf"(?<![\d.]){re.escape(f'{hours:g}')}(?![\d.])", evidence):
        return True
    words = "".join(word for word, number in CHINESE_DIGITS.items() if number == hours)
    return bool(words) and bool(re.search(rf"(?<![{''.join(CHINESE_DIGITS)}])[{words}]個?小時", evidence))


def web_url(value: str) -> str | None:
    """只接受 http(s) 網址。"""
    value = value.strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or any(c.isspace() for c in value):
        return None
    return value


class _Reader:
    """讀擷取結果。text 是模型看到的文案（個資已遮蔽）。"""

    def __init__(self, extraction: HostExtraction, text: str, today: date):
        self.data, self.today = extraction, today
        self.copy, self.text = text, _normalize(text)
        self.warnings: list[dict] = []

    def quoted(self, value: str | None) -> str | None:
        """原文裡找不到的片段（模型改寫或編造）與被遮蔽的個資都丟掉。"""
        value = (value or "").strip()
        if not value or MASK in value or _normalize(value) not in self.text:
            return None
        return value

    def _warn(self, field: str, message: str) -> None:
        self.warnings.append({"field": field, "message": f"文案{message}"})

    def _times(self) -> dict[str, Candidate]:
        raw_date, raw_time = self.quoted(self.data.start_date), self.quoted(self.data.start_time)
        raw_end_date = self.quoted(self.data.end_date)
        day, year_unsure = (
            parse_start_date(raw_date, raw_end_date, self.today, self.copy) if raw_date else (None, False)
        )
        clock = parse_time(raw_time) if raw_time else None
        other = self.quoted(self.data.other_session)
        if other and _normalize(other) not in _normalize(f"{raw_date or ''}{raw_time or ''}"):
            self._warn("start_at", f"好像不只一個場次（還有「{other}」），這裡只填一場，請確認時間")
        if day is None or raw_date is None:
            if raw_date or raw_time:
                self._warn("start_at", f"寫「{raw_date or raw_time}」，看不出完整日期，請自己填")
            return {}
        if weekday_mismatch(raw_date, day):
            self._warn("start_at", f"寫「{raw_date}」，但 {day:%Y/%m/%d} 不是那個星期，請確認日期")
        elif year_unsure:
            self._warn("start_at", f"沒寫年份，先當作 {day:%Y/%m/%d}，請確認年份")
        if clock is None or raw_time is None:
            self._warn("start_at", f"只看得出日期 {day:%Y/%m/%d}，請補上開始時間")
            return {}
        start = datetime.combine(day, clock, TAIPEI)
        found = {"start_at": Candidate(start.isoformat(), f"{raw_date} {raw_time}")}

        raw_end = self.quoted(self.data.end_time) or (raw_time if has_end_time(raw_time) else None)
        end_day = parse_date(raw_end_date, day) if raw_end_date else day
        same_day_start: time | None = clock if end_day == day else None
        end_clock = parse_end_time(raw_end, same_day_start) if raw_end else None
        if end_day and end_clock:
            end = datetime.combine(end_day, end_clock, TAIPEI)
            if end >= start:
                found["end_at"] = Candidate(end.isoformat(), raw_end)
            else:
                self._warn("end_at", "的結束時間早於開始時間，請自己填")
        # 進行中的活動（例如展期一個月的書展）可以投稿，所以看的是最後一天
        if (end_day or day) < self.today:
            self._warn("start_at", f"的日期 {day:%Y/%m/%d} 已經過了，請確認年份")
        return found

    def read(self) -> dict[str, Candidate]:
        found = self._times()
        for key, limit in TEXT_LIMITS.items():
            value = self.quoted(getattr(self.data, key))
            if value and key == "host":
                value = _HOST_LABEL.sub("", value)
            if value and len(value) <= limit:
                found[key] = Candidate(value, value)
        if (url := self.quoted(self.data.registration_url)) and web_url(url):
            found["registration_url"] = Candidate(url, url)
        if self.data.mode and (evidence := self.quoted(self.data.mode.evidence)):
            found["mode"] = Candidate(self.data.mode.value, evidence)

        tags = {t.tag: e for t in self.data.tags if t.tag in SELECTABLE_TAGS and (e := self.quoted(t.evidence))}
        if tags:
            found["tags"] = Candidate(list(tags)[:MAX_PREFILL_TAGS], "、".join(dict.fromkeys(tags.values())))

        hours, evidences = [], []
        for entry in self.data.learning_passport_hours:
            evidence = self.quoted(entry.evidence)
            # 時數會影響畢業門檻：數字和類別都要出現在依據裡
            if (
                evidence
                and entry.category in LEARNING_PASSPORT_CATEGORIES
                and 0 < entry.hours <= 100
                and _states_hours(_normalize(evidence), entry.hours)
                and _normalize(entry.category) in _normalize(evidence)
            ):
                hours.append({"category": entry.category, "hours": entry.hours})
                evidences.append(evidence)
        if hours:
            found["learning_passport_hours"] = Candidate(hours, "、".join(evidences))
        return found


def build_prefill(*, copy: str, redacted_copy: str, extraction: HostExtraction | None, today: date) -> dict:
    """回傳 fields（每欄 value、evidence）與 warnings；extraction 是 None 代表 AI 沒讀成功。"""
    fields: dict[str, Candidate] = {}
    warnings: list[dict] = []
    if extraction is not None:
        reader = _Reader(extraction, redacted_copy, today)
        fields = reader.read()
        warnings = reader.warnings
    fields["description"] = Candidate(copy.strip())  # 說明一律用文案原文，不用模型寫的
    if contains_pii(copy):
        warnings.append(
            {"field": "description", "message": "活動說明含聯絡資訊，發布後所有人都看得到，請確認要不要保留"}
        )
    return {"fields": {key: value._asdict() for key, value in fields.items()}, "warnings": warnings}
