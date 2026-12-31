"""收藏活動與前一天提醒（#139）。資料表用 moto，LINE 用假的。"""

import json
from datetime import datetime, timedelta

import boto3
import pytest
import users_api
from linebot.v3.messaging import ApiException, Configuration
from test_users_api import ALICE, BOB, save, table  # noqa: F401
from test_weekly_push import CONTEXT

import event_reminders
import line_push
import search
from shared.seed import create_local_table
from shared.users import UserStore
from week import TAIPEI

TOMORROW = (datetime.now(TAIPEI) + timedelta(days=1)).replace(hour=19, minute=0, second=0, microsecond=0)


@pytest.fixture
def events(table, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EVENTS_TABLE", "events")
    monkeypatch.setattr(search, "EVENTS_TABLE", "events")
    dynamodb = boto3.resource("dynamodb")
    create_local_table(dynamodb, "events")
    return dynamodb.Table("events")


@pytest.fixture
def line(table, events, monkeypatch):  # noqa: F811
    sent, status = [], {}

    def push(self, request, x_line_retry_key, _request_timeout):
        if request.to in status:
            raise ApiException(status=status[request.to])
        sent.append((request.to, request.messages[0].text))

    monkeypatch.setattr(line_push.MessagingApi, "push_message", push)
    monkeypatch.setattr(event_reminders, "get_line_config", lambda: Configuration(access_token="test"))
    monkeypatch.setattr(event_reminders, "get_user_store", lambda: UserStore(table))
    monkeypatch.setattr(event_reminders, "FRONTEND_URL", "https://site.example")
    sent_and_status = type("Line", (), {"sent": sent, "status": status})
    return sent_and_status


def put_event(events, event_id, start=TOMORROW, status="published", **changes):
    events.put_item(
        Item={
            "event_id": event_id,
            "title": f"活動 {event_id}",
            "status": status,
            "month": f"{start:%Y-%m}",
            "start_at": start.isoformat(),
            "location": "國鼎",
            **changes,
        }
    )


def call(method, path="", body=None, token="alice-token"):
    result = users_api.handler(
        {
            "routeKey": f"{method} /me/favorites" + ("/{event_id}" if path else ""),
            "pathParameters": {"event_id": path},
            "headers": {"authorization": f"Bearer {token}"},
            "body": json.dumps(body),
        },
        None,
    )
    return result["statusCode"], json.loads(result["body"])


def favorite(event_id, on=True, token="alice-token"):
    return call("PUT", event_id, {"favorite": on}, token)


def remind():
    return event_reminders.handler({}, CONTEXT)["sent"]


def test_favorite_and_unfavorite(events):
    put_event(events, "a")
    assert call("GET") == (200, {"event_ids": [], "reminders": False})
    assert favorite("a")[1]["event_ids"] == ["a"]
    assert favorite("a")[1]["event_ids"] == ["a"]  # 重按結果相同
    assert call("GET", token="bob-token")[1]["event_ids"] == []
    events.delete_item(Key={"event_id": "a"})  # 下架後還是能取消
    assert favorite("a", False) == (200, {"event_ids": [], "reminders": False})


def test_rejects_bad_requests(events):
    put_event(events, "draft", status="draft")
    assert favorite("missing")[0] == favorite("draft")[0] == 404
    assert favorite("draft", "yes")[0] == call("PUT", "draft", [])[0] == 400
    assert favorite("draft", token="expired")[0] == 401


def test_favorites_and_subscriptions_do_not_affect_each_other(events, monkeypatch):
    monkeypatch.setenv("PUSH_ENABLED", "true")
    put_event(events, "a")
    favorite("a")
    now = datetime.now(TAIPEI)
    store = UserStore(boto3.resource("dynamodb").Table("users"))
    assert not store.settings(ALICE, now).registered  # 訂閱頁才會保留瀏覽器裡之前選的標籤
    assert save(["餐點"], enabled=False)[1]["registered"]
    favorite("a")
    assert not store.settings(ALICE, now).notifications_enabled
    assert call("GET")[1] == {"event_ids": ["a"], "reminders": False}
    save(["餐點"])
    assert call("GET")[1] == {"event_ids": ["a"], "reminders": True}


def test_one_message_the_day_before_and_only_once(events, line):
    put_event(events, "a")
    put_event(events, "b", TOMORROW + timedelta(hours=1))
    put_event(events, "later", TOMORROW + timedelta(days=1))
    for event_id in ("a", "b", "later"):
        favorite(event_id)
    favorite("b", token="bob-token")
    assert remind() == 2
    texts = dict(line.sent)
    assert "活動 a\n19:00｜國鼎\nhttps://site.example/events/#event/a" in texts[ALICE]
    assert "活動 b" in texts[ALICE] and "later" not in texts[ALICE]
    assert "活動 a" not in texts[BOB]
    assert remind() == 0
    assert call("GET")[1]["event_ids"] == ["a", "b", "later"]  # 提醒過還是收藏


def test_no_reminder_when_cancelled_unfavorited_opted_out_or_blocked(events, line):
    for event_id in ("cancelled", "removed", "undone", "ok"):
        put_event(events, event_id)
    for event_id in ("cancelled", "removed", "undone"):
        favorite(event_id)
    put_event(events, "cancelled", status="cancelled")
    events.delete_item(Key={"event_id": "removed"})
    favorite("undone", False)
    favorite("ok", token="bob-token")
    store = UserStore(boto3.resource("dynamodb").Table("users"))
    store.set_blocked(BOB, True, datetime.now(TAIPEI))
    assert remind() == 0
    store.set_blocked(BOB, False, datetime.now(TAIPEI))
    save([], enabled=False, token="bob-token")
    assert remind() == 0 and line.sent == []


def test_ongoing_exhibition_is_not_tomorrows_event(events, line):
    started = TOMORROW - timedelta(days=5)
    put_event(events, "expo", started, end_at=(TOMORROW + timedelta(days=5)).isoformat())
    favorite("expo")
    assert remind() == 0


def test_failure_is_retried_without_repeating_others(events, line, caplog):
    put_event(events, "a")
    favorite("a")
    favorite("a", token="bob-token")
    line.status[BOB] = 500
    with pytest.raises(RuntimeError, match="incomplete"):
        remind()
    line.status.clear()
    assert remind() == 1
    assert sorted(user for user, _ in line.sent) == [ALICE, BOB]
    assert BOB not in caplog.text


def test_stops_without_retrying_when_quota_is_used_up(events, line):
    put_event(events, "a")
    favorite("a")
    line.status[ALICE] = 429
    assert remind() == 0


def test_long_lists_stay_within_the_message_limit():
    many = [{"event_id": str(i), "title": "長" * 100, "start_at": TOMORROW.isoformat()} for i in range(40)]
    text = event_reminders.reminder_text(many)
    assert len(text) < 5000 and "還有 30 場" in text
