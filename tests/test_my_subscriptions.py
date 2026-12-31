"""「我的訂閱」與封鎖／解除封鎖（#137）。使用者資料表用假的，存取本身在 test_users_api.py 測。"""

import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from test_chat_inputs import GROUP, first_text
from test_lambda_local import USER_ID, local_services, signed_event  # noqa: F401

import app
from shared.users import Settings
from week import TAIPEI

SOON = (datetime.now(TAIPEI) + timedelta(days=2)).replace(hour=19, minute=0, second=0, microsecond=0)


def activity(title: str, tags: list[str], **changes) -> dict:
    return {
        "event_id": title,
        "title": title,
        "status": "published",
        "start_at": SOON.isoformat(),
        "end_at": (SOON + timedelta(hours=2)).isoformat(),
        "tags": tags,
        **changes,
    }


@pytest.fixture
def store(monkeypatch):
    fake = Mock()
    fake.settings.return_value = Settings(["餐點", "職涯成長:講座"], registered=True)
    monkeypatch.setattr(app, "get_user_store", lambda: fake)
    monkeypatch.setattr(app, "FRONTEND_URL", "https://web.example")
    return fake


def show(monkeypatch, *events: dict) -> None:
    monkeypatch.setattr(app, "find_events_this_week", lambda now: list(events))


def sent(local_services) -> dict:  # noqa: F811
    return local_services["messaging"].return_value.reply_message.call_args.args[0].messages[0].to_dict()


@pytest.mark.parametrize("text", ["我的訂閱", "我的訂閱？"])
def test_lists_only_activities_matching_my_tags(local_services, store, monkeypatch, text):  # noqa: F811
    show(
        monkeypatch,
        activity("有便當的活動", ["餐點"]),
        activity("職涯講座", ["講座", "職涯"]),
        activity("電影講座", ["講座"]),
        activity("額滿的活動", ["餐點"], registration_status="full"),
    )
    app.handler(signed_event(text), None)
    store.settings.assert_called_once()
    assert store.settings.call_args.args[0] == USER_ID
    messages = local_services["messaging"].return_value.reply_message.call_args.args[0].messages
    shown = json.dumps(messages[-1].to_dict(), ensure_ascii=False)
    assert "有便當的活動" in shown and "職涯講座" in shown
    assert "電影講座" not in shown and "額滿的活動" not in shown


def test_links_to_the_tag_page_before_subscribing(local_services, store, monkeypatch):  # noqa: F811
    store.settings.return_value = Settings()
    show(monkeypatch, activity("有便當的活動", ["餐點"]))
    app.handler(signed_event("我的訂閱"), None)
    button = sent(local_services)["contents"]["footer"]["contents"][0]
    assert button["action"]["uri"] == "https://web.example/subscription/"


def test_says_so_when_nothing_matches(local_services, store, monkeypatch):  # noqa: F811
    show(monkeypatch, activity("電影講座", ["講座"]))
    app.handler(signed_event("我的訂閱"), None)
    assert "目前沒有" in first_text(local_services)


def test_database_failure_still_replies(local_services, store, caplog):  # noqa: F811
    store.settings.side_effect = RuntimeError(f"secret {USER_ID}")
    app.handler(signed_event("我的訂閱"), None)
    assert "暫時無法查詢" in first_text(local_services)
    assert USER_ID not in caplog.text


def test_never_shows_personal_subscriptions_in_a_group(local_services, store):  # noqa: F811
    app.handler(signed_event("@FomoLess 我的訂閱", source=GROUP, mention=(0, 9)), None)
    assert "一對一" in first_text(local_services)
    store.settings.assert_not_called()


def test_blocking_marks_data_for_deletion_without_replying(local_services, store):  # noqa: F811
    app.handler(signed_event("", type="unfollow"), None)
    assert store.set_blocked.call_args.args[:2] == (USER_ID, True)
    local_services["messaging"].return_value.reply_message.assert_not_called()


def test_unblocking_restores_data_and_welcomes_even_if_that_fails(local_services, store):  # noqa: F811
    store.set_blocked.side_effect = RuntimeError
    app.handler(signed_event("", type="follow", follow={"isUnblocked": True}), None)
    assert store.set_blocked.call_args.args[:2] == (USER_ID, False)
    assert first_text(local_services) == app.WELCOME_TEXT
