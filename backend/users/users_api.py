"""使用者設定 API（#136）：訂閱標籤與推播開關。要帶 LINE 登入的 ID token。

  GET /me/subscriptions   讀取自己的設定
  PUT /me/subscriptions   整批覆寫 {"subscriptions": [...], "notifications_enabled": true}

log 只記路徑、筆數與錯誤類型，不記 LINE userId 或 token。
"""

from __future__ import annotations

import base64
import json
import logging
import os
from functools import lru_cache

import boto3

from shared.line_login import LoginRequired, line_user_id
from shared.models import VALID_SUBSCRIPTION_KEYS, now_taipei
from shared.users import UserStore

logger = logging.getLogger()
logger.setLevel(logging.INFO)


class BadRequest(Exception):
    """送來的設定格式不對。"""


@lru_cache(maxsize=1)
def _store() -> UserStore:
    return UserStore(boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"]))


def _parse_settings(event: dict) -> tuple[set[str], bool]:
    raw = event.get("body") or ""
    try:
        body = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
        keys, enabled = body["subscriptions"], body["notifications_enabled"]
    except (ValueError, KeyError, TypeError):
        raise BadRequest from None
    if (
        not isinstance(enabled, bool)
        or not isinstance(keys, list)
        or any(not isinstance(key, str) or key not in VALID_SUBSCRIPTION_KEYS for key in keys)
    ):
        raise BadRequest
    return set(keys), enabled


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
        settings = _store().settings(line_id, now)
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
        return _error(400, "invalid_input", "訂閱設定格式不正確，請重新整理頁面")
    except Exception as exc:
        # 不用 logger.exception：例外訊息可能帶有 LINE userId
        logger.error("Users API failed: %s %s", route, type(exc).__name__)
        return _error(500, "internal_error", "伺服器發生錯誤，請稍後再試")
