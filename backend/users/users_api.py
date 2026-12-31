"""使用者設定 API：訂閱標籤與推播開關（#136）、收藏活動（#139）。要帶 LINE 登入的 ID token。

  GET /me/subscriptions   讀取自己的設定
  PUT /me/subscriptions   整批覆寫 {"subscriptions": [...], "notifications_enabled": true}
  GET /me/favorites       收藏的活動 {"event_ids": [...], "reminders": true}；reminders 是活動前一天會不會提醒
  PUT /me/favorites/{event_id}   收藏或取消 {"favorite": true}，回傳同上

log 只記路徑、筆數與錯誤類型，不記 LINE userId 或 token。
"""

from __future__ import annotations

import base64
import json
import logging
import os
from datetime import datetime
from functools import lru_cache

import boto3

from shared.line_login import LoginRequired, line_user_id
from shared.models import VALID_SUBSCRIPTION_KEYS, now_taipei
from shared.users import UserStore

logger = logging.getLogger()
logger.setLevel(logging.INFO)


class BadRequest(Exception):
    """送來的設定格式不對。"""


class EventNotFound(Exception):
    """要收藏的活動不存在或已下架。"""


@lru_cache(maxsize=1)
def _store() -> UserStore:
    return UserStore(boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"]))


def _body(event: dict):
    raw = event.get("body") or ""
    try:
        return json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
    except ValueError:
        raise BadRequest from None


def _parse_settings(event: dict) -> tuple[set[str], bool]:
    body = _body(event)
    try:
        keys, enabled = body["subscriptions"], body["notifications_enabled"]
    except (KeyError, TypeError):
        raise BadRequest from None
    if (
        not isinstance(enabled, bool)
        or not isinstance(keys, list)
        or any(not isinstance(key, str) or key not in VALID_SUBSCRIPTION_KEYS for key in keys)
    ):
        raise BadRequest
    return set(keys), enabled


def _set_favorite(event: dict, line_id: str, now: datetime) -> None:
    event_id = event["pathParameters"]["event_id"]
    body = _body(event)
    favorite = body.get("favorite") if isinstance(body, dict) else None
    if favorite is False:
        _store().remove_favorite(line_id, event_id, now)  # 活動下架了也要能取消
    elif favorite is True:
        events = boto3.resource("dynamodb").Table(os.environ["EVENTS_TABLE"])
        activity = events.get_item(Key={"event_id": event_id}).get("Item")
        if not activity or activity["status"] != "published":
            raise EventNotFound
        _store().add_favorite(line_id, event_id, activity["start_at"], now)
    else:
        raise BadRequest
    logger.info("Favorite saved: favorite=%s", favorite)


def _response(status: int, payload: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _error(status: int, code: str, message: str) -> dict:
    return _response(status, {"error": {"code": code, "message": message}})


def handler(event, context):
    """API Gateway HTTP API（payload 2.0）的進入點。"""
    route = event.get("routeKey", "")
    try:
        line_id = line_user_id(event, os.environ["LINE_LOGIN_CHANNEL_ID"])
        now = now_taipei()
        if route == "PUT /me/subscriptions":
            keys, enabled = _parse_settings(event)
            _store().save(line_id, keys, enabled, now)
            logger.info("Subscriptions saved: count=%d enabled=%s", len(keys), enabled)
        if route == "PUT /me/favorites/{event_id}":
            _set_favorite(event, line_id, now)
        settings = _store().settings(line_id, now)
        if route.endswith(("/me/favorites", "/me/favorites/{event_id}")):
            reminders = os.environ.get("PUSH_ENABLED") == "true" and settings.notifications_enabled
            return _response(200, {"event_ids": _store().favorites(line_id, now), "reminders": reminders})
        return _response(
            200,
            {
                "subscriptions": settings.subscriptions,
                "notifications_enabled": settings.notifications_enabled,
                "registered": settings.registered,
            },
        )
    except LoginRequired:
        return _error(401, "login_required", "請先用 LINE 登入")
    except BadRequest:
        return _error(400, "invalid_input", "設定格式不正確，請重新整理頁面")
    except EventNotFound:
        return _error(404, "not_found", "這個活動已經下架，無法收藏")
    except Exception as exc:
        # 不用 logger.exception：例外訊息可能帶有 LINE userId
        logger.error("Users API failed: %s %s", route, type(exc).__name__)
        return _error(500, "internal_error", "伺服器發生錯誤，請稍後再試")
