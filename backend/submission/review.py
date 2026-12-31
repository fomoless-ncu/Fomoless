"""審核投稿共用的部分：審核網頁（review_api.py）和指令（scripts/review_submissions.py）都用這裡。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from botocore.exceptions import ClientError
from store import SubmissionError, SubmissionStore

from shared.models import Event

# 由程式決定的欄位，審核者不用看
HIDDEN = {
    "event_id",
    "source",
    "status",
    "created_at",
    "updated_at",
    "month",
    "categories",
    "is_full",
    "registration_status",
    "info_url",
    "poster_key",
    "content_hash",
    "activity_id",
}


class Places(NamedTuple):
    """核准時要寫到哪裡。"""

    events_table: str
    submission_bucket: str
    ingest_bucket: str
    frontend_url: str


def event_fields(event: dict, sessions: list[dict]) -> dict[str, Any]:
    """審核者要看的活動欄位，沒填的不列。其他場次放在 sessions。"""
    values = Event.from_dynamo_item(event).model_dump(mode="json", exclude=HIDDEN, exclude_none=True)
    values["sessions"] = [{k: s[k] for k in ("start_at", "end_at", "location") if k in s} for s in sessions]
    return {key: value for key, value in values.items() if value not in ([], {})}


def poster_link(s3, item: dict, bucket: str) -> str | None:
    """10 分鐘內有效的海報網址。"""
    if not item.get("poster_key"):
        return None
    return s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": item["poster_key"]}, ExpiresIn=600)


def load_for_review(store: SubmissionStore, submission_id: str, version: str) -> dict:
    item = store.get(submission_id)
    if item["state"] != "submitted":
        raise SubmissionError(409, "invalid_state", "這份投稿已經處理過，或主辦方還沒送審")
    if item["version"] != version:
        raise SubmissionError(409, "stale_version", "主辦方重新送審過，內容可能不同，請重新看一次")
    return item


def _copy_poster(s3, item: dict, places: Places) -> str | None:
    """海報搬到永久保存的 posters/；投稿 bucket 的檔案會自動刪除。過期了就回傳 None，已發布過同一張的沿用。"""
    source = item.get("poster_key")
    if not source:
        return None
    target = f"posters/{source.rsplit('/', 1)[-1]}"  # LINE 卡片只認這一層的檔案（activity_flex.py）
    try:
        s3.copy_object(
            Bucket=places.ingest_bucket,
            Key=target,
            CopySource={"Bucket": places.submission_bucket, "Key": source},
        )
    except ClientError as exc:
        # 函式沒有列出 bucket 的權限，物件不存在時 S3 會回 403 而不是 404
        if exc.response["Error"]["Code"] not in ("NoSuchKey", "404", "AccessDenied", "403"):
            raise
        return target if target in {e.get("poster_key") for e in item.get("published") or []} else None
    return target


def approve(store: SubmissionStore, s3, item: dict, places: Places, reviewer: str, now: datetime) -> Event:
    """發布、更新或取消活動。回傳的 poster_key 是 None 但投稿有海報時，代表海報已過期。"""
    return store.approve(
        item,
        places.events_table,
        now,
        frontend_url=places.frontend_url,
        # 取消時不看草稿的海報：可能是改到一半、沒審過的
        poster_key=None if item.get("cancel") else _copy_poster(s3, item, places),
        reviewer=reviewer,
    )
