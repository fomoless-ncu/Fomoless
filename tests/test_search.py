"""驗證標籤查詢與未指定標籤時的行為。"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.activity_query import ActivityQuery, QUERY_PROMPT
from shared.models import TAG_CATALOG


def test_query_accepts_catalog_tags():
    query = ActivityQuery(period="this_week", tags=["講座", "抽獎"])
    assert query.tags == ["講座", "抽獎"]


def test_query_drops_unknown_tags_instead_of_failing():
    # LLM 回了目錄外的標籤時，略過那個標籤，不讓整個查詢失敗
    query = ActivityQuery(period="this_week", tags=["講座", "自創標籤", "講座"])
    assert query.tags == ["講座"]


def test_query_normalizes_half_width_slash():
    query = ActivityQuery(period="this_week", tags=["AI/科技"])
    assert query.tags == ["AI／科技"]


def test_query_still_rejects_wrong_tag_types():
    with pytest.raises(ValidationError):
        ActivityQuery(period="this_week", tags="講座")


def test_prompt_includes_current_catalog():
    assert set(TAG_CATALOG).issubset(QUERY_PROMPT.splitlines())


@pytest.mark.parametrize(
    ("conditions", "expected"),
    [
        ({"tags": ["講座", "抽獎"]}, ["職涯分享"]),
        ({"tags": ["講座", "抽獎"], "tag_match": "any"}, ["職涯分享", "國際交流", "創作體驗"]),
        ({"tags": ["講座"], "host": "管理學院"}, ["國際交流"]),
        ({}, ["職涯分享", "國際交流", "創作體驗", "迎新活動"]),
    ],
)
def test_search_events_filters_each_session(monkeypatch, conditions, expected):
    import search

    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    events = [
        {"title": "職涯分享", "host": "文學院", "tags": ["講座", "抽獎"]},
        {"title": "國際交流", "host": "管理學院", "tags": ["講座"], "activity_id": "1"},
        {"title": "創作體驗", "host": "管理學院", "tags": ["抽獎"], "activity_id": "1"},
        {"title": "迎新活動"},
    ]

    def find_events(query_time, *, period):
        assert query_time == now
        assert period == "next_week"
        return events

    monkeypatch.setattr(search, "find_events_this_week", find_events)
    query = ActivityQuery(period="next_week", **conditions)
    assert [event["title"] for event in search.search_events(query, now)] == expected


def test_perk_tags_can_match_existing_perk_text():
    from search import filter_events

    matching = {"title": "職涯分享", "tags": ["講座"], "perks": "提供便當及抽獎"}
    denied = {"title": "國際交流", "tags": ["講座", "抽獎"], "perks": "不提供抽獎"}
    untagged = {"title": "校園講座", "perks": "提供便當及抽獎"}
    query = ActivityQuery(period="this_week", tags=["講座", "抽獎"])

    assert filter_events([matching, denied, untagged], query) == [matching]


@pytest.mark.parametrize(
    ("tag", "event", "expected"),
    [
        # 「無抽獎券」是在講憑證，不是沒有抽獎
        ("抽獎", {"tags": ["抽獎"], "perks": "現場抽獎，無抽獎券者可補領"}, True),
        ("抽獎", {"tags": ["抽獎"], "perks": "本場無抽獎"}, False),
        # 舊場次還沒貼「餐點」標籤，從福利文字的同義詞找
        ("餐點", {"perks": "前 50 名送便當"}, True),
        ("餐點", {"perks": "不提供便當"}, False),
        # 要自己付錢的餐點不算福利
        ("餐點", {"perks": "便當需自費 80 元"}, False),
        ("餐點", {"tags": ["餐點"]}, True),
    ],
)
def test_perk_tag_matching(tag, event, expected):
    from search import _event_has_tag

    assert _event_has_tag(event, tag) is expected
