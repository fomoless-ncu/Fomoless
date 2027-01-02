"""每週推播（#138）。資料表用 moto，LINE 用假的。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from linebot.v3.messaging import ApiException, Configuration
from test_my_subscriptions import activity
from test_users_api import ALICE, BOB, table  # noqa: F401

import line_push
import weekly_push
from shared.users import UserStore
from week import TAIPEI

CONTEXT = SimpleNamespace(get_remaining_time_in_millis=lambda: 800_000)


@pytest.fixture
def line(table, monkeypatch):  # noqa: F811
    """假的 LINE：記下收到的推播；fail 是 {收件者: 要回的狀態碼}。"""
    fake = SimpleNamespace(sent=[], keys=[], fail={})

    def push(self, request, x_line_retry_key, _request_timeout):
        fake.keys.append(x_line_retry_key)
        if status := fake.fail.get(request.to):
            raise ApiException(status=status, reason=f"detail {request.to}")
        fake.sent.append((request.to, request.messages[0].text))

    monkeypatch.setattr(line_push.MessagingApi, "push_message", push)
    monkeypatch.setattr(weekly_push, "get_line_config", lambda: Configuration(access_token="test"))
    monkeypatch.setattr(weekly_push, "get_user_store", lambda: UserStore(table))
    monkeypatch.setattr(weekly_push, "_writer", lambda: None)
    events = [activity("便當之夜", ["餐點"]), activity("路跑", ["運動"])]
    monkeypatch.setattr(weekly_push, "find_events_this_week", lambda now: events)
    fake.store = UserStore(table)
    return fake


def subscribe(line, user, *tags, enabled=True):
    line.store.save(user, set(tags), enabled, datetime.now(TAIPEI))


def run():
    return weekly_push.handler({}, CONTEXT)["sent"]


def test_everyone_gets_only_what_they_subscribed(line):
    subscribe(line, ALICE, "餐點")
    subscribe(line, BOB, "運動", "抽獎")
    assert run() == 2
    texts = dict(line.sent)
    assert "便當之夜" in texts[ALICE] and "路跑" not in texts[ALICE]
    assert "路跑" in texts[BOB] and "便當之夜" not in texts[BOB]


def test_skips_people_without_matches_or_who_opted_out_or_blocked(line):
    subscribe(line, ALICE, "抽獎")
    subscribe(line, BOB, "餐點", enabled=False)
    blocked = "U" + "c" * 32
    subscribe(line, blocked, "餐點")
    line.store.set_blocked(blocked, True, datetime.now(TAIPEI))
    assert run() == 0 and line.sent == []


def test_retry_only_reaches_people_who_have_not_received_it(line, caplog):
    subscribe(line, ALICE, "餐點")
    subscribe(line, BOB, "餐點")
    line.fail = {BOB: 500}
    with pytest.raises(RuntimeError, match="incomplete"):  # 讓 Lambda 重試
        run()
    line.fail = {}
    assert run() == 1
    assert sorted(user for user, _ in line.sent) == [ALICE, BOB]
    assert run() == 0
    assert BOB not in caplog.text


def test_message_accepted_before_a_crash_is_not_sent_again(line, monkeypatch):
    """已經送出、還沒記錄就當掉：重試用同一個 key，LINE 回 409，視為已送達。"""
    subscribe(line, ALICE, "餐點")
    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(UserStore, "mark_weekly_push", lambda *args: 1 / 0)
        run()
    line.fail = {ALICE: 409}
    assert run() == 1
    assert len(line.sent) == 1 and len(set(line.keys)) == 1


def test_sends_again_next_week(line, monkeypatch):
    subscribe(line, ALICE, "餐點")
    run()

    class NextWeek(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=7)

    monkeypatch.setattr(weekly_push, "datetime", NextWeek)
    later = activity("便當之夜", ["餐點"], start_at=(datetime.now(TAIPEI) + timedelta(days=9)).isoformat(), end_at=None)
    monkeypatch.setattr(weekly_push, "find_events_this_week", lambda now: [later])
    assert run() == 1
    assert len(set(line.keys)) == 2


def test_stops_without_retrying_when_quota_is_used_up(line, caplog):
    subscribe(line, ALICE, "餐點")
    subscribe(line, BOB, "餐點")
    line.fail = {ALICE: 429, BOB: 429}
    assert run() == 0
    assert len(line.keys) == 1 and "quota" in caplog.text


def test_same_tags_share_one_ai_call(line, monkeypatch):
    calls = []
    real = weekly_push.generate_push
    monkeypatch.setattr(weekly_push, "generate_push", lambda *a, **k: calls.append(1) or real(*a, **k))
    subscribe(line, ALICE, "餐點", "運動")
    subscribe(line, BOB, "運動", "餐點")
    assert run() == 2 and len(calls) == 1
