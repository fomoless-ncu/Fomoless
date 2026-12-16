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


# ---------------------------------------------------------------------
# #47 開放報名中與新上架
# ---------------------------------------------------------------------
NOW = datetime(2026, 12, 4, 4, 0, tzinfo=timezone.utc)   # 台北 12/4 12:00


def open_event(**overrides):
    """報名中、還有名額、報名期間包含現在的場次。"""
    event = {
        "title": "開放報名", "registration_method": "portal", "registration_status": "open",
        "capacity": 50, "registered_count": 10,
        "registration_start": "2026-11-20T12:00:00+08:00",
        "registration_end": "2026-12-10T12:00:00+08:00",
    }
    event.update(overrides)
    return event


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (open_event(), True),
        (open_event(registration_status="closed"), False),
        (open_event(registration_status="full"), False),
        (open_event(registration_status="not_started"), False),
        # 狀態是爬蟲當時的值：名額已滿或截止時間已過，就算還寫 open 也不算
        (open_event(registered_count=50), False),
        (open_event(registration_end="2026-12-04T11:59:00+08:00"), False),
        (open_event(registration_start="2026-12-05T12:00:00+08:00"), False),
        # 免報名可以直接參加
        ({"title": "免報名", "registration_method": "none"}, True),
        # 爬蟲找不到報名按鈕時也標 none：明確截止或額滿的仍要排除
        ({"title": "免報名但已截止", "registration_method": "none", "registration_status": "closed"}, False),
        ({"title": "免報名但已額滿", "registration_method": "none", "capacity": 50, "registered_count": 50}, False),
        ({"title": "免報名但截止時間已過", "registration_method": "none",
          "registration_end": "2026-12-04T11:59:00+08:00"}, False),
        # 沒有狀態時，要有明確的報名期間才算
        (open_event(registration_status=None), True),
        (open_event(registration_status=None, registration_end=None), False),
        ({"title": "資訊不足", "registration_method": "portal"}, False),
        # 沒有時區的時間當成台灣時間；壞掉的時間當成沒有
        (open_event(registration_end="2026-12-04T11:00:00"), False),
        (open_event(registration_end="明天截止"), True),
        # 名額未知不算額滿
        (open_event(capacity=None), True),
    ],
)
def test_is_registration_open(event, expected):
    from search import is_registration_open

    assert is_registration_open(event, NOW) is expected


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        ("2026-12-03T09:00:00+08:00", True),
        ("2026-11-27T12:00:00+08:00", True),    # 剛好 7 天
        ("2026-11-27T11:59:00+08:00", False),   # 超過 7 天
        (None, False),
        ("壞掉的時間", False),
    ],
)
def test_is_newly_listed(created_at, expected):
    from search import is_newly_listed

    assert is_newly_listed({"created_at": created_at}, NOW) is expected


def test_filter_events_combines_registration_and_listing():
    from search import filter_events

    events = [
        open_event(title="新且開放", created_at="2026-12-02T10:00:00+08:00"),
        open_event(title="舊但開放", created_at="2026-11-01T10:00:00+08:00"),
        open_event(title="新但截止", created_at="2026-12-02T10:00:00+08:00", registration_status="closed"),
    ]

    def titles(**conditions):
        return [e["title"] for e in filter_events(events, ActivityQuery(period="upcoming", **conditions), NOW)]

    assert titles(registration_open=True) == ["新且開放", "舊但開放"]
    assert titles(newly_listed=True) == ["新且開放", "新但截止"]
    assert titles(registration_open=True, newly_listed=True) == ["新且開放"]
    assert titles() == ["新且開放", "舊但開放", "新但截止"]    # 沒指定就不限


def test_upcoming_queries_30_days_across_months_and_all_pages(monkeypatch):
    """接下來 30 天會跨月，每個月都要查；同一個月分頁時要接著讀完。"""
    from unittest.mock import Mock

    import search

    now = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc)   # 12/20～1/18
    table = Mock()
    table.query.side_effect = [
        {"Items": [{"title": "十二月第一頁", "start_at": "2026-12-21T10:00:00+08:00"}], "LastEvaluatedKey": {"k": 1}},
        {"Items": [{"title": "十二月第二頁", "start_at": "2026-12-22T10:00:00+08:00"}]},
        {"Items": [{"title": "一月", "start_at": "2027-01-18T10:00:00+08:00"}]},
    ]
    monkeypatch.setattr(search, "EVENTS_TABLE", "test-events")
    monkeypatch.setattr(search.boto3, "resource", lambda *_: Mock(Table=lambda name: table))

    events = search.find_events_this_week(now, period="upcoming")

    assert [e["title"] for e in events] == ["十二月第一頁", "十二月第二頁", "一月"]
    calls = table.query.call_args_list
    assert len(calls) == 3
    assert calls[1].kwargs["ExclusiveStartKey"] == {"k": 1}
    # 上界是第 30 天的最後一秒
    condition = calls[2].kwargs["KeyConditionExpression"].get_expression()
    low, high = condition["values"][1].get_expression()["values"][1:]
    assert (low, high) == ("2026-12-20T00:00:00+08:00", "2027-01-18T23:59:59+08:00")
