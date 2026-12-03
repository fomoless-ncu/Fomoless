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


def find_events_this_week(
    now: datetime | None = None,
    *,
    period: str = "this_week",
) -> list[dict]:
    """從 DynamoDB 查出本週或下週已發布的活動，依開始時間排序。

    查詢方式：用 template.yaml 定義的索引 month-start_at-index
      - 先依「月份」（例如 2026-11）找到那個月的活動
      - 再篩選開始時間在本週範圍內的
      - 本週如果跨月（例如 11/28～12/4），就兩個月各查一次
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

    low, high = query_bounds(start, end)  # BETWEEN 兩端都包含，上界取第 7 天 23:59:59
    table = boto3.resource("dynamodb").Table(EVENTS_TABLE)
    items: list[dict] = []
    for month in months_between(start, end):
        resp = table.query(
            IndexName="month-start_at-index",
            # 月份相同，且開始時間介於本週起訖之間（時間是 +08:00 格式的字串，可直接比大小）
            KeyConditionExpression=Key("month").eq(month) & Key("start_at").between(low, high),
            FilterExpression=Attr("status").eq("published"),  # 草稿不給學生看
        )
        items.extend(resp.get("Items", []))
    upcoming = [e for e in items if not has_ended(e, now)]
    return sorted(upcoming, key=lambda e: e.get("start_at", ""))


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
) -> list[dict]:
    """依文字、代碼、福利及時數類別篩選，同一場次須符合所有條件。"""
    matched = events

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
    return filter_events(find_events_this_week(now, period=query.period), query)
