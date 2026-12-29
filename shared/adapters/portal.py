import datetime
import logging
import re
from typing import Any

from pydantic import ValidationError

from shared.models import (
    LEARNING_PASSPORT_CATEGORIES,
    Event,
    HourEntry,
    Mode,
    PassportCondition,
    RegistrationMethod,
    RegistrationStatus,
    Source,
    Status,
    make_event_id,
)
from shared.privacy import redact_pii
from shared.tagging import infer_tags

# Portal 沒有「實體／線上」欄位，從地點欄判斷（#41）。比對前會先轉小寫。
ONLINE_LOCATION_KEYWORDS: tuple[str, ...] = (
    "線上",
    "webex",
    "google meet",
    "meet.google",
    "teams",
    "zoom",
    "youtube",
    "直播",
    "online",
)
# 含線上字樣但其實是實體地點的名稱：判斷線上訊號時拿掉，判斷實體地點時保留
ONLINE_FALSE_POSITIVES: tuple[str, ...] = ("線上學習中心",)
# 線上平台的虛擬空間（Zoom 會議室、Teams 會議、線上教室），不算實體地點
VIRTUAL_ROOM_PATTERN = re.compile(
    r"(?:線上|視訊|zoom|webex|teams|google meet|meet)\s*(?:會議室|教室|會議|直播間)|會議室連結"
)
# 實體地點的特徵：建築、教室、教室代號（例如 E1-101、A-107）
PHYSICAL_PLACE_PATTERN = re.compile(r"館|樓|教室|室|廳|堂|中心|大樓|操場|[A-Za-z]\d*-?\d{3}")


def infer_mode(location: str | None) -> Mode:
    """依地點欄判斷實體、線上或混合。沒有線上字樣一律當實體（Portal 大多是實體活動）。

    線上訊號和實體地點分開判斷，各自只拿掉會誤判的部分：
      - 線上訊號：拿掉「線上學習中心」這類名稱含「線上」的實體地點
      - 實體地點：拿掉「Zoom 會議室」這類虛擬空間，但保留「線上學習中心」
    """
    text = (location or "").casefold()
    online_text = text
    for phrase in ONLINE_FALSE_POSITIVES:
        online_text = online_text.replace(phrase, "")
    if not any(keyword in online_text for keyword in ONLINE_LOCATION_KEYWORDS):
        return Mode.ONSITE
    physical_text = VIRTUAL_ROOM_PATTERN.sub("", text)
    return Mode.HYBRID if PHYSICAL_PLACE_PATTERN.search(physical_text) else Mode.ONLINE


AUDIENCE_MAPPING: dict[str, str] = {
    "students": "學生",
    "staff": "教職員",
    "public": "校外人士",
}

REGISTRATION_METHOD_MAPPING: dict[str, RegistrationMethod] = {
    "portal": RegistrationMethod.PORTAL,
    "external": RegistrationMethod.EXTERNAL,
    "none": RegistrationMethod.NONE,
}

REGISTRATION_STATUS_MAPPING: dict[str, RegistrationStatus] = {
    "開放報名": RegistrationStatus.OPEN,
    "報名中": RegistrationStatus.OPEN,
    "已額滿": RegistrationStatus.FULL,
    "已截止": RegistrationStatus.CLOSED,
    "尚未開始": RegistrationStatus.NOT_STARTED,
    "未開放報名": RegistrationStatus.NOT_STARTED,
}

DEFAULT_HOST = "未提供"

logger = logging.getLogger(__name__)


def _to_dt(value: str | None) -> datetime.datetime | None:
    """ISO 字串轉 datetime；空值（None、""）回傳 None。"""
    return datetime.datetime.fromisoformat(value) if value else None


def _poster_fields(item: dict) -> dict[str, Any]:
    """爬蟲存到 S3 的海報（#92），第一張當封面；空清單代表活動沒有海報。

    封面這次下載失敗（None）或舊的 JSON 沒有這個欄位時，不設定 poster_key，
    upsert_events() 才知道要保留資料庫裡原本的海報。
    """
    keys = item.get("poster_keys")
    if keys is None or (keys and keys[0] is None):
        return {}
    return {"poster_key": keys[0] if keys else None}


def _truncate(val: str | None, max_len: int) -> str | None:
    if val is None:
        return None
    val = val.strip()
    return val[: max_len - 6] + "......" if len(val) > max_len else val


def _hour_entries(
    raw_items: list[dict] | None,
    max_hours: float | None,
    allowed_categories: list[str] | None = None,
    warn: bool = True,
) -> list[HourEntry]:
    """逐項轉換時數；無效的那一項丟掉，不讓整筆失敗。

    warn=False 用在不需要的欄位（軟實力、時數標籤）：格式錯就安靜丟掉，不記 warning。
    """
    hour_entries: list[HourEntry] = []

    for item in raw_items or []:
        try:
            entry = HourEntry(**item)
        except (TypeError, ValidationError):
            if warn:
                logger.warning("Invalid hour entry: %s; skipping", item)
            continue
        if allowed_categories is not None and entry.category not in allowed_categories:
            logger.warning("Hour entry has invalid category: %s; skipping", entry.category)
            continue
        if max_hours is not None and entry.hours > max_hours:
            logger.warning(
                "Hour entry hours (%s) exceed event duration (%s); skipping",
                entry.hours,
                max_hours,
            )
            continue
        hour_entries.append(entry)

    return hour_entries


def from_portal_crawler(item: dict) -> Event:
    # preprocessing
    activity_title: str | None = item.get("title")
    session_title: str | None = item.get("session_name")
    if not session_title:
        session_title = activity_title
    elif isinstance(activity_title, str) and activity_title not in session_title:
        session_title = f"{activity_title}｜{session_title}"
    session_title = _truncate(session_title, 120)

    audience = item.get("audience") or {}
    audience_str = _truncate(
        "；".join(f"{(AUDIENCE_MAPPING.get(k, k))}：{v}" for k, v in audience.items()),
        100,
    )

    host = (item.get("organizer") or "").strip()
    if not host:
        host = DEFAULT_HOST
        logger.warning('"organizer" is empty; using "%s" instead', DEFAULT_HOST)

    raw_fields = item.get("raw_fields") or {}
    description = _truncate(raw_fields.get("活動內容", None), 3000)

    reg_method = REGISTRATION_METHOD_MAPPING.get(item.get("registration_method", ""))
    if reg_method is None:
        logger.warning('"registration_method" is not a valid value; using `RegistrationMethod.NONE` instead')
        reg_method = RegistrationMethod.NONE

    reg_status = REGISTRATION_STATUS_MAPPING.get(item.get("registration_status", ""))
    if reg_status is None:
        logger.warning('"registration_status" is not a valid value; using `None` instead')
        reg_status = None

    reg_count = item.get("registered_count")
    capacity = item.get("capacity")
    if isinstance(reg_count, int) and isinstance(capacity, int) and reg_count > capacity:
        logger.warning('"registered_count" is greater than "capacity"; using `None` in "capacity" instead')
        capacity = None

    # event start and end time as datetime objects; end_at may be empty
    event_start = _to_dt(item.get("start_at"))
    event_end = _to_dt(item.get("end_at"))
    max_hours = (event_end - event_start).total_seconds() / 3600 if event_start and event_end else None

    learning_passport_hours = _hour_entries(
        item.get("learning_passport_hours"),
        max_hours,
        allowed_categories=LEARNING_PASSPORT_CATEGORIES,
    )
    # 只用得到學習護照時數；軟實力、時數標籤不檢查合理性（Portal 上常填展期等數字）
    soft_skill_hours = _hour_entries(item.get("soft_skill_hours"), None, warn=False)
    hour_tags = _hour_entries(item.get("hour_tags"), None, warn=False)

    passport_cond_str = item.get("learning_passport_condition")
    need_sign_in, need_sign_out, need_other = False, False, False
    if isinstance(passport_cond_str, str):
        passport_cond_str = passport_cond_str.replace("、", "")
        need_sign_in = "簽到" in passport_cond_str
        need_sign_out = "簽退" in passport_cond_str
        passport_cond_str = passport_cond_str.replace("簽到", "").replace("簽退", "").strip()
        need_other = len(passport_cond_str) > 0

    if passport_cond_str is None or not (need_sign_in or need_sign_out or need_other):
        passport_cond = None
    elif need_sign_in and need_sign_out:
        passport_cond = PassportCondition.BOTH
    elif need_sign_in and not need_sign_out:
        passport_cond = PassportCondition.SIGN_IN
    elif not need_sign_in and need_sign_out:
        passport_cond = PassportCondition.SIGN_OUT
    else:
        passport_cond = PassportCondition.OTHER

    # 自動貼標籤（#21）：類型只看標題，福利看標題＋活動內容＋場次說明，規則在 shared/tagging.py。
    # 學習護照類別由 Event 依 learning_passport_hours 自動帶入，這裡不判斷。
    session_note = raw_fields.get("場次說明") or ""
    body = raw_fields.get("活動內容") or ""
    # 場次說明常和活動內容一模一樣，重複時只看一次
    text = body if session_note.strip() == body.strip() else f"{body}\n{session_note}"
    # 福利句子直接顯示在 LINE 卡片上，要先遮蔽承辦人姓名、電話、信箱。
    # 一定要在切句、截短之前遮蔽：電話被截斷（「03-4227…」）就比對不到了。
    tag_result = infer_tags(
        f"{activity_title or ''}\n{item.get('session_name') or ''}",
        redact_pii(text),
        host=host,
    )
    perks = redact_pii(item.get("perks")) or tag_result.perks

    # construct Event obj
    event = Event(
        event_id=make_event_id(Source.CRAWLER_PORTAL, item["pk"]),
        # use square brackets to raise error if pk is missing
        activity_id=item.get("activity_id"),
        session_id=item.get("session_id"),
        # title、host、start_at 可能是 None：刻意交給 Event 驗證，缺資料的場次整筆拒絕（匯入時跳過並記 warning）
        title=session_title,  # type: ignore[arg-type]
        activity_title=item.get("title"),
        host=_truncate(host, 60),  # type: ignore[arg-type]
        contact_email=None,
        speaker=item.get("speaker"),
        location=item.get("location"),
        location_code=item.get("location_code"),
        audience=audience_str,
        description=description,
        # 場次說明可能與共用的活動內容不同，分開保留供第二階段補標與原文驗證使用。
        # 這裡只對齊 Event 的長度限制；個資遮蔽集中在 convert_items()，避免各來源規則不一致。
        session_description=_truncate(raw_fields.get("場次說明"), 3000),
        info_url=item.get("url"),
        source_url=item.get("url"),
        image_urls=item.get("image_url") or item.get("image_urls") or [],
        **_poster_fields(item),
        start_at=event_start,  # type: ignore[arg-type]
        end_at=event_end,
        registration_method=reg_method,
        registration_url=item.get("registration_url"),
        registration_status=reg_status,
        registered_count=reg_count,
        registration_start=item.get("registration_start"),
        registration_end=item.get("registration_end"),
        capacity=capacity,
        waitlist_capacity=item.get("waitlist_capacity"),
        waitlist_count=item.get("waitlist_count"),
        learning_passport_hours=learning_passport_hours,
        learning_passport_condition=passport_cond,
        hour_tags=hour_tags,
        soft_skill_hours=soft_skill_hours,
        sdgs_tags=item.get("sdgs_tag") or [],
        scraped_at=item.get("scraped_at"),
        views=item.get("views"),
        source=Source.CRAWLER_PORTAL,
        status=Status.PUBLISHED,
        mode=infer_mode(item.get("location")),
        tags=tag_result.tags,
        perks=_truncate(perks, 200),
    )

    return event
