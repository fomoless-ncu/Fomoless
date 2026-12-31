"""審核網頁的 API（#115）。要用 LINE 登入，而且在審核名單裡。

  GET  /review/submissions                 待審核的投稿，含所有欄位和海報
  POST /review/submissions/{id}/approve    核准並發布 {version}
  POST /review/submissions/{id}/reject     退回 {version, reason, spam?}

後兩個的回傳都有 email：通知信 sent（寄出）、failed（失敗）、off（沒設定寄件者）、
skipped（垃圾投稿，不寄）。
名單放在 Parameter Store 的 {SSM_PREFIX}/reviewers，一行一個人：「LINE userId 空格 名字」。
每次請求都重讀，把人移出名單後馬上失效。log 不記投稿內容、LINE userId 或錯誤訊息全文。
"""

from __future__ import annotations

import base64
import json
import logging
import os
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from notify import email_approved, email_cancelled, email_rejected
from review import Places, approve, event_fields, load_for_review, poster_link
from store import SubmissionError, SubmissionStore

from shared.line_login import LoginRequired, line_user_id
from shared.models import now_taipei

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_REASON_CHARS = 500


class NotReviewer(Exception):
    """登入了，但不在審核名單。"""


@lru_cache(maxsize=1)
def _store() -> SubmissionStore:
    return SubmissionStore(boto3.resource("dynamodb").Table(os.environ["SUBMISSIONS_TABLE"]))


@lru_cache(maxsize=1)
def _s3():
    region = os.environ["AWS_REGION"]
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def _places() -> Places:
    return Places(
        os.environ["EVENTS_TABLE"],
        os.environ["SUBMISSION_BUCKET"],
        os.environ["INGEST_BUCKET"],
        os.environ["FRONTEND_URL"],
    )


def _reviewer_name(line_id: str) -> str:
    """名單裡的名字；不在名單就丟 NotReviewer。"""
    try:
        parameter = boto3.client("ssm").get_parameter(Name=f"{os.environ['SSM_PREFIX']}/reviewers", WithDecryption=True)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ParameterNotFound":
            raise
        raise NotReviewer from None  # 還沒設定名單，誰都不能審
    for line in parameter["Parameter"]["Value"].splitlines():
        user, _, name = line.strip().partition(" ")
        if user == line_id and name.strip():  # 沒寫名字就記不了是誰審的，視為沒設定好
            return name.strip()
    raise NotReviewer


def _body(event: dict) -> dict:
    raw = event.get("body") or "{}"
    try:
        body = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("version"), str):
        raise SubmissionError(400, "invalid_input", "內容格式不正確")
    return body


def _pending(item: dict) -> dict:
    live, cancel = item.get("published") or [], item.get("cancel", False)
    return {
        "submission_id": item["submission_id"],
        "version": item["version"],
        "submitted_at": item["submitted_at"],
        "submitter_email": item["submitter_email"],
        "review_note": item.get("review_note"),  # 上次退回的原因
        # 申請取消時看線上的版本；草稿可能是改到一半的
        "event": event_fields(live[0], live[1:]) if cancel else event_fields(item["event"], item.get("sessions") or []),
        # 已發布過的才有，給審核者對照改了哪些欄位
        "published": event_fields(live[0], live[1:]) if live else None,
        "cancel": cancel,
        "poster_url": None if cancel else poster_link(_s3(), item, os.environ["SUBMISSION_BUCKET"]),
    }


def _route(event: dict) -> dict:
    route = event.get("routeKey", "")
    reviewer = _reviewer_name(line_user_id(event, os.environ["LINE_LOGIN_CHANNEL_ID"]))
    if route == "GET /review/submissions":
        return {"reviewer": reviewer, "submissions": [_pending(item) for item in _store().list_submitted()]}

    submission_id = (event.get("pathParameters") or {}).get("submission_id", "")
    body = _body(event)
    if route == "POST /review/submissions/{submission_id}/approve":
        item = load_for_review(_store(), submission_id, body["version"])
        published = approve(_store(), _s3(), item, _places(), reviewer, now_taipei())
        logger.info("Submission approved")
        info_url = str(published.info_url)
        cancel = item.get("cancel", False)
        notify = email_cancelled if cancel else email_approved
        return {
            "state": "cancelled" if cancel else "approved",
            "info_url": info_url,
            "email": notify(item["submitter_email"], published.title, info_url),
            "poster_missing": not cancel and bool(item.get("poster_key")) and published.poster_key is None,
        }
    if route == "POST /review/submissions/{submission_id}/reject":
        reason = body.get("reason")
        if not isinstance(reason, str) or not 0 < len(reason.strip()) <= MAX_REASON_CHARS:
            raise SubmissionError(400, "invalid_input", f"請填退回原因，最多 {MAX_REASON_CHARS} 字")
        item = load_for_review(_store(), submission_id, body["version"])
        _store().reject(item, reason.strip(), now_taipei(), reviewer=reviewer)
        logger.info("Submission rejected")
        # 垃圾投稿填的 email 可能是別人的，不寄信打擾
        spam = body.get("spam") is True
        email = "skipped" if spam else email_rejected(item, reason.strip())
        return {"state": "rejected", "email": email}
    raise SubmissionError(404, "not_found", "沒有這個路徑")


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
    try:
        return _response(200, _route(event))
    except LoginRequired:
        return _error(401, "login_required", "請先用 LINE 登入")
    except NotReviewer:
        return _error(403, "not_reviewer", "你不在審核名單裡")
    except SubmissionError as exc:
        return _error(exc.status, exc.code, exc.message)
    except Exception as exc:
        # 不用 logger.exception：例外訊息可能帶有投稿內容
        logger.error("Review API failed: %s %s", event.get("routeKey", ""), type(exc).__name__)
        return _error(500, "internal_error", "伺服器發生錯誤，請稍後再試")
