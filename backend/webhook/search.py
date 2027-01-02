"""依時間、活動條件和標籤查詢已發布的活動場次。"""

import os
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone

import boto3

from llm.activity_query import ActivityQuery
from shared.models import TAG_CATALOG, Category
from shared.tagging import NEGATION
from week import has_ended, months_between, query_bounds, week_range

EVENTS_TABLE = os.environ.get("EVENTS_TABLE", "")

UPCOMING_DAYS = 30  # period=upcoming：從今天起算的天數
ONGOING_DAYS = 120  # 往前找幾天內開始、還沒結束的活動（例如展期三個月的書展）
NEW_LISTING_DAYS = 7  # newly_listed：FomoLess 第一次收錄在幾天內算新上架
MAX_QUERY_WORKERS = 8  # 跨月並行查詢上限（留在 botocore 預設連線池大小 10 以內）

# 報名狀態是這些值時，不管報名時間都不算開放報名（值同 shared.models.RegistrationStatus）
CLOSED_REGISTRATION_STATUSES = ("closed", "full", "not_started")


def _query_month(table, month: str, low: str, high: str) -> list[dict]:
    """查詢單一月份的已發布場次，並處理 DynamoDB 分頁（LastEvaluatedKey）。"""
    request = {
        "IndexName": "month-start_at-index",
        # 月份相同，且開始時間介於起訖之間（時間是 +08:00 格式的字串，可直接比大小）
        # 條件用字串寫：Key／Attr 物件由共用的轉換器處理，多個執行緒同時查會互相弄亂
        "KeyConditionExpression": "#month = :month AND start_at BETWEEN :low AND :high",
        "FilterExpression": "#status = :published",  # 草稿不給學生看
        "ExpressionAttributeNames": {"#month": "month", "#status": "status"},
        "ExpressionAttributeValues": {":month": month, ":low": low, ":high": high, ":published": "published"},
    }
    items: list[dict] = []
    # 一次最多回 1 MB，30 天的範圍可能分好幾頁，要接著讀完
    while True:
        resp = table.query(**request)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            break
        request["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return items


def _period_range(now: datetime, period: str) -> tuple[datetime, datetime]:
    """查詢期間的起訖時間（不含結束那一刻）。"""
    start, end = week_range(now)
    if period == "next_week":
        # 從今天零時移到下週一，再取完整七天。
        start += timedelta(days=7 - start.weekday())
        end = start + timedelta(days=7)
    elif period == "upcoming":
        end = start + timedelta(days=UPCOMING_DAYS)
    return start, end


def _started_before(event: dict, start: datetime) -> bool:
    """查詢期間開始前就開始的活動，也就是進行中的。"""
    return event.get("start_at", "") < start.isoformat()


def find_events_this_week(
    now: datetime | None = None,
    *,
    period: str = "this_week",
) -> list[dict]:
    """從 DynamoDB 查出本週、下週或接下來 30 天已發布的活動，依開始時間排序；進行中的排最後。

    查詢方式：用 template.yaml 定義的索引 month-start_at-index
      - 先依「月份」（例如 2026-11）找到那個月的活動
      - 再篩選開始時間在範圍內的
      - 範圍如果跨月（例如 11/28～12/4，或接下來 30 天），就每個月各查一次
      - 往前多查 ONGOING_DAYS 天，留下已經開始、在範圍內還沒結束的（索引沒有結束時間可以查）
    這樣不用掃描整張表（Scan），資料再多也又快又便宜。
    今天稍早已經結束的活動（end_at 已過）不列出。
    """
    if not EVENTS_TABLE:  # 本機測試沒設定資料表時，直接回傳空清單
        return []
    now = now or datetime.now(UTC)
    start, end = _period_range(now, period)
    since = start - timedelta(days=ONGOING_DAYS)
    low, high = query_bounds(since, end)  # BETWEEN 兩端都包含，上界取最後一天 23:59:59
    table = boto3.resource("dynamodb").Table(EVENTS_TABLE)
    months = months_between(since, end)
    if len(months) <= 1:
        items = _query_month(table, months[0], low, high) if months else []
    else:
        # 往前多查 ONGOING_DAYS 天通常跨 5～6 個月，並行查詢減少串行等待
        with ThreadPoolExecutor(max_workers=min(len(months), MAX_QUERY_WORKERS)) as executor:
            futures = [executor.submit(_query_month, table, month, low, high) for month in months]
            items = [item for future in futures for item in future.result()]

    # 範圍開始前就開始的活動，要有結束時間而且還沒結束才算進行中
    found = [
        e
        for e in items
        if not has_ended(e, now) and (not _started_before(e, start) or (e.get("end_at") or "") > start.isoformat())
    ]
    # 進行中的排最後：LINE 只顯示前幾筆，長期展覽不能擠掉這幾天才開始的活動
    return sorted(found, key=lambda e: (_started_before(e, start), e.get("start_at", "")))


def _as_datetime(value) -> datetime | None:
    """把資料表裡的時間（ISO 字串）轉成 datetime；沒有時區的當成台灣時間，壞資料回傳 None。

    不用 isinstance(value, datetime) 判斷：測試會把模組裡的 datetime 換成固定時間的替身。
    """
    if hasattr(value, "tzinfo") and hasattr(value, "replace"):  # 已經是 datetime
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone(timedelta(hours=8)))


def is_ongoing(event: dict, now: datetime | None = None) -> bool:
    """今天以前就開始、還沒結束的活動（例如展覽）；開始日期已經過了，要改顯示到哪一天。規則同活動頁。"""
    now = now or datetime.now(UTC)
    start, end = _as_datetime(event.get("start_at")), _as_datetime(event.get("end_at"))
    return start is not None and end is not None and start < week_range(now)[0] and end > now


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


# 福利標籤的同義詞。兩個方向都會用到：
# - 學生的說法 → 標籤：#26 把「免費便當」「免費點心」合併成「餐點」，問「有便當嗎」要能比對到「餐點」標籤
# - 標籤 → 福利說明：還沒貼標籤的舊場次寫「送小禮物」，查「贈品」時也要找得到
PERK_TAG_SYNONYMS: dict[str, tuple[str, ...]] = {
    "餐點": ("便當", "餐盒", "餐券", "餐卷", "午餐", "晚餐", "早餐", "點心", "輕食", "吃"),
    "抽獎": ("摸彩",),
    "贈品": ("禮物", "紀念品", "伴手禮", "參加禮", "好禮", "禮品", "禮券", "禮卷"),
    "證書": (
        "證明書",
        "研習證明",
        "參加證明",
        "參與證明",
        "結業證明",
        "完訓證明",
        "結訓證明",
        "時數證明",
    ),
}

# 「無需付費」「不用另外付費」是免費的意思，先換成「免費」，才不會被當成要付錢
_NO_CHARGE = re.compile(r"(?:無|不|毋|免)(?:需|須|用|必|會)?(?:再|另外|額外|自行)?(?:自費|付費|另收|酌收)")
_PAID = r"(?:自費|付費|自理|另收|酌收)"
_GIVE = r"(?:提供|供應|備有|發放|送|贈|領|獲)"

# 福利前面、同一子句內的否定或自費，中間又出現「提供」「送」等字就不算（「交通自理 現場送便當」）。
# 否定詞和匯入時貼標籤用同一份（shared/tagging.py）；「取消」只加在這裡，不影響匯入規則
_DENIED_BEFORE = re.compile(rf"(?:(?:{NEGATION}|取消)(?:提供|供應|發放)?|{_PAID})(?:(?!{_GIVE}).)*$")
# 福利後面要自費：「便當需自費」「便當，需自費 80 元」；空格後面是另一句（「提供餐盒 住宿自理」）
_PAID_AFTER = re.compile(rf"(?:[^，,。；;！!？?\s]|(?<=\d)\s|\s(?=[\d需須要]))*(?:[，,]\s*[需須要]?)?{_PAID}")
# 已經發完或取消；「發完為止」還拿得到，所以一定要有「已」
_GONE_AFTER = re.compile(
    r"[\s，,（(]*(?:皆|都|均)?已(?:經)?(?:全數|全部)?(?:發完|送完|領完|用完|用罄|(?:發放|發送|領取|索取)完畢)"
    r"|(?:活動)?(?:已經?取消|取消(?=$|[，,。；;！!）)]))"
)
# 子句邊界。空格也算，但「自費 80 元購買便當」數字旁的空格不算。頓號不算：「不提供便當、點心」兩個都沒有
_CLAUSE_BOUNDARY = re.compile(r"[，,：:。；;！!？?\n]|(?<!\d)\s+(?!\d)|但|惟|僅|只")


def _perk_offered(description: str, words: Sequence[str]) -> bool | None:
    """福利說明裡有沒有提供 words 其中一種；完全沒提到時回傳 None。

    逐處判斷：「上午場提供便當，下午場不提供便當」有一處提供就算有。
    但「提供便當，便當已發完」的已發完是最後的結果，同一種說法只要發完或取消就算沒有。
    """
    description = _NO_CHARGE.sub("免費", description.casefold())
    # 長的說法先比對，「研習證明書」才不會被拆成「證明書」、看不到前面的「不提供」
    pattern = "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))
    offered: set[str] = set()
    gone: set[str] = set()
    mentions = list(re.finditer(pattern, description))
    for mention in mentions:
        before = _CLAUSE_BOUNDARY.split(description[: mention.start()])[-1]
        after = description[mention.end() :]
        if _GONE_AFTER.match(after):
            gone.add(mention[0])
        elif after.startswith(("券", "卷")):
            offered.add(mention[0])  # 在講憑證，不是否定福利（例如「無抽獎券者可補領」）
        elif not _DENIED_BEFORE.search(before) and not _PAID_AFTER.match(after):
            offered.add(mention[0])
    return bool(offered - gone) if mentions else None


def activity_has_perk(event: dict, perk: str) -> bool:
    """這個場次有沒有某個福利；perk 可以是福利標籤，也可以是學生的說法（例如「便當」）。

    福利說明寫得最清楚，先看說明，沒提到時才看標籤。
    所以貼了「餐點」但說明寫「不提供便當」不算有餐點。
    """
    word = perk.strip().casefold()
    if not word:
        return False

    # 這個說法屬於哪個福利標籤。福利標籤本來就是免費的，「免費便當」等於「便當」；
    # 其他說法要保留「免費」，否則「停車每小時 30 元」會符合「免費停車」
    perk_tag = next((tag for tag, words in PERK_TAG_SYNONYMS.items() if any(w in word for w in (tag, *words))), None)
    if perk_tag:
        word = word.removeprefix("免費")

    description = event.get("perks") or ""
    offered = _perk_offered(description, (word, *PERK_TAG_SYNONYMS.get(word, ())))
    if offered is not None:
        return offered

    tags = event.get("tags") or []
    if perk_tag is None:
        return any(word in tag.casefold() for tag in tags)
    # 說明沒提到「便當」但寫「餐點需自費」時，貼了「餐點」也不算
    return perk_tag in tags and _perk_offered(description, (perk_tag, *PERK_TAG_SYNONYMS[perk_tag])) is not False


def count_matched_tags(event: dict, tags: Sequence[str]) -> int:
    """這個場次符合幾個查詢標籤。福利標籤另外看福利說明，舊場次可能還沒貼標籤。"""
    return sum(
        activity_has_perk(event, tag) if TAG_CATALOG[tag] == Category.FREE_PERKS else tag in (event.get("tags") or [])
        for tag in tags
    )


def filter_events(
    events: list[dict],
    query: ActivityQuery,
    now: datetime | None = None,
) -> list[dict]:
    """依文字、代碼、福利、時數類別、報名狀態及上架時間篩選，同一場次須符合所有條件。

    標籤例外：符合任一個就留下，符合幾個由 count_matched_tags() 計算。不改變原本的順序。
    """
    matched = events
    now = now or datetime.now(UTC)

    # 報名狀態與上架時間（#47：問卷反映查到的活動常已截止，也想看新上架的活動）
    if query.registration_open:
        matched = [event for event in matched if is_registration_open(event, now)]
    if query.newly_listed:
        matched = [event for event in matched if is_newly_listed(event, now)]

    # 名稱、單位、講者與地點的文字包含條件
    for field in ("title", "host", "speaker", "location"):
        expected = getattr(query, field)  # 依欄位名稱取得查詢值
        # 使用者有指定這個條件時才篩選
        if expected:
            expected = expected.strip().casefold()

            matched = [event for event in matched if expected in (event.get(field) or "").casefold()]
    # 活動形式、報名方式與護照認證方式
    for field in (
        "mode",
        "registration_method",
        "learning_passport_condition",
    ):
        expected = getattr(query, field)

        if expected is not None:
            matched = [event for event in matched if event.get(field) == expected]

    # 福利條件，同一場次必須提供清單中所有福利
    for perk in query.perks:
        matched = [event for event in matched if activity_has_perk(event, perk)]

    # 學習護照時數，類別須相同且時數大於零
    if query.learning_passport_category:
        matched = [
            event
            for event in matched
            if any(
                hour.get("category") == query.learning_passport_category and (hour.get("hours") or 0) > 0
                for hour in (event.get("learning_passport_hours") or [])
            )
        ]

    if query.tags:
        matched = [event for event in matched if count_matched_tags(event, query.tags)]

    return matched


def search_events(
    query: ActivityQuery,
    now: datetime | None = None,
) -> list[dict]:
    """查出指定期間的活動並套用查詢條件：進行中的排最後，再依符合的標籤數（多的在前）、開始時間排。"""
    if query.period == "unsupported":
        return []
    now = now or datetime.now(UTC)
    matched = filter_events(find_events_this_week(now, period=query.period), query, now)
    # sorted 是穩定排序，find_events_this_week() 已依開始時間排好，同分會維持時間順序
    start, _ = _period_range(now, query.period)
    return sorted(matched, key=lambda event: (_started_before(event, start), -count_matched_tags(event, query.tags)))
