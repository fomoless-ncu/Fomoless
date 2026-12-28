"""主辦方投稿 API（#49）：文案／海報 → AI 預填 → 存草稿 → 送審。不用登入，送出後由團隊審核。

  POST /submissions/poster-url    取得海報上傳網址（瀏覽器直接傳到 S3）
  POST /submissions/prefill       從文案和／或海報預填表單，不儲存任何資料
  POST /submissions               存草稿，回傳 submission_id 與 edit_token
  GET／PUT /submissions/{id}      讀取／更新草稿（標頭 X-Edit-Token）
  POST /submissions/{id}/submit   送出審核

log 只記路徑、筆數與錯誤類型，不記文案、欄位內容或錯誤訊息全文。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from poster import MAX_POSTER_BYTES, POSTER_TYPES, Poster, PosterError, read_poster
from prefill import build_prefill
from pydantic import ValidationError
from store import SubmissionError, SubmissionStore

from llm.client import ImageInput
from llm.factory import create_host_extractor
from shared.models import (
    LEARNING_PASSPORT_CATEGORIES,
    Event,
    RegistrationMethod,
    Source,
    Status,
    now_taipei,
)
from shared.privacy import redact_pii

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_COPY_CHARS = 3000  # 文案原文會存成活動說明，和 Event.description 的上限一致
MAX_TAGS = 10
UPLOAD_SECONDS = 300
DAILY_LIMITS = {"upload": 200, "prefill": 200, "create": 200}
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


def _bad_request(message: str, fields: list[dict] | None = None) -> SubmissionError:
    return SubmissionError(400, "invalid_input", message, fields)


# ---------------------------------------------------------------------------
# 海報與預填
# ---------------------------------------------------------------------------
def create_poster_url(body: dict, now: datetime) -> dict:
    content_type = body.get("content_type")
    if not isinstance(content_type, str) or content_type not in POSTER_TYPES:
        raise _bad_request("海報只接受 JPG、PNG、WebP")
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


def _poster_key(body: dict) -> str | None:
    key = body.get("poster_key")
    if key is None:
        return None
    if not isinstance(key, str) or not POSTER_KEY.match(key):
        raise _bad_request("海報編號格式錯誤")
    return key


def _load_poster(key: str) -> Poster:
    try:
        body = _s3().get_object(Bucket=os.environ["SUBMISSION_BUCKET"], Key=key)["Body"]
    except ClientError as exc:
        # 函式沒有列出 bucket 的權限，物件不存在時 S3 會回 403 而不是 404
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied", "403"):
            raise _bad_request("找不到上傳的海報，請重新上傳") from None
        raise
    try:
        return read_poster(body.read(MAX_POSTER_BYTES + 1))
    except PosterError as exc:
        raise _bad_request(str(exc)) from exc


def prefill(body: dict, now: datetime) -> dict:
    copy, key = body.get("copy") or "", _poster_key(body)
    if not isinstance(copy, str) or len(copy) > MAX_COPY_CHARS:
        raise _bad_request(f"文案最多 {MAX_COPY_CHARS} 字")
    if not copy.strip() and key is None:
        raise _bad_request("文案和海報至少要有一個")
    store = _store()
    store.use_quota("prefill", DAILY_LIMITS["prefill"], now)
    poster = _load_poster(key) if key else None
    redacted = redact_pii(copy) or ""

    # 兩個來源同時擷取：HTTP API 約 30 秒就逾時，一個接一個會來不及。各用自己的 client，互不影響。
    tasks = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        if copy.strip():
            tasks["文案"] = pool.submit(lambda: create_host_extractor(_get_secret).from_copy(redacted))
        if poster:
            image = ImageInput(poster.jpeg, "image/jpeg")
            tasks["海報"] = pool.submit(lambda: create_host_extractor(_get_secret).from_poster(image))

    results: dict[str, Any] = {}
    failed = []
    for source, task in tasks.items():
        try:
            results[source] = task.result()
        except Exception as exc:
            logger.warning("Prefill extraction failed: %s", type(exc).__name__)
            failed.append(source)

    result = build_prefill(
        copy=copy,
        redacted_copy=redacted,
        from_copy=results.get("文案"),
        from_poster=results.get("海報"),
        qr_urls=poster.qr_urls if poster else [],
        today=now.date(),
    )
    for source in failed:
        result["warnings"].append({"field": None, "message": f"AI 這次讀不到{source}，請自己填或稍後重試"})
    logger.info(
        "Prefill done: fields=%d conflicts=%d failed=%d", len(result["fields"]), len(result["conflicts"]), len(failed)
    )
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


def _parse_draft(body: dict, event_id: str, now: datetime) -> tuple[Event, str, str | None]:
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
                "source": Source.HOST_SUBMISSION,
                "status": Status.DRAFT,
                "registration_method": RegistrationMethod.EXTERNAL
                if "registration_url" in values
                else RegistrationMethod.NONE,
                "created_at": now,
                "updated_at": now,
            }
        )
    except ValidationError as exc:
        errors += _field_errors(exc)
    if event:
        if len(event.tags) > MAX_TAGS:  # 學習護照類別會自動加進標籤，Event 只檢查加入前的數量
            errors.append({"field": "tags", "message": f"加上學習護照類別後最多 {MAX_TAGS} 個"})
        if any(h.category not in LEARNING_PASSPORT_CATEGORIES or h.hours <= 0 for h in event.learning_passport_hours):
            errors.append({"field": "learning_passport_hours", "message": "類別或時數不正確"})
        if event.start_at <= now:
            errors.append({"field": "start_at", "message": "已經過了"})
    if errors or event is None:
        raise _bad_request("有欄位需要修改", errors)
    return event, email.strip(), _poster_key(body)  # type: ignore[union-attr]


def create_draft(body: dict, now: datetime) -> dict:
    store = _store()
    submission_id, event_id = store.new_id()
    event, email, poster_key = _parse_draft(body, event_id, now)
    store.use_quota("create", DAILY_LIMITS["create"], now)
    token = store.create(submission_id, event, email, poster_key, now)
    return {"submission_id": submission_id, "edit_token": token, "state": "draft"}


def _public_draft(item: dict) -> dict:
    event = Event.from_dynamo_item(item["event"]).model_dump(mode="json", include=set(EDITABLE))
    return {
        "submission_id": item["submission_id"],
        "state": item["state"],
        "event": event,
        "submitter_email": item["submitter_email"],
        "poster_key": item.get("poster_key"),
        "review_note": item.get("review_note"),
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
    if route == "POST /submissions/poster-url":
        return 200, create_poster_url(_body(event), now)
    if route == "POST /submissions/prefill":
        return 200, prefill(_body(event), now)
    if route == "POST /submissions":
        return 201, create_draft(_body(event), now)

    submission_id = (event.get("pathParameters") or {}).get("submission_id", "")
    token = (event.get("headers") or {}).get("x-edit-token", "")  # HTTP API 的標頭名稱一律小寫
    if not SUBMISSION_ID.match(submission_id) or not token:
        raise SubmissionError(404, "not_found", "找不到這份投稿")
    store = _store()
    item = store.get_owned(submission_id, token)
    if route == "GET /submissions/{submission_id}":
        return 200, _public_draft(item)
    if route == "PUT /submissions/{submission_id}":
        draft, email, poster_key = _parse_draft(_body(event), item["event"]["event_id"], now)
        store.update(item, draft, email, poster_key, now)
        return 200, {"submission_id": submission_id, "state": "draft"}
    if route == "POST /submissions/{submission_id}/submit":
        store.submit(item, now)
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
