"""訂閱設定 API（backend/users/、shared/users.py、shared/line_login.py）。用 moto 模擬 AWS，LINE 用假的。"""

import io
import json
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

import boto3
import pytest
import users_api
from boto3.dynamodb.conditions import Key
from moto import mock_aws

import shared.line_login as line_login
from shared.models import VALID_SUBSCRIPTION_KEYS, now_taipei
from shared.seed import create_local_users_table
from shared.users import UserStore

ALICE, BOB = "U" + "a" * 32, "U" + "b" * 32
TOKENS = {"alice-token": ALICE, "bob-token": BOB}


@pytest.fixture
def table(monkeypatch):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": "ap-east-2",
        "USERS_TABLE": "users",
        "LINE_LOGIN_CHANNEL_ID": "1234567890",
    }.items():
        monkeypatch.setenv(name, value)

    def fake_line(request, timeout):
        form = parse_qs(request.data.decode())
        user = TOKENS.get(form["id_token"][0])
        if user is None or form["client_id"] != ["1234567890"]:
            raise HTTPError(request.full_url, 400, "Bad Request", {}, None)
        return io.BytesIO(json.dumps({"sub": user, "aud": "1234567890"}).encode())

    monkeypatch.setattr(line_login, "urlopen", fake_line)
    with mock_aws():
        users_api._store.cache_clear()
        dynamodb = boto3.resource("dynamodb")
        create_local_users_table(dynamodb, "users")
        yield dynamodb.Table("users")
    users_api._store.cache_clear()


def call(method, body=None, token="alice-token"):
    result = users_api.handler(
        {
            "routeKey": f"{method} /me/subscriptions",
            "headers": {"authorization": f"Bearer {token}"} if token else {},
            "body": json.dumps(body) if body is not None else None,
        },
        None,
    )
    return result["statusCode"], json.loads(result["body"])


def save(keys, enabled=True, token="alice-token"):
    return call("PUT", {"subscriptions": keys, "notifications_enabled": enabled}, token)


def test_first_visit_has_no_settings_and_stores_nothing(table):
    assert call("GET") == (200, {"subscriptions": [], "notifications_enabled": True, "registered": False})
    assert table.scan()["Items"] == []


def test_saved_settings_follow_the_line_account(table):
    save(["餐點", "職涯成長:講座"])
    save(["抽獎"], token="bob-token")
    status, body = call("GET")
    assert status == 200 and body["registered"]
    assert set(body["subscriptions"]) == {"餐點", "職涯成長:講座"}
    assert call("GET", token="bob-token")[1]["subscriptions"] == ["抽獎"]


def test_save_replaces_previous_settings(table):
    save(["餐點", "抽獎"])
    created = next(i for i in table.scan()["Items"] if i["SK"] == "PROFILE")["created_at"]
    status, body = save(["餐點", "運動"], enabled=False)
    assert status == 200 and set(body["subscriptions"]) == {"餐點", "運動"}
    assert body["notifications_enabled"] is False
    items = table.scan()["Items"]
    assert len(items) == 4  # 對照項、主檔、兩個訂閱
    assert next(i for i in items if i["SK"] == "PROFILE")["created_at"] == created


def test_can_save_every_tag_and_clear_them(table):
    assert len(save(sorted(VALID_SUBSCRIPTION_KEYS))[1]["subscriptions"]) == 36
    assert save([])[1]["subscriptions"] == []


def test_tag_index_finds_subscribers(table):
    save(["餐點"])
    save(["餐點"], token="bob-token")
    found = table.query(IndexName="TagSubscriptionIndex", KeyConditionExpression=Key("GSI1PK").eq("TAG#餐點"))
    assert found["Count"] == 2


def test_no_name_or_picture_is_stored(table):
    save(["餐點"])
    profile = next(i for i in table.scan()["Items"] if i["SK"] == "PROFILE")
    assert set(profile) == {
        *("PK", "SK", "entity_type", "user_id", "line_id", "notifications_enabled"),
        *("notification_frequency", "created_at", "updated_at"),
    }


def test_two_first_saves_at_once_share_one_account(table, monkeypatch):
    store = UserStore(table)
    save(["餐點"])
    monkeypatch.setattr(store, "_link", lambda line_id, now: None)  # 兩個請求都先看到「還沒有帳號」
    store.save(ALICE, {"抽獎"}, True, now_taipei())
    assert len({i["user_id"] for i in table.scan()["Items"]}) == 1


def test_blocking_keeps_data_for_30_days_and_unblocking_restores_it(table):
    save(["餐點", "運動"], enabled=False)
    store, now = UserStore(table), now_taipei()
    store.set_blocked(ALICE, True, now)
    assert {i["expires_at"] for i in table.scan()["Items"]} == {int((now + timedelta(days=30)).timestamp())}
    store.set_blocked(ALICE, False, now)
    assert not any("expires_at" in i for i in table.scan()["Items"])
    assert call("GET")[1]["notifications_enabled"] is False  # 使用者自己關掉的推播不會被打開


def test_blocking_without_an_account_stores_nothing(table):
    UserStore(table).set_blocked(ALICE, True, now_taipei())
    assert table.scan()["Items"] == []


def test_expiring_account_keeps_expiring_and_expired_one_starts_over(table):
    save(["餐點"])
    now = now_taipei()

    def expire(at):
        table.update_item(
            Key={"PK": f"LINE#{ALICE}", "SK": "LINK"},
            UpdateExpression="SET expires_at = :at",
            ExpressionAttributeValues={":at": int(at.timestamp())},
        )

    expire(now + timedelta(days=30))
    save(["抽獎"])
    assert all("expires_at" in i for i in table.scan()["Items"])
    expire(now - timedelta(minutes=1))  # TTL 最多會晚兩天才真的刪除
    assert call("GET")[1]["registered"] is False
    assert save(["運動"])[1]["subscriptions"] == ["運動"]


@pytest.mark.parametrize("token", [None, "", "forged-token"])
def test_requires_a_token_verified_by_line(table, token):
    assert call("GET", token=token)[0] == 401
    assert save(["餐點"], token=token)[0] == 401
    assert table.scan()["Items"] == []


def test_requires_login_when_channel_is_not_configured(table, monkeypatch):
    monkeypatch.setenv("LINE_LOGIN_CHANNEL_ID", "")
    assert call("GET")[0] == 401


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"subscriptions": ["餐點"]},
        {"subscriptions": "餐點", "notifications_enabled": True},
        {"subscriptions": ["講座"], "notifications_enabled": True},  # 兩區共用的形式一定要帶區塊
        {"subscriptions": ["自創標籤"], "notifications_enabled": True},
        {"subscriptions": [["餐點"]], "notifications_enabled": True},
        {"subscriptions": [], "notifications_enabled": "yes"},
    ],
)
def test_rejects_invalid_settings(table, body):
    assert call("PUT", body)[0] == 400
    assert table.scan()["Items"] == []


def test_line_outage_is_not_reported_as_logged_out(table, monkeypatch, caplog):
    def down(request, timeout):
        raise URLError("alice-token 連線失敗")

    monkeypatch.setattr(line_login, "urlopen", down)
    status, body = call("GET")
    assert status == 500 and body["error"]["code"] == "internal_error"
    assert "alice-token" not in caplog.text


def test_logs_never_contain_line_user_id(table, caplog):
    caplog.set_level("INFO")
    save(["餐點"])
    assert "count=1" in caplog.text
    assert ALICE not in caplog.text and "alice-token" not in caplog.text and "餐點" not in caplog.text
