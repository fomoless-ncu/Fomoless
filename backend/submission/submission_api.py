"""主辦方投稿 API（#49）：文案 → AI 預填 → 存草稿 → 送審。不用登入，送出後由團隊審核。

  POST /submissions/poster-url    取得海報上傳網址（瀏覽器直接傳到 S3）
  POST /submissions/prefill       從文案預填表單，不儲存任何資料
  POST /submissions               存草稿，回傳 submission_id 與 edit_token
  GET／PUT /submissions/{id}      讀取／更新草稿（標頭 X-Edit-Token）
  POST /submissions/{id}/submit   送出審核
  POST /submissions/{id}/cancel   申請取消已發布的活動，同樣要審核

log 只記路徑、筆數與錯誤類型，不記文案、欄位內容或錯誤訊息全文。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from notify import notify_reviewers
from poster import MAX_POSTER_BYTES, POSTER_TYPES, PosterError, to_jpeg
from prefill import build_prefill
from pydantic import ValidationError
from store import EDITABLE_STATES, SubmissionError, SubmissionStore, expand

from llm.factory import create_host_extractor
from shared.models import (
    LEARNING_PASSPORT_CATEGORIES,
    Event,
    RegistrationMethod,
    RegistrationStatus,
    Source,
    Status,
    make_event_id,
    now_taipei,
)
from shared.privacy import redact_pii

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_COPY_CHARS = 3000  # 文案原文會存成活動說明，和 Event.description 的上限一致
MAX_TAGS = 10
MAX_SESSIONS = 20  # 含第一場；核准時全部放在同一個交易，上限 100 筆
UPLOAD_SECONDS = 300
POSTER_VIEW_SECONDS = 600  # 投稿頁顯示已存海報的網址
DAILY_LIMITS = {"upload": 200, "prefill": 200, "create": 200, "poster": 200}  # 全站每日上限，控制 AI 與儲存費用
CLIENT_DAILY_LIMIT = 40  # 每個來源 IP、每種動作；校園網路多人共用 IP，不能太低
POSTER_KEY = re.compile(r"^uploads/[0-9a-f]{32}\.(?:jpg|png|webp)$")
SUBMISSION_ID = re.compile(r"^[0-9a-f]{32}$")
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

# 主辦方可以填的欄位；其他 Event 欄位（status、source、contact_email…）一律由程式決定
EDITABLE = (
    "title",
    "host",
    "speaker",
    "start_at",
    "end_at",
    "location",
    "mode",
    "tags",
    "learning_passport_hours",
    "perks",
    "registration_url",
    "description",
)


@lru_cache(maxsize=1)
def _store() -> SubmissionStore:
    return SubmissionStore(boto3.resource("dynamodb").Table(os.environ["SUBMISSIONS_TABLE"]))


@lru_cache(maxsize=1)
def _s3():
    # 指定區域端點：預設的全域網址會讓瀏覽器上傳被重新導向，CORS 就會失敗
    region = os.environ["AWS_REGION"]
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
            connect_timeout=2,
            read_timeout=5,
            retries={"total_max_attempts": 2},
        ),
    )


@lru_cache(maxsize=2)
def _get_secret(name: str) -> str:
    """本機用環境變數，部署後讀 Parameter Store。"""
    env_name = {"azure-openai-api-key": "AZURE_OPENAI_API_KEY", "gemini-api-key": "GEMINI_API_KEY"}[name]
    if value := os.getenv(env_name, "").strip():
        return value
    ssm = boto3.client("ssm", config=Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1}))
    return ssm.get_parameter(Name=f"{os.environ['SSM_PREFIX']}/{name}", WithDecryption=True)["Parameter"]["Value"]


def _use_client_quota(action: str, client: str, now: datetime) -> None:
    """先算個別來源的次數，避免一個人用完全站額度。只存雜湊，兩天後刪除。"""
    digest = hashlib.sha256(f"{now:%Y-%m-%d}|{client}".encode()).hexdigest()[:32]
    _store().use_quota(f"{action}#{digest}", CLIENT_DAILY_LIMIT, now)


def _bad_request(message: str, fields: list[dict] | None = None) -> SubmissionError:
    return SubmissionError(400, "invalid_input", message, fields)


# ---------------------------------------------------------------------------
# 海報與預填
# ---------------------------------------------------------------------------
def create_poster_url(body: dict, client: str, now: datetime) -> dict:
    content_type = body.get("content_type")
    if not isinstance(content_type, str) or content_type not in POSTER_TYPES:
        raise _bad_request("海報只接受 JPG、PNG、WebP")
    _use_client_quota("upload", client, now)
    _store().use_quota("upload", DAILY_LIMITS["upload"], now)
    key = f"uploads/{secrets.token_hex(16)}.{POSTER_TYPES[content_type]}"
    # 用 presigned POST 而不是 PUT：只有 POST 能由 S3 強制檢查檔案大小
    form = _s3().generate_presigned_post(
        os.environ["SUBMISSION_BUCKET"],
        key,
        Fields={"Content-Type": content_type},
        Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, MAX_POSTER_BYTES]],
        ExpiresIn=UPLOAD_SECONDS,
    )
    return {"poster_key": key, "url": form["url"], "fields": form["fields"]}


def _poster_key(body: dict, current: str | None = None) -> str | None:
    key = body.get("poster_key")
    if key is None or key == current:
        return current if key else None
    if not isinstance(key, str) or not POSTER_KEY.match(key):
        raise _bad_request("海報編號格式錯誤")
    return key


def _load_poster(key: str) -> bytes:
    try:
        body = _s3().get_object(Bucket=os.environ["SUBMISSION_BUCKET"], Key=key)["Body"]
    except ClientError as exc:
        # 函式沒有列出 bucket 的權限，物件不存在時 S3 會回 403 而不是 404
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied", "403"):
            raise _bad_request("找不到上傳的海報，請重新上傳") from None
        raise
    try:
        return to_jpeg(body.read(MAX_POSTER_BYTES + 1))
    except PosterError as exc:
        raise _bad_request(str(exc)) from exc


def _keep_poster(key: str | None, client: str, now: datetime, current: str | None = None) -> str | None:
    """存草稿時把海報重新編碼到新位置，回傳新的編號。

    上傳網址 5 分鐘內可以重複使用；直接用原檔，審核後還能被換成別的內容。
    重新編碼也會去掉照片的拍攝地點等資訊。
    """
    if key is None or key == current:
        return key
    # 每次都會重新編碼並多存一個檔案，更新草稿也要限制次數
    _use_client_quota("poster", client, now)
    _store().use_quota("poster", DAILY_LIMITS["poster"], now)
    kept = f"posters/{secrets.token_hex(16)}.jpg"
    _s3().put_object(Bucket=os.environ["SUBMISSION_BUCKET"], Key=kept, Body=_load_poster(key), ContentType="image/jpeg")
    return kept


def prefill(body: dict, client: str, now: datetime) -> dict:
    copy = body.get("copy")
    if not isinstance(copy, str) or not copy.strip():
        raise _bad_request("請先貼上活動文案")
    if len(copy) > MAX_COPY_CHARS:
        raise _bad_request(f"文案最多 {MAX_COPY_CHARS} 字")
    _use_client_quota("prefill", client, now)
    _store().use_quota("prefill", DAILY_LIMITS["prefill"], now)
    redacted = redact_pii(copy) or ""
    extraction = None
    try:
        extraction = create_host_extractor(_get_secret).from_copy(redacted)
    except Exception as exc:
        logger.warning("Prefill extraction failed: %s", type(exc).__name__)
    result = build_prefill(copy=copy, redacted_copy=redacted, extraction=extraction, today=now.date())
    result["ai_failed"] = extraction is None
    if extraction is None:
        result["warnings"].append({"field": None, "message": "AI 這次讀不到文案，可以再試一次，或直接自己填"})
    logger.info("Prefill done: fields=%d ai=%s", len(result["fields"]), extraction is not None)
    return result


# ---------------------------------------------------------------------------
# 草稿與送審
# ---------------------------------------------------------------------------
def _field_errors(exc: ValidationError) -> list[dict]:
    """轉成表單看得懂的中文；不回傳 pydantic 訊息，裡面可能帶有輸入內容。"""
    errors = []
    for error in exc.errors():
        kind, context = error["type"], error.get("ctx", {})
        field = str(error["loc"][0]) if error["loc"] else "end_at"  # 整筆檢查只剩「結束早於開始」會走到
        if kind == "missing" or (kind == "string_too_short"):
            message = "必填"
        elif kind == "string_too_long":
            message = f"最多 {context['max_length']} 字"
        elif kind == "too_long":
            message = f"最多 {context['max_length']} 個"
        elif not error["loc"]:
            message = "不能早於開始時間"
        else:
            message = "格式不正確"
        errors.append({"field": field, "message": message})
    return errors


def _parse_sessions(body: dict, first: Event, known: set[str]) -> tuple[list[Event], list[dict]]:
    """其他場次：只有時間和地點不同，沒填地點就跟第一場一樣。回傳（場次, 錯誤）。"""
    rows = body.get("sessions") or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise _bad_request("場次資料格式錯誤")
    if len(rows) >= MAX_SESSIONS:
        return [], [{"field": "sessions", "message": f"加上第一場最多 {MAX_SESSIONS} 場"}]
    events, errors = [], []
    for number, row in enumerate(rows, 2):
        # 只認這份投稿自己的場次編號，改時間後網址才不變；其他的當作新場次
        event_id = row.get("event_id")
        if not isinstance(event_id, str) or event_id not in known:
            event_id = make_event_id(Source.HOST_SUBMISSION, secrets.token_hex(16))
        known = known - {event_id}
        try:
            events.append(
                Event.model_validate(
                    first.model_dump()
                    | {
                        "event_id": event_id,
                        "start_at": row.get("start_at"),
                        "end_at": row.get("end_at") or None,
                        "location": row.get("location") or first.location,
                    }
                )
            )
        except ValidationError as exc:
            problem = _field_errors(exc)[0]
            name = {"start_at": "開始時間", "end_at": "結束時間", "location": "地點"}.get(problem["field"], "")
            errors.append({"field": "sessions", "message": f"第 {number} 場{name}{problem['message']}"})
    return events, errors


def _parse_draft(body: dict, event_id: str, now: datetime, item: dict | None = None) -> tuple[list[Event], str]:
    """回傳（所有場次, 聯絡 email）；item 是修改前的投稿。"""
    data, email = body.get("event"), body.get("submitter_email")
    if not isinstance(data, dict) or set(data) - set(EDITABLE):
        raise _bad_request("活動資料格式錯誤")
    errors = []
    if not isinstance(email, str) or len(email) > 100 or not EMAIL.match(email.strip()):
        errors.append({"field": "submitter_email", "message": "格式不正確"})
    values = {key: value for key, value in data.items() if value not in (None, "", [])}
    if "mode" not in values:  # Event 預設是實體，漏填會變成錯誤資訊
        errors.append({"field": "mode", "message": "必填"})
    event = None
    try:
        event = Event.model_validate(
            values
            | {
                "event_id": event_id,
                "activity_id": event_id,  # 同一份投稿的場次共用
                "source": Source.HOST_SUBMISSION,
                "status": Status.DRAFT,
                "registration_method": RegistrationMethod.EXTERNAL
                if "registration_url" in values
                else RegistrationMethod.NONE,
                # 有給連結就是開放報名；不設定的話，詳細頁不會出現「去報名」
                "registration_status": RegistrationStatus.OPEN if "registration_url" in values else None,
                "created_at": now,
                "updated_at": now,
            }
        )
    except ValidationError as exc:
        errors += _field_errors(exc)
    events = []
    if event:
        published = {e["event_id"] for e in (item or {}).get("published") or []}
        saved = {e["event_id"] for e in (item or {}).get("sessions") or []}
        sessions, problems = _parse_sessions(body, event, (published | saved) - {event_id})
        events = [event, *sessions]
        errors += problems
        if len(event.tags) > MAX_TAGS:  # 學習護照類別會自動加進標籤，Event 只檢查加入前的數量
            errors.append({"field": "tags", "message": f"加上學習護照類別後最多 {MAX_TAGS} 個"})
        if any(h.category not in LEARNING_PASSPORT_CATEGORIES or h.hours <= 0 for h in event.learning_passport_hours):
            errors.append({"field": "learning_passport_hours", "message": "類別或時數不正確"})
        # 進行中的活動可以投稿：有結束時間就看結束時間。已發布的場次辦完了，還是可以改其他場
        past = [(e.end_at or e.start_at) <= now for e in events]
        for number, (e, is_past) in enumerate(zip(events, past, strict=True), 1):
            if is_past and (all(past) or e.event_id not in published):
                if number == 1:
                    errors.append({"field": "end_at" if e.end_at else "start_at", "message": "已經過了"})
                else:
                    errors.append({"field": "sessions", "message": f"第 {number} 場已經過了"})
    if errors or event is None:
        raise _bad_request("有欄位需要修改", errors)
    return events, email.strip()  # type: ignore[union-attr]


def create_draft(body: dict, client: str, now: datetime) -> dict:
    store = _store()
    submission_id, event_id = store.new_id()
    events, email = _parse_draft(body, event_id, now)
    key = _poster_key(body)
    _use_client_quota("create", client, now)
    store.use_quota("create", DAILY_LIMITS["create"], now)
    poster_key = _keep_poster(key, client, now)
    token = store.create(submission_id, events, email, poster_key, now)
    return {
        "submission_id": submission_id,
        "edit_token": token,
        "state": "draft",
        "poster_key": poster_key,
        "sessions": _public_sessions(events),
    }


def update_draft(item: dict, body: dict, client: str, now: datetime) -> dict:
    if item["state"] not in EDITABLE_STATES:
        raise SubmissionError(409, "invalid_state", "審核中或已取消的投稿不能修改")
    events, email = _parse_draft(body, item["event"]["event_id"], now, item)
    current = item.get("poster_key")
    poster_key = _keep_poster(_poster_key(body, current), client, now, current)
    _store().update(item, events, email, poster_key, now)
    return {
        "submission_id": item["submission_id"],
        "state": "draft",
        "poster_key": poster_key,
        "sessions": _public_sessions(events),
    }


def _poster_view_url(key: str) -> str:
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": os.environ["SUBMISSION_BUCKET"], "Key": key},
        ExpiresIn=POSTER_VIEW_SECONDS,
    )


def _public_sessions(events: list[Event]) -> list[dict]:
    """第一場以外的場次。地點跟第一場一樣就不回傳，之後改第一場的地點才會一起改。"""
    sessions = [e.model_dump(mode="json", include={"event_id", "start_at", "end_at", "location"}) for e in events[1:]]
    return [s | {"location": None if s["location"] == events[0].location else s["location"]} for s in sessions]


def _public_draft(item: dict) -> dict:
    events = expand(item["event"], item.get("sessions") or [])
    event = events[0].model_dump(mode="json", include=set(EDITABLE))
    return {
        "submission_id": item["submission_id"],
        "state": item["state"],
        "event": event,
        "sessions": _public_sessions(events),
        "submitter_email": item["submitter_email"],
        "poster_key": item.get("poster_key"),
        "poster_url": _poster_view_url(item["poster_key"]) if item.get("poster_key") else None,
        "review_note": item.get("review_note"),
        "event_id": item["event"]["event_id"] if item.get("published") else None,  # 發布後才有活動頁
        "cancel": item.get("cancel", False),
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _response(status: int, payload: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _body(event: dict) -> dict:
    raw = event.get("body") or "{}"
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw)
        body = json.loads(raw)
    except ValueError:
        raise _bad_request("內容不是有效的 JSON") from None
    if not isinstance(body, dict):
        raise _bad_request("內容不是有效的 JSON")
    return body


def _route(event: dict, now: datetime) -> tuple[int, dict]:
    route = event.get("routeKey", "")
    client = event.get("requestContext", {}).get("http", {}).get("sourceIp", "")
    if route == "POST /submissions/poster-url":
        return 200, create_poster_url(_body(event), client, now)
    if route == "POST /submissions/prefill":
        return 200, prefill(_body(event), client, now)
    if route == "POST /submissions":
        return 201, create_draft(_body(event), client, now)

    submission_id = (event.get("pathParameters") or {}).get("submission_id", "")
    token = (event.get("headers") or {}).get("x-edit-token", "")  # HTTP API 的標頭名稱一律小寫
    if not SUBMISSION_ID.match(submission_id) or not token:
        raise SubmissionError(404, "not_found", "找不到這份投稿")
    store = _store()
    item = store.get_owned(submission_id, token)
    if route == "GET /submissions/{submission_id}":
        return 200, _public_draft(item)
    if route == "PUT /submissions/{submission_id}":
        return 200, update_draft(item, _body(event), client, now)
    if route == "POST /submissions/{submission_id}/submit":
        if store.submit(item, now):
            notify_reviewers()
        return 200, {"submission_id": submission_id, "state": "submitted"}
    if route == "POST /submissions/{submission_id}/cancel":
        if store.submit(item, now, cancel=True):
            notify_reviewers()
        return 200, {"submission_id": submission_id, "state": "submitted"}
    raise SubmissionError(404, "not_found", "沒有這個路徑")


def handler(event, context):
    """API Gateway HTTP API（payload 2.0）的進入點。"""
    try:
        status, payload = _route(event, now_taipei())
        return _response(status, payload)
    except SubmissionError as exc:
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.fields:
            error["fields"] = exc.fields
        return _response(exc.status, {"error": error})
    except Exception as exc:
        # 不用 logger.exception：例外訊息可能帶有投稿內容
        logger.error("Submission API failed: %s %s", event.get("routeKey", ""), type(exc).__name__)
        return _response(500, {"error": {"code": "internal_error", "message": "伺服器發生錯誤，請稍後再試"}})
