"""依時間、活動條件和標籤查詢已發布的活動場次。"""

import os
import re
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

from llm.activity_query import ActivityQuery
from shared.models import Category, TAG_CATALOG
from week import has_ended, months_between, query_bounds, week_range

EVENTS_TABLE = os.environ.get("EVENTS_TABLE", "")

UPCOMING_DAYS = 30      # period=upcoming：從今天起算的天數
NEW_LISTING_DAYS = 7    # newly_listed：FomoLess 第一次收錄在幾天內算新上架

# 報名狀態是這些值時，不管報名時間都不算開放報名（值同 shared.models.RegistrationStatus）
CLOSED_REGISTRATION_STATUSES = ("closed", "full", "not_started")


def find_events_this_week(
    now: datetime | None = None,
    *,
    period: str = "this_week",
) -> list[dict]:
    """從 DynamoDB 查出本週、下週或接下來 30 天已發布的活動，依開始時間排序。

    查詢方式：用 template.yaml 定義的索引 month-start_at-index
      - 先依「月份」（例如 2026-11）找到那個月的活動
      - 再篩選開始時間在範圍內的
      - 範圍如果跨月（例如 11/28～12/4，或接下來 30 天），就每個月各查一次
    這樣不用掃描整張表（Scan），資料再多也又快又便宜。
    今天稍早已經結束的活動（end_at 已過）不列出。
    """
    if not EVENTS_TABLE:  # 本機測試沒設定資料表時，直接回傳空清單
        return []
    now = now or datetime.now(timezone.utc)
    start, end = week_range(now)

    if period == "next_week":
        # 從今天零時移到下週一，再取完整七天。
        start += timedelta(days=7 - start.weekday())
        end = start + timedelta(days=7)
    elif period == "upcoming":
        end = start + timedelta(days=UPCOMING_DAYS)

    low, high = query_bounds(start, end)  # BETWEEN 兩端都包含，上界取最後一天 23:59:59
    table = boto3.resource("dynamodb").Table(EVENTS_TABLE)
    items: list[dict] = []
    for month in months_between(start, end):
        request = {
            "IndexName": "month-start_at-index",
            # 月份相同，且開始時間介於起訖之間（時間是 +08:00 格式的字串，可直接比大小）
            "KeyConditionExpression": Key("month").eq(month) & Key("start_at").between(low, high),
            "FilterExpression": Attr("status").eq("published"),  # 草稿不給學生看
        }
        # 一次最多回 1 MB，30 天的範圍可能分好幾頁，要接著讀完
        while True:
            resp = table.query(**request)
            items.extend(resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                break
            request["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    upcoming = [e for e in items if not has_ended(e, now)]
    return sorted(upcoming, key=lambda e: e.get("start_at", ""))


def _as_datetime(value) -> datetime | None:
    """把資料表裡的時間（ISO 字串）轉成 datetime；沒有時區的當成台灣時間，壞資料回傳 None。

    不用 isinstance(value, datetime) 判斷：測試會把模組裡的 datetime 換成固定時間的替身。
    """
    if hasattr(value, "tzinfo") and hasattr(value, "replace"):    # 已經是 datetime
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone(timedelta(hours=8)))


def is_registration_open(event: dict, now: datetime) -> bool:
    """這個場次現在還能不能報名。

    - 報名狀態是截止、額滿、尚未開始：不算
    - 名額已滿：不算（報名狀態是爬蟲當時的值，可能已經過時）
    - 報名截止時間已過、或開始時間還沒到：不算（同上，用時間再確認一次）
    - 免報名（registration_method=none）：通過上面的排除條件就算開放。
      爬蟲找不到報名按鈕或表單時也會標成 none，所以不能跳過排除條件直接放行
    - 剩下的情況，報名狀態是開放中，或報名期間明確包含現在，才算開放；資訊不足的不列出
    """
    status = event.get("registration_status")
    if status in CLOSED_REGISTRATION_STATUSES:
        return False

    capacity, registered = event.get("capacity"), event.get("registered_count")
    if capacity is not None and registered is not None and registered >= capacity:
        return False

    opens = _as_datetime(event.get("registration_start"))
    closes = _as_datetime(event.get("registration_end"))
    if closes is not None and closes <= now:
        return False
    if opens is not None and opens > now:
        return False
    if event.get("registration_method") == "none":
        return True
    return status == "open" or (opens is not None and closes is not None)


def is_newly_listed(event: dict, now: datetime, days: int = NEW_LISTING_DAYS) -> bool:
    """FomoLess 第一次收錄這個場次是不是在最近幾天內。

    created_at 是第一次匯入的時間，之後重新匯入不會改變（upsert_events 會保留），
    爬蟲每兩天跑一次，所以接近「Portal 上架時間」。
    """
    created = _as_datetime(event.get("created_at"))
    return created is not None and now - timedelta(days=days) <= created


# 學生的說法 → 福利標籤。#26 把「免費便當」「免費點心」合併成「餐點」，
# 問「有便當嗎」時要能比對到「餐點」標籤。#21 建立 shared/tagging.py 後搬過去共用。
PERK_TAG_SYNONYMS: dict[str, tuple[str, ...]] = {
    "餐點": ("便當", "餐盒", "餐券", "餐卷", "午餐", "晚餐", "早餐", "點心", "輕食", "吃"),
}

# 福利說明提到要自己付錢時，不算免費福利（例如「便當需自費 80 元」）
PAID_PERK = re.compile(r"自費|付費|自理|另收|酌收")


def activity_has_perk(event: dict, perk: str) -> bool:
    """從福利說明與既有標籤比對福利，排除明確否定該福利的文字。"""
    perk = perk.strip()
    if not perk:
        return False

    description = event.get("perks") or ""
    denied_perk = perk.removeprefix("免費") or perk
    # 福利後面接「券」時是在講憑證，不是否定福利（例如「無抽獎券者可補領」）
    negative = (
        rf"(?:不(?:會)?(?:提供|供應|含|附贈)|未(?:提供|供應)|沒有|無)"
        rf"\s*(?:免費)?{re.escape(denied_perk)}(?![券卷])"
    )
    if re.search(negative, description, flags=re.IGNORECASE):
        return False

    expected = perk.casefold()
    tags = event.get("tags") or []
    if expected in description.casefold() or any(expected in tag.casefold() for tag in tags):
        return True
    # 標籤名稱和學生的說法不同時，查同義詞（例如「便當」→「餐點」）
    return any(
        tag in tags and any(word in expected for word in words)
        for tag, words in PERK_TAG_SYNONYMS.items()
    )


def _event_has_tag(event: dict, tag: str) -> bool:
    if TAG_CATALOG[tag] != Category.FREE_PERKS:
        return tag in (event.get("tags") or [])
    # 福利標籤沿用既有的否定詞判斷；舊場次可能還沒貼標籤，改比對福利文字與同義詞。
    if activity_has_perk(event, tag):
        return True
    description = event.get("perks") or ""
    if PAID_PERK.search(description):
        return False
    return any(activity_has_perk(event, word) for word in PERK_TAG_SYNONYMS.get(tag, ()))


def filter_events(
    events: list[dict],
    query: ActivityQuery,
    now: datetime | None = None,
) -> list[dict]:
    """依文字、代碼、福利、時數類別、報名狀態及上架時間篩選，同一場次須符合所有條件。"""
    matched = events
    now = now or datetime.now(timezone.utc)

    # 報名狀態與上架時間（#47：問卷反映查到的活動常已截止，也想看新上架的活動）
    if query.registration_open:
        matched = [event for event in matched if is_registration_open(event, now)]
    if query.newly_listed:
        matched = [event for event in matched if is_newly_listed(event, now)]

    # 名稱、單位、講者與地點的文字包含條件
    for field in ("title", "host", "speaker", "location"):
        expected = getattr(query, field)    # 依欄位名稱取得查詢值
        # 使用者有指定這個條件時才篩選
        if expected:
            expected = expected.strip().casefold()

            matched = [
                event
                for event in matched
                if expected in (event.get(field) or "").casefold()
            ]
    # 活動形式、報名方式與護照認證方式
    for field in (
        "mode",
        "registration_method",
        "learning_passport_condition",
    ):
        expected = getattr(query, field)

        if expected is not None:
            matched = [
                event
                for event in matched
                if event.get(field) == expected
            ]

    # 福利條件，同一場次必須提供清單中所有福利
    for perk in query.perks:
        matched = [event for event in matched if activity_has_perk(event, perk)]

    # 分別檢查學習護照與軟實力時數，類別須相同且時數大於零。
    for query_field, hours_field in (
        ("learning_passport_category", "learning_passport_hours"),
        ("soft_skill_category", "soft_skill_hours"),
    ):
        category = getattr(query, query_field)
        if category:
            matched = [
                event
                for event in matched
                if any(
                    hour.get("category") == category and (hour.get("hours") or 0) > 0
                    for hour in (event.get(hours_field) or [])
                )
            ]

    if query.tags:
        matches = any if query.tag_match == "any" else all
        matched = [event for event in matched if matches(_event_has_tag(event, tag) for tag in query.tags)]

    return matched

def search_events(
    query: ActivityQuery,
    now: datetime | None = None,
) -> list[dict]:
    """查出指定期間的活動，再套用查詢條件。"""
    if query.period == "unsupported":
        return []
    now = now or datetime.now(timezone.utc)
    return filter_events(find_events_this_week(now, period=query.period), query, now)
