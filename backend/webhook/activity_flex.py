"""把活動查詢結果（場次清單）組成 LINE Flex Message 活動卡片。"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from urllib.parse import quote, urlencode, urlsplit

from linebot.v3.messaging import FlexContainer, FlexMessage, TextMessage

from search import count_matched_tags

BURGUNDY = "#800020"
WHITE = "#FFFFFF"
INK = "#271E23"
MUTED = "#8C7F86"
MAX_ACTIVITY_CARDS = 8  # carousel 最多 12 張，留餘裕
MAX_SESSIONS_SHOWN = 3  # 一張卡最多列幾個場次，太多會讓整排卡片一起變高
MAX_TITLE_CHARS = 30  # 標題超過就截斷加「…」
MAX_FIELD_CHARS = 60  # 地點、福利等欄位上限，控制卡片大小（LINE 官方：單張 30 KB、輪播 50 KB）
MAX_URI_CHARS = 1000  # 按鈕網址上限，比 LINE 官方 uri action 的 10,000 字保守
GOOGLE_CALENDAR_URL = "https://calendar.google.com/calendar/render"
DEFAULT_EVENT_MINUTES = 60  # 沒有結束時間的場次，加進行事曆時預設 1 小時

# 有活動只符合部分標籤時的說明。不寫「沒有完全符合」：問「講座或工作坊」時，符合一個就是學生要的
PARTIAL_MATCH_NOTICE = "依符合的標籤數排序，符合越多排越前面。"

REGISTRATION_LABELS = {
    "open": "開放報名",
    "closed": "已截止",
    "full": "已額滿",
    "not_started": "尚未開放報名",
}


class ActivityReply(NamedTuple):
    """卡片訊息加上文字備援；卡片被 LINE 拒絕時改送 fallback_text。"""

    messages: list[FlexMessage | TextMessage]
    fallback_text: str


def match_label(event: dict, tags: Sequence[str]) -> str:
    """符合幾個查詢標籤，例如「符合 2/3」。"""
    return f"符合 {count_matched_tags(event, tags)}/{len(tags)}"


def clip(value: str, limit: int) -> str:
    """超過 limit 字就截斷並加「…」。"""
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _text(value: str, **style: str) -> dict:
    return {"type": "text", "text": value, "size": "sm", "color": INK, "wrap": True, **style}


def _session_time(session: dict) -> str:
    """場次時間文字；時間格式損壞時顯示「時間待確認」，不讓整張卡片組不出來。"""
    try:
        start = datetime.fromisoformat(session["start_at"])
    except (KeyError, TypeError, ValueError):
        return "時間待確認"
    try:
        end = datetime.fromisoformat(session["end_at"]) if session.get("end_at") else None
    except (TypeError, ValueError):
        end = None
    if end is None:
        return f"{start:%m/%d %H:%M}"
    end_format = "%H:%M" if end.date() == start.date() else "%m/%d %H:%M"
    return f"{start:%m/%d %H:%M}–{end:{end_format}}"


def _is_valid_uri(url: str) -> bool:
    """LINE 會拒絕整則訊息的網址都擋掉：非 http(s)、超長、非 ASCII、含空白。"""
    if len(url) > MAX_URI_CHARS or not url.isascii() or any(c.isspace() for c in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme in ("https", "http") and bool(parsed.hostname)


def google_calendar_url(session: dict, activity_url: str | None = None) -> str | None:
    """Google 日曆「新增活動」的網址，標題、時間、地點、活動連結先填好（#58）。

    注意：render?action=TEMPLATE 這個網址格式 Google 沒有官方文件，是廣泛使用的慣例；
    按鈕失效時先檢查這個格式是否被 Google 改掉。

    網址長度上限用本檔的 MAX_URI_CHARS（1000，比 LINE 官方的 10,000 保守）。
    中文經網址編碼後一個字是 9 個字元，容易超過：
    依序拿掉說明 → 截短標題與地點；還是太長、或沒有開始時間，就回傳 None（不顯示按鈕）。
    """
    try:
        start = datetime.fromisoformat(session["start_at"])
        end = datetime.fromisoformat(session["end_at"]) if session.get("end_at") else None
    except (KeyError, TypeError, ValueError):
        return None
    if start.tzinfo is None:
        return None
    if end is None or end.tzinfo is None or end <= start:
        end = start + timedelta(minutes=DEFAULT_EVENT_MINUTES)

    def utc(moment: datetime) -> str:
        return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")

    title = session.get("title") or session.get("activity_title") or "校園活動"
    location = session.get("location") or ""
    details = f"活動頁面：{activity_url}" if activity_url else ""
    attempts = [
        (title, location, details),
        (title, location, ""),
        (clip(title, MAX_TITLE_CHARS), clip(location, MAX_FIELD_CHARS), ""),
    ]
    for text, place, note in attempts:
        params = {"action": "TEMPLATE", "text": text, "dates": f"{utc(start)}/{utc(end)}"}
        if place:
            params["location"] = place
        if note:
            params["details"] = note
        url = f"{GOOGLE_CALENDAR_URL}?{urlencode(params, quote_via=quote)}"
        if _is_valid_uri(url):
            return url
    return None


def _activity_url(sessions: list[dict]) -> str | None:
    for session in sessions:
        for field in ("info_url", "source_url"):
            url = session.get(field)
            if isinstance(url, str) and _is_valid_uri(url):
                return url
    return None


def _registration(session: dict) -> str | None:
    """報名狀態；名額已滿時一律顯示「已額滿」，不採信可能過時的 registration_status。"""
    cap, cnt = session.get("capacity"), session.get("registered_count")
    status = REGISTRATION_LABELS.get(session.get("registration_status") or "")
    if cap is None or cnt is None:
        return status
    if cnt >= cap:
        return "已額滿"
    seats = f"{float(cnt):g}/{float(cap):g} 人"
    return f"{status}（{seats}）" if status else seats


def _passport_credits(session: dict) -> str | None:
    """學習護照時數，略過 0 小時的類別。"""
    entries = [entry for entry in session.get("learning_passport_hours") or [] if float(entry.get("hours") or 0) > 0]
    if not entries:
        return None
    return "、".join(f"{entry['category']} {float(entry['hours']):g} 小時" for entry in entries)


def _session_line(session: dict) -> str:
    location = session.get("location")
    when = _session_time(session)
    return f"{when}｜{clip(location, MAX_FIELD_CHARS)}" if location else when


def _activity_card(sessions: list[dict], label: str, tags: Sequence[str] = ()) -> dict:
    first = sessions[0]
    title = clip(first.get("activity_title") or first.get("title") or "未命名活動", MAX_TITLE_CHARS)
    header = f"FomoLess｜{label}"
    details = [_text(title, size="lg", weight="bold"), {"type": "separator"}]
    if tags:
        details.append(_text(match_label(first, tags), color=BURGUNDY, weight="bold"))

    if len(sessions) == 1:
        details.append(_text(f"時間　{_session_time(first)}"))
        if location := first.get("location"):
            details.append(_text(f"地點　{clip(location, MAX_FIELD_CHARS)}"))
    else:
        # 多場次：逐場列出時間與地點，報名等資訊標明以最近一場為準。
        header += f"｜本次查到 {len(sessions)} 場"
        details.append(_text("場次", weight="bold"))
        details.extend(_text(_session_line(s)) for s in sessions[:MAX_SESSIONS_SHOWN])
        if len(sessions) > MAX_SESSIONS_SHOWN:
            details.append(_text(f"…另有 {len(sessions) - MAX_SESSIONS_SHOWN} 場", color=MUTED))
        details.append(_text("以下資訊以最近一場為準", size="xs", color=MUTED))

    if status := _registration(first):
        details.append(_text(f"報名　{status}", color=BURGUNDY, weight="bold"))
    if credits := _passport_credits(first):
        details.append(_text(f"學習護照　{credits}"))
    if perks := first.get("perks"):
        details.append(_text(f"福利　{clip(perks, MAX_FIELD_CHARS)}"))

    card = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": BURGUNDY,
            "paddingAll": "16px",
            "contents": [_text(header, color=WHITE, weight="bold")],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "backgroundColor": WHITE,
            "contents": details,
        },
    }
    buttons = []
    url = _activity_url(sessions)
    if url:
        buttons.append(
            {
                "type": "button",
                "style": "primary",
                "height": "sm",
                "color": BURGUNDY,
                "action": {"type": "uri", "label": "查看活動", "uri": url},
            }
        )
    # 多場次時加的是最近一場，和上面「以下資訊以最近一場為準」一致；
    # 說明裡的活動連結也只用這一場自己的，不借用其他場次的網址
    if calendar_url := google_calendar_url(first, _activity_url([first])):
        buttons.append(
            {
                "type": "button",
                "style": "secondary",
                "height": "sm",
                "action": {"type": "uri", "label": "加入行事曆", "uri": calendar_url},
            }
        )
    if buttons:
        card["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "backgroundColor": WHITE,
            "contents": buttons,
        }
    return card


def group_sessions(events: list[dict]) -> list[list[dict]]:
    """同來源、同 activity_id 的場次合併成一組，保留原本的時間順序。"""
    groups: dict[tuple, list[dict]] = {}
    for index, event in enumerate(events):
        activity_id = event.get("activity_id")
        # activity_id 只在同一來源內唯一；沒有 activity_id 的舊資料自成一組。
        key = (event.get("source"), activity_id, None if activity_id else index)
        groups.setdefault(key, []).append(event)
    return list(groups.values())


def _best_sessions(sessions: list[dict], tags: Sequence[str]) -> list[dict]:
    """只留符合標籤最多的場次，卡片標「符合 3/3」時列出的每一場才都真的符合。"""
    best = max(count_matched_tags(s, tags) for s in sessions)
    return [s for s in sessions if count_matched_tags(s, tags) == best]


def build_activity_reply(events: list[dict], label: str, tags: Sequence[str] = ()) -> list[FlexMessage | TextMessage]:
    """把非空、已排序的查詢結果組成最多 8 張活動卡片。tags 有值時標示每個活動符合幾個標籤。"""
    groups = [_best_sessions(group, tags) for group in group_sessions(events)]
    cards = [_activity_card(group, label, tags) for group in groups[:MAX_ACTIVITY_CARDS]]
    container = cards[0] if len(cards) == 1 else {"type": "carousel", "contents": cards}
    messages: list[FlexMessage | TextMessage] = [
        FlexMessage(alt_text=f"{label}的活動，共 {len(groups)} 個", contents=FlexContainer.from_dict(container)),
    ]
    if tags:
        messages.insert(0, TextMessage(text=PARTIAL_MATCH_NOTICE))
    remaining = len(groups) - len(cards)
    if remaining:
        messages.append(TextMessage(text=f"還有 {remaining} 個活動未顯示。"))
    return messages


def build_website_reply(url: str) -> ActivityReply:
    """「所有活動」的回覆：一張連到活動網頁的卡片。"""
    card = {
        "type": "bubble",
        "size": "mega",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "backgroundColor": WHITE,
            "contents": [
                _text("所有活動", size="lg", weight="bold"),
                _text("到活動網頁瀏覽接下來 30 天的活動，可以搜尋、篩選，也可以看行事曆。"),
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": WHITE,
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "height": "sm",
                    "color": BURGUNDY,
                    "action": {"type": "uri", "label": "打開活動網頁", "uri": url},
                }
            ],
        },
    }
    message = FlexMessage(alt_text="所有活動：打開活動網頁", contents=FlexContainer.from_dict(card))
    return ActivityReply([message], f"所有活動：{url}")
