"""把活動查詢結果（場次清單）組成 LINE Flex Message 活動卡片。"""

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from urllib.parse import quote, urlencode, urlsplit

from linebot.v3.messaging import FlexContainer, FlexMessage, TextMessage

from search import count_matched_tags, is_ongoing
from shared.models import TAG_CATALOG, Category

# 配色跟 rich menu 圖片（scripts/rich_menu/source.html）一致，說明見 docs/rich-menu.md
NAVY = "#1B2D4F"  # 主按鈕、日期、重點
CREAM = "#EBE0CC"  # 日期封面、標籤底
PAPER = "#FFFDF9"  # 卡片底
INK = "#1B2438"
MUTED = "#696A70"
OPEN_GREEN = "#3E6A36"  # 只用在「開放報名」
# 標籤前面的小圓點，顏色跟活動網頁的五大區一樣；活動形式兩區共用，用主色
TAG_DOT_COLORS = {
    Category.FREE_PERKS: "#8A6420",
    Category.CAREER: "#35558F",
    Category.ENTERTAINMENT_OTHER: "#8A3F69",
    Category.CLUB: "#2E6E66",
    Category.FORMAT: NAVY,
}
COVER_HEIGHT = "150px"  # mega 卡片寬 300px，跟 2:1 的海報一樣高，整排卡片才會對齊
POSTER_KEY = re.compile(r"posters/[\w-]+\.(?:jpe?g|png)", re.ASCII)  # LINE 只能顯示 JPEG、PNG，不支援 WebP
MAX_TAGS_SHOWN = 3  # Flex 的橫排不會換行，太多會擠掉文字
MAX_COVER_CHARS = 10  # 封面上的主辦單位
WEEKDAYS = "一二三四五六日"
MAX_ACTIVITY_CARDS = 8  # carousel 最多 12 張，留餘裕
MAX_CAROUSEL_BYTES = 50_000  # LINE 官方上限 50 KB，超過整則訊息會被拒
MAX_SESSIONS_SHOWN = 3  # 一張卡最多列幾個場次，太多會讓整排卡片一起變高
MAX_TITLE_CHARS = 30  # 標題超過就截斷加「…」
MAX_FIELD_CHARS = 60  # 地點、福利等欄位上限，控制卡片大小（LINE 官方：單張 30 KB、輪播 50 KB）
MAX_URI_CHARS = 1000  # 按鈕網址上限，比 LINE 官方 uri action 的 10,000 字保守
LINE_SHARE_URL = "https://line.me/R/share"  # 開啟 LINE 選聊天室的畫面，只有手機版 LINE 支援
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


def _text(value: str, **style: str | int) -> dict:
    """文字跟著使用者的 LINE 字級設定放大；不換行的文字放大後太寬時，自動縮到放得下。"""
    text = {"type": "text", "text": value, "size": "sm", "color": INK, "wrap": True, "scaling": True, **style}
    return text if text["wrap"] else {**text, "adjustMode": "shrink-to-fit"}


def _row(name: str, *values: dict) -> dict:
    """一列資訊：左邊灰色欄位名，右邊內容（可以多行）。"""
    return {
        "type": "box",
        "layout": "horizontal",
        "spacing": "md",
        "contents": [
            _text(name, color=MUTED, flex=0),
            {"type": "box", "layout": "vertical", "spacing": "xs", "contents": list(values)},
        ],
    }


def _start(session: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(session["start_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _session_time(session: dict) -> str:
    """場次時間文字；時間格式損壞時顯示「時間待確認」，不讓整張卡片組不出來。"""
    start = _start(session)
    if start is None:
        return "時間待確認"
    try:
        end = datetime.fromisoformat(session["end_at"]) if session.get("end_at") else None
    except (TypeError, ValueError):
        end = None
    if end is not None and is_ongoing(session):
        return f"進行中，到 {end.month}/{end.day}（{WEEKDAYS[end.weekday()]}）{end:%H:%M}"
    text = f"{start.month}/{start.day}（{WEEKDAYS[start.weekday()]}）{start:%H:%M}"
    if end is None:
        return text
    return f"{text}–{end:%H:%M}" if end.date() == start.date() else f"{text}–{end.month}/{end.day} {end:%H:%M}"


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


def share_url(session: dict, title: str, frontend_url: str) -> str | None:
    """「分享給朋友」的網址：打開 LINE 選聊天室，訊息已填好標題、時間和活動頁連結。

    分享我們自己的活動頁，不分享 Portal 網址：Portal 要登入才看得到。
    """
    event_id = session.get("event_id")
    if not event_id or not frontend_url.startswith("https://"):
        return None
    text = f"{title}\n{_session_time(session)}\n{frontend_url}/events/#event/{quote(event_id, safe='')}"
    url = f"{LINE_SHARE_URL}?{urlencode({'text': text}, quote_via=quote)}"
    return url if _is_valid_uri(url) else None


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


def _poster_url(sessions: list[dict], frontend_url: str) -> str | None:
    """第一張 LINE 能顯示的海報網址；海報由前端網域的 /posters/ 提供。"""
    if not frontend_url.startswith("https://"):
        return None
    for session in sessions:
        key = session.get("poster_key")
        if isinstance(key, str) and POSTER_KEY.fullmatch(key):
            return f"{frontend_url}/{key}"
    return None


def _ongoing_until(session: dict) -> str | None:
    """進行中的活動到哪一天，例如「1/20」；不是進行中就回傳 None。"""
    if not is_ongoing(session):
        return None
    end = datetime.fromisoformat(session["end_at"])
    return f"{end.month}/{end.day}"


def _date_cover(session: dict, kind: str) -> dict:
    """沒有海報時的封面：米白底、大字日期（進行中的活動寫「進行中」）、活動形式與主辦單位。"""
    start, until = _start(session), _ongoing_until(session)
    date = "進行中" if until else f"{start.month}/{start.day}" if start else "日期待確認"
    top = [_text(kind, size="xs", color=NAVY, wrap=False, flex=0)]
    if host := session.get("host"):
        top.append(_text(clip(host, MAX_COVER_CHARS), size="xs", color=NAVY, wrap=False, align="end"))
    bottom = [_text(date, size="52px" if start else "xl", color=NAVY, wrap=False)]
    if start:
        note = f"到 {until}" if until else f"週{WEEKDAYS[start.weekday()]}"
        bottom.append(_text(note, color=NAVY, wrap=False, flex=0, gravity="bottom"))
    return {
        "type": "box",
        "layout": "vertical",
        "height": COVER_HEIGHT,
        "paddingAll": "16px",
        "backgroundColor": CREAM,
        "justifyContent": "space-between",
        "contents": [
            {"type": "box", "layout": "horizontal", "contents": top},
            {"type": "box", "layout": "horizontal", "contents": bottom},
        ],
    }


def _date_block(start: datetime, until: str | None) -> dict:
    """有海報時放在標題左邊的日期方塊；until 有值（進行中的活動）時改寫到哪一天。"""
    lines = [(f"{start.month} 月", "xxs"), (str(start.day), "xl"), (f"週{WEEKDAYS[start.weekday()]}", "xxs")]
    if until:
        lines = [("進行中", "xxs"), ("到", "xxs"), (until, "sm")]  # 方塊很窄，日期用小字才放得下「12/31」
    return {
        "type": "box",
        "layout": "vertical",
        "flex": 0,
        "width": "52px",
        "paddingAll": "6px",
        "cornerRadius": "12px",
        "backgroundColor": CREAM,
        "contents": [_text(text, size=size, color=NAVY, align="center", wrap=False) for text, size in lines],
    }


def _tag_chip(tag: str) -> dict:
    dot = {
        "type": "box",
        "layout": "vertical",
        "flex": 0,
        "width": "6px",
        "height": "6px",
        "cornerRadius": "3px",
        "backgroundColor": TAG_DOT_COLORS[TAG_CATALOG[tag]],
        "contents": [],
    }
    return {
        "type": "box",
        "layout": "horizontal",
        "flex": 0,
        "spacing": "xs",
        "alignItems": "center",
        "cornerRadius": "20px",
        "backgroundColor": CREAM,
        "paddingStart": "9px",
        "paddingEnd": "9px",
        "paddingTop": "3px",
        "paddingBottom": "3px",
        "contents": [dot, _text(tag, size="xxs", color=NAVY, wrap=False, flex=0)],
    }


def _activity_card(sessions: list[dict], tags: Sequence[str] = (), frontend_url: str = "") -> dict:
    first = sessions[0]
    url = _activity_url(sessions)
    poster = _poster_url(sessions, frontend_url)
    start = _start(first)
    # 學習護照類別已經列在時數那一列，不重複放標籤
    shown_tags = [tag for tag in first.get("tags") or [] if TAG_CATALOG.get(tag) in TAG_DOT_COLORS]
    name = clip(first.get("activity_title") or first.get("title") or "未命名活動", MAX_TITLE_CHARS)
    title = _text(name, size="lg", weight="bold")
    if poster:
        hero: dict = {
            "type": "image",
            "url": poster,
            "size": "full",
            "aspectRatio": "2:1",
            "aspectMode": "cover",
            "backgroundColor": CREAM,  # 圖片載入前或載入失敗時的底色
        }
        if url:
            hero["action"] = {"type": "uri", "label": "查看活動", "uri": url}
        heading = [_date_block(start, _ongoing_until(first)), title] if start else [title]
        details = [{"type": "box", "layout": "horizontal", "spacing": "md", "contents": heading}]
    else:
        kind = next((tag for tag in shown_tags if TAG_CATALOG[tag] is Category.FORMAT), None)
        hero = _date_cover(first, kind or "校園活動")
        shown_tags = [tag for tag in shown_tags if tag != kind]  # 封面已經寫了活動形式
        details = [title]

    if shown_tags:
        chips = [_tag_chip(tag) for tag in shown_tags[:MAX_TAGS_SHOWN]]
        details.append({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": chips})
    if tags:
        details.append(_text(match_label(first, tags), color=NAVY, weight="bold"))

    if len(sessions) == 1:
        details.append(_row("時間", _text(_session_time(first))))
        if location := first.get("location"):
            details.append(_row("地點", _text(clip(location, MAX_FIELD_CHARS))))
    else:
        # 多場次：逐場列出時間與地點，報名等資訊標明以最近一場為準。
        lines = [_text(_session_line(s)) for s in sessions[:MAX_SESSIONS_SHOWN]]
        if len(sessions) > MAX_SESSIONS_SHOWN:
            lines.append(_text(f"另有 {len(sessions) - MAX_SESSIONS_SHOWN} 場", color=MUTED))
        details.append(_row("場次", *lines))
        details.append(_text("以下資訊以最近一場為準", size="xs", color=MUTED))

    if credits := _passport_credits(first):
        details.append(_row("時數", _text(credits)))
    if perks := first.get("perks"):
        details.append(_row("福利", _text(clip(perks, MAX_FIELD_CHARS))))
    if status := _registration(first):
        is_open = status.startswith(REGISTRATION_LABELS["open"])
        details.append(_row("報名", _text(status, color=OPEN_GREEN if is_open else MUTED, weight="bold")))

    buttons = []
    if url:
        buttons.append(_button("查看活動", url))
    # 多場次時加的是最近一場，和上面「以下資訊以最近一場為準」一致；
    # 說明裡的活動連結也只用這一場自己的，不借用其他場次的網址
    if calendar_url := google_calendar_url(first, _activity_url([first])):
        buttons.append(_button("加入行事曆", calendar_url, primary=False))
    if link := share_url(first, name, frontend_url):
        buttons.append(_button("分享給朋友", link, primary=False))
    return _bubble(details, buttons, hero)


def _button(label: str, url: str, primary: bool = True) -> dict:
    return {
        "type": "button",
        "style": "primary" if primary else "link",
        "height": "sm",
        "color": NAVY,
        "scaling": True,
        "adjustMode": "shrink-to-fit",
        "action": {"type": "uri", "label": label, "uri": url},
    }


def _bubble(details: list[dict], buttons: list[dict], hero: dict | None = None) -> dict:
    """卡片外框：封面（可省略）、內容、按鈕（沒有按鈕就不放）。"""
    card = {
        "type": "bubble",
        "size": "mega",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "paddingAll": "16px",
            "backgroundColor": PAPER,
            "contents": details,
        },
    }
    if hero:
        card["hero"] = hero
    if buttons:
        card["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "paddingAll": "16px",
            "paddingTop": "0px",
            "backgroundColor": PAPER,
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


def build_activity_reply(
    events: list[dict], label: str, tags: Sequence[str] = (), frontend_url: str = ""
) -> list[FlexMessage | TextMessage]:
    """把非空、已排序的查詢結果組成一則說明文字＋最多 8 張活動卡片。

    tags 有值時標示每個活動符合幾個標籤；frontend_url 是海報的網域，空字串就不顯示海報。
    """
    groups = [_best_sessions(group, tags) for group in group_sessions(events)]
    cards = [_activity_card(group, tags, frontend_url) for group in groups[:MAX_ACTIVITY_CARDS]]
    while len(cards) > 1 and len(json.dumps(cards, ensure_ascii=False).encode()) > MAX_CAROUSEL_BYTES - 100:
        cards.pop()  # 留 100 bytes 給輪播外框；拿掉的活動算進下面的「未顯示」
    container = cards[0] if len(cards) == 1 else {"type": "carousel", "contents": cards}
    summary = f"{label}的活動，共 {len(groups)} 個"
    messages: list[FlexMessage | TextMessage] = [
        TextMessage(text=f"{summary}\n{PARTIAL_MATCH_NOTICE}" if tags else summary),
        FlexMessage(alt_text=summary, contents=FlexContainer.from_dict(container)),
    ]
    remaining = len(groups) - len(cards)
    if remaining:
        messages.append(TextMessage(text=f"還有 {remaining} 個活動未顯示。"))
    return messages


def build_website_reply(url: str) -> ActivityReply:
    """「所有活動」的回覆：一張連到活動網頁的卡片。"""
    details = [
        _text("所有活動", size="lg", weight="bold"),
        _text("到活動網頁瀏覽接下來 30 天的活動，可以搜尋、篩選，也可以看行事曆。"),
    ]
    card = _bubble(details, [_button("打開活動網頁", url)])
    message = FlexMessage(alt_text="所有活動：打開活動網頁", contents=FlexContainer.from_dict(card))
    return ActivityReply([message], f"所有活動：{url}")
