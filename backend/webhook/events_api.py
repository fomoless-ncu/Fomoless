"""LIFF 網頁用的唯讀活動 API。

  GET /events                 活動列表（本週／下週／接下來 30 天，可依標籤、可報名、新上架篩選）
  GET /events/{event_id}      單一場次詳情

活動資料本來就公開，第一階段不驗證身分。查詢沿用 LINE Bot 的 search.py，
網頁和「本週活動」關鍵字回覆的結果才會一致；列表只有已發布（published）的場次，
詳情多了已取消的，學生從舊連結或日曆點進來才知道取消了。
"""

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import boto3
from pydantic import ValidationError

from llm.activity_query import ActivityQuery
from search import _as_datetime, count_matched_tags, filter_events, find_events_this_week, is_registration_open

logger = logging.getLogger()
logger.setLevel(logging.INFO)

EVENTS_TABLE = os.environ.get("EVENTS_TABLE", "")

PERIODS = ("this_week", "next_week", "upcoming")
EVENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
CACHE_SECONDS = 300  # 資料每天更新一次，瀏覽器快取 5 分鐘就夠
TAIPEI = timezone(timedelta(hours=8))

# 回給前端的欄位白名單；content_hash、scraped_at、views 等內部欄位不輸出
PUBLIC_FIELDS = (
    "event_id",
    "activity_id",
    "title",
    "activity_title",
    "host",
    "speaker",
    "description",
    "image_urls",
    "poster_key",
    "audience",
    "contact_email",
    "start_at",
    "end_at",
    "location",
    "location_code",
    "mode",
    "registration_method",
    "registration_status",
    "registration_url",
    "registration_start",
    "registration_end",
    "capacity",
    "registered_count",
    "waitlist_capacity",
    "waitlist_count",
    "tags",
    "sdgs_tags",
    "learning_passport_hours",
    "learning_passport_condition",
    "soft_skill_hours",
    "perks",
    "info_url",
    "source",
    "created_at",
    "updated_at",
)
# 列表不需要長內文，減少傳輸量；詳情頁才給 description
LIST_EXCLUDED = ("description",)


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Unserializable type: {type(value).__name__}")


def _response(status: int, payload: dict, *, cache: bool = False) -> dict:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if cache:
        headers["Cache-Control"] = f"public, max-age={CACHE_SECONDS}"
    return {
        "statusCode": status,
        "headers": headers,
        "body": json.dumps(payload, ensure_ascii=False, default=_json_default),
    }


def _error(status: int, code: str, message: str) -> dict:
    return _response(status, {"error": {"code": code, "message": message}})


def registration_state(event: dict, now: datetime) -> str:
    """後端算好的報名狀態，前端直接顯示，不用自己判斷。

    open 可報名／waitlist 額滿可候補／full 已額滿／not_started 尚未開放／closed 已截止／unknown 資料不足／cancelled 活動已取消。
    規則和 LINE 卡片、「開放報名中」查詢一致：
    - 名額已滿以人數為準，不採信可能過時的 registration_status（同 activity_flex._registration）
    - open 直接沿用 search.is_registration_open()；免報名（registration_method=none）沒被排除時也算 open，
      前端看 registration_method 顯示「免報名」
    """
    if event.get("status") == "cancelled":
        return "cancelled"
    status = event.get("registration_status")
    closes = _as_datetime(event.get("registration_end"))
    if status == "closed" or (closes is not None and closes <= now):
        return "closed"

    capacity, registered = event.get("capacity"), event.get("registered_count")
    if status == "full" or (capacity is not None and registered is not None and registered >= capacity):
        waitlist_capacity, waitlist_count = event.get("waitlist_capacity"), event.get("waitlist_count")
        if waitlist_capacity and (waitlist_count or 0) < waitlist_capacity:
            return "waitlist"
        return "full"

    opens = _as_datetime(event.get("registration_start"))
    if status == "not_started" or (opens is not None and opens > now):
        return "not_started"
    if is_registration_open(event, now):
        return "open"
    return "unknown"


def to_public(event: dict, now: datetime, *, include_description: bool = True) -> dict:
    """只留白名單欄位，沒有值的欄位不輸出；另外加上後端算好的 registration_state。"""
    fields = PUBLIC_FIELDS if include_description else [f for f in PUBLIC_FIELDS if f not in LIST_EXCLUDED]
    public = {f: event[f] for f in fields if event.get(f) not in (None, "", [])}
    public["registration_state"] = registration_state(event, now)
    return public


def _flag(params: dict, name: str) -> bool | None:
    """?open=1 / ?open=true 視為要篩選；沒帶或其他值代表不限（None，同 ActivityQuery 的預設）。"""
    return True if (params.get(name) or "").lower() in ("1", "true") else None


def build_query(params: dict) -> ActivityQuery:
    """把網址參數轉成 LINE Bot 共用的 ActivityQuery；不合法時拋出 ValueError。"""
    period = params.get("period") or "this_week"
    if period not in PERIODS:
        raise ValueError(f"period 只能是 {', '.join(PERIODS)}")
    if (params.get("tag_match") or "any") not in ("any", "all"):
        raise ValueError("tag_match 只能是 any 或 all")
    # 訂閱頁的活動形式會連區塊一起存（例如「職涯成長:講座」）；區塊比對規則（#27）還沒做，
    # 先去掉區塊只比對標籤本身，前端可以直接把訂閱值傳進來
    tags = [t.strip().rsplit(":", 1)[-1] for t in (params.get("tags") or "").split(",") if t.strip()]
    try:
        # 目錄外的標籤會被 ActivityQuery 略過（同 LINE Bot 的行為），不讓整個查詢失敗
        return ActivityQuery(
            period=period,  # type: ignore[arg-type]  # 上面已檢查過是合法值
            tags=tags,
            registration_open=_flag(params, "open"),
            newly_listed=_flag(params, "new"),
        )
    except ValidationError as exc:
        raise ValueError("查詢參數格式錯誤") from exc


def simulated_now(params: dict) -> datetime | None:
    """?now=2026-09-30 把「現在時間」換成那天（台灣時間 00:00），期末也能模擬學期中的畫面。

    只在 dev 生效：prod 一律用真實時間，學生不會看到模擬的結果。格式錯誤拋出 ValueError。
    """
    raw = (params.get("now") or "").strip()
    if not raw or os.environ.get("STAGE") == "prod":
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("now 要是 YYYY-MM-DD 或帶時區的 ISO 時間") from exc
    return value if value.tzinfo else value.replace(tzinfo=TAIPEI)


def list_events(params: dict, now: datetime | None = None) -> dict:
    try:
        query = build_query(params)
    except ValueError as exc:
        return _error(400, "invalid_query", str(exc))
    now = now or datetime.now(UTC)
    # 網頁依開始時間排序，不像 LINE 依符合的標籤數排。勾多個標籤時預設符合任一個就列出
    events = filter_events(find_events_this_week(now, period=query.period), query, now)
    if params.get("tag_match") == "all":
        events = [e for e in events if count_matched_tags(e, query.tags) == len(query.tags)]
    return _response(
        200,
        {
            "period": query.period,
            "tags": query.tags,
            "count": len(events),
            "events": [to_public(e, now, include_description=False) for e in events],
        },
        cache=True,
    )


def get_event(event_id: str, now: datetime | None = None) -> dict:
    if not EVENT_ID.match(event_id or ""):
        return _error(400, "invalid_event_id", "event_id 格式錯誤")
    if not EVENTS_TABLE:
        return _error(404, "not_found", "找不到這個活動")
    item = boto3.resource("dynamodb").Table(EVENTS_TABLE).get_item(Key={"event_id": event_id}).get("Item")
    if not item or item.get("status") not in ("published", "cancelled"):  # 草稿不給學生看，也不透露是否存在
        return _error(404, "not_found", "找不到這個活動")
    return _response(200, {"event": to_public(item, now or datetime.now(UTC))}, cache=True)


def handler(event, context):
    """API Gateway HTTP API（payload 2.0）的進入點，依 routeKey 分派。"""
    route = event.get("routeKey", "")
    params = event.get("queryStringParameters") or {}
    try:
        try:
            now = simulated_now(params)
        except ValueError as exc:
            return _error(400, "invalid_query", str(exc))
        if route == "GET /events":
            return list_events(params, now)
        if route == "GET /events/{event_id}":
            return get_event((event.get("pathParameters") or {}).get("event_id", ""), now)
        return _error(404, "not_found", "沒有這個路徑")
    except Exception:
        logger.exception("Events API failed: %s", route)
        return _error(500, "internal_error", "伺服器發生錯誤，請稍後再試")
