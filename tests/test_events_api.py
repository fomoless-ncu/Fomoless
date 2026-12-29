"""LIFF 唯讀活動 API（backend/webhook/events_api.py）：路由、參數驗證、欄位白名單。不連 AWS。"""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

import events_api

NOW = datetime(2026, 12, 9, 4, tzinfo=UTC)

EVENTS = [
    {
        "event_id": "a1",
        "title": "職涯講座",
        "host": "職涯中心",
        "start_at": "2026-12-10T14:00:00+08:00",
        "tags": ["講座"],
        "description": "很長的內文",
        "poster_key": "posters/0123456789abcdef.webp",
        "content_hash": "x",
        "views": Decimal("12"),
        "capacity": Decimal("50"),
        "learning_passport_hours": [{"category": "生活知能", "hours": Decimal("1.5")}],
        "status": "published",
    },
    {
        "event_id": "b2",
        "title": "程式工作坊",
        "host": "資工系",
        "start_at": "2026-12-11T10:00:00+08:00",
        "tags": ["AI／科技"],
        "status": "published",
    },
]


def call(route, *, query=None, path=None):
    resp = events_api.handler({"routeKey": route, "queryStringParameters": query, "pathParameters": path}, None)
    return resp["statusCode"], resp["headers"], json.loads(resp["body"])


@pytest.fixture
def fake_find(monkeypatch):
    calls = []

    def find(now, *, period):
        calls.append(period)
        return EVENTS

    monkeypatch.setattr(events_api, "find_events_this_week", find)
    return calls


def test_list_defaults_to_this_week_and_caches(fake_find):
    status, headers, body = call("GET /events")
    assert status == 200
    assert fake_find == ["this_week"]
    assert body["count"] == 2
    assert [e["event_id"] for e in body["events"]] == ["a1", "b2"]
    assert "max-age=300" in headers["Cache-Control"]


def test_list_hides_internal_fields_and_description(fake_find):
    _, _, body = call("GET /events")
    first = body["events"][0]
    for hidden in ("content_hash", "views", "status", "description"):
        assert hidden not in first
    assert first["poster_key"] == "posters/0123456789abcdef.webp"
    # Decimal 轉成 JSON 數字
    assert first["capacity"] == 50
    assert first["learning_passport_hours"][0]["hours"] == 1.5


def test_list_filters_by_any_tag(fake_find):
    _, _, body = call("GET /events", query={"tags": "講座,AI/科技"})
    assert body["tags"] == ["講座", "AI／科技"]  # 半形斜線正規化，同 LINE Bot
    assert body["count"] == 2
    _, _, body = call("GET /events", query={"tags": "講座"})
    assert [e["event_id"] for e in body["events"]] == ["a1"]


def test_block_prefixed_subscription_tags(fake_find):
    _, _, body = call("GET /events", query={"tags": "職涯成長:講座"})
    assert body["tags"] == ["講座"]
    assert [e["event_id"] for e in body["events"]] == ["a1"]


def test_list_all_tags_mode(fake_find):
    _, _, body = call("GET /events", query={"tags": "講座,AI／科技", "tag_match": "all"})
    assert body["count"] == 0
    _, _, body = call("GET /events", query={"tags": "講座", "tag_match": "all"})
    assert [e["event_id"] for e in body["events"]] == ["a1"]


def test_tag_filter_keeps_start_time_order(monkeypatch):
    """網頁依時間排；符合比較多標籤的場次不會被移到前面（只有 LINE 依符合數排）。"""
    events = [{**EVENTS[0], "tags": ["講座"]}, {**EVENTS[1], "tags": ["講座", "AI／科技"]}]
    monkeypatch.setattr(events_api, "find_events_this_week", lambda *_, **__: events)
    _, _, body = call("GET /events", query={"tags": "講座,AI／科技"})
    assert [e["event_id"] for e in body["events"]] == ["a1", "b2"]


def test_unknown_tags_are_ignored(fake_find):
    _, _, body = call("GET /events", query={"tags": "不存在的標籤"})
    assert body["tags"] == []
    assert body["count"] == 2


@pytest.mark.parametrize("query", [{"period": "last_year"}, {"period": "unsupported"}, {"tag_match": "some"}])
def test_list_rejects_bad_params(fake_find, query):
    status, headers, body = call("GET /events", query=query)
    assert status == 400
    assert body["error"]["code"] == "invalid_query"
    assert "Cache-Control" not in headers
    assert fake_find == []


def test_list_passes_period(fake_find):
    call("GET /events", query={"period": "upcoming"})
    assert fake_find == ["upcoming"]


def test_build_query_flags():
    q = events_api.build_query({"open": "1", "new": "true"})
    assert q.registration_open is True and q.newly_listed is True
    q = events_api.build_query({"open": "0"})
    assert q.registration_open is None and q.newly_listed is None


class FakeTable:
    def __init__(self, item):
        self.item = item
        self.keys = []

    def get_item(self, Key):
        self.keys.append(Key)
        return {"Item": self.item} if self.item else {}


@pytest.fixture
def fake_table(monkeypatch):
    def install(item):
        table = FakeTable(item)
        monkeypatch.setattr(events_api, "EVENTS_TABLE", "fomoless-test-events")
        monkeypatch.setattr(
            events_api.boto3, "resource", lambda name: type("R", (), {"Table": lambda self, n: table})()
        )
        return table

    return install


def test_get_event_returns_description(fake_table):
    table = fake_table(EVENTS[0])
    status, _, body = call("GET /events/{event_id}", path={"event_id": "a1"})
    assert status == 200
    assert table.keys == [{"event_id": "a1"}]
    assert body["event"]["description"] == "很長的內文"
    assert "content_hash" not in body["event"]


@pytest.mark.parametrize("item", [None, {**EVENTS[0], "status": "draft"}])
def test_get_event_hides_missing_and_drafts(fake_table, item):
    fake_table(item)
    status, _, body = call("GET /events/{event_id}", path={"event_id": "a1"})
    assert status == 404
    assert body["error"]["code"] == "not_found"


@pytest.mark.parametrize("event_id", ["", "a/b", "x" * 81, "a b"])
def test_get_event_rejects_bad_ids(fake_table, event_id):
    table = fake_table(EVENTS[0])
    status, _, _ = call("GET /events/{event_id}", path={"event_id": event_id})
    assert status == 400
    assert table.keys == []


def test_unknown_route_and_errors(monkeypatch):
    assert call("POST /events")[0] == 404

    def boom(now, *, period):
        raise RuntimeError("dynamodb down")

    monkeypatch.setattr(events_api, "find_events_this_week", boom)
    status, _, body = call("GET /events")
    assert status == 500
    assert "dynamodb" not in json.dumps(body)


# ---------------------------------------------------------------------
# registration_state：後端算好的報名狀態
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"registration_status": "open", "capacity": 50, "registered_count": 32}, "open"),
        # 人數已滿：不採信過時的 open
        ({"registration_status": "open", "capacity": 50, "registered_count": 50}, "full"),
        ({"registration_status": "full"}, "full"),
        # 額滿但候補還有位子
        ({"registration_status": "full", "waitlist_capacity": 10, "waitlist_count": 3}, "waitlist"),
        (
            {
                "capacity": Decimal("50"),
                "registered_count": Decimal("50"),
                "waitlist_capacity": Decimal("10"),
                "waitlist_count": Decimal("10"),
            },
            "full",
        ),
        ({"registration_status": "full", "waitlist_capacity": 10}, "waitlist"),  # 沒有候補人數視為 0
        ({"registration_status": "full", "waitlist_capacity": 0}, "full"),
        ({"registration_status": "closed"}, "closed"),
        # 報名截止時間已過，就算狀態還寫 open 或額滿可候補也算截止
        ({"registration_status": "open", "registration_end": "2026-12-08T23:59:00+08:00"}, "closed"),
        (
            {"registration_status": "full", "waitlist_capacity": 10, "registration_end": "2026-12-08T23:59:00+08:00"},
            "closed",
        ),
        ({"registration_status": "not_started"}, "not_started"),
        (
            {"registration_start": "2026-12-20T09:00:00+08:00", "registration_end": "2026-12-25T09:00:00+08:00"},
            "not_started",
        ),
        ({"registration_start": "2026-12-01T09:00:00+08:00", "registration_end": "2026-12-25T09:00:00+08:00"}, "open"),
        ({"registration_method": "none"}, "open"),  # 免報名，前端看 registration_method 顯示
        ({}, "unknown"),
        ({"registration_method": "portal"}, "unknown"),
    ],
)
def test_registration_state(fields, expected):
    assert events_api.registration_state(fields, NOW) == expected


def test_registration_state_matches_open_filter():
    """state=open 的場次，跟 LINE Bot「開放報名中」查詢（?open=1）結果一致。"""
    from search import is_registration_open

    samples = [
        {"registration_status": s, "capacity": c, "registered_count": r, "registration_method": m}
        for s in (None, "open", "closed", "full", "not_started")
        for c, r in ((None, None), (50, 10), (50, 50))
        for m in (None, "portal", "none")
    ]
    for event in samples:
        assert (events_api.registration_state(event, NOW) == "open") == is_registration_open(event, NOW), event


def test_list_and_detail_include_registration_state(fake_find, fake_table):
    _, _, body = call("GET /events")
    assert all("registration_state" in e for e in body["events"])
    fake_table({**EVENTS[0], "registration_status": "full", "waitlist_capacity": 5, "waitlist_count": 1})
    _, _, body = call("GET /events/{event_id}", path={"event_id": "a1"})
    assert body["event"]["registration_state"] == "waitlist"


# ---------------------------------------------------------------------------
# ?now=：dev 可以模擬日期（期末看學期中的畫面），prod 一律用真實時間
# ---------------------------------------------------------------------------
@pytest.fixture
def capture_now(monkeypatch):
    seen = []

    def find(now, *, period):
        seen.append(now)
        return []

    monkeypatch.setattr(events_api, "find_events_this_week", find)
    return seen


def test_now_param_simulates_date_on_dev(capture_now, monkeypatch):
    monkeypatch.setenv("STAGE", "dev")
    status, _, _ = call("GET /events", query={"period": "upcoming", "now": "2026-09-30"})
    assert status == 200
    assert capture_now == [datetime(2026, 9, 30, tzinfo=events_api.TAIPEI)]


def test_now_param_is_ignored_on_prod(capture_now, monkeypatch):
    monkeypatch.setenv("STAGE", "prod")
    call("GET /events", query={"now": "2026-09-30"})
    assert capture_now[0].year == datetime.now(UTC).year
    assert capture_now[0] > datetime(2026, 10, 1, tzinfo=UTC)


def test_now_param_rejects_bad_format(capture_now, monkeypatch):
    monkeypatch.setenv("STAGE", "dev")
    status, _, body = call("GET /events", query={"now": "9/30"})
    assert status == 400 and body["error"]["code"] == "invalid_query"
    assert capture_now == []


def test_now_param_changes_registration_state_in_detail(fake_table, monkeypatch):
    """詳情頁的報名狀態也用模擬日期判斷：10/15 截止的活動，9/30 看是可報名，現在看是已截止。"""
    monkeypatch.setenv("STAGE", "dev")
    fake_table(
        {
            "event_id": "c3",
            "title": "期中講座",
            "host": "職涯中心",
            "status": "published",
            "start_at": "2026-10-20T14:00:00+08:00",
            "registration_method": "portal",
            "registration_start": "2026-09-01T09:00:00+08:00",
            "registration_end": "2026-10-15T17:00:00+08:00",
        }
    )
    _, _, real = call("GET /events/{event_id}", path={"event_id": "c3"})
    _, _, sim = call("GET /events/{event_id}", path={"event_id": "c3"}, query={"now": "2026-09-30"})
    assert real["event"]["registration_state"] == "closed"
    assert sim["event"]["registration_state"] == "open"
