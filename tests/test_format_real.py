"""LB-2：用真實 Portal 樣本與邊界資料檢查活動卡片與文字回覆格式。"""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from flex_helpers import texts_in

import app
import search
from activity_flex import CREAM, MAX_TITLE_CHARS, OPEN_GREEN, build_activity_reply
from shared.adapters.portal import from_portal_crawler
from week import TAIPEI

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "portal").glob("*.json"))


def card_of(event: dict, frontend_url: str = "") -> dict:
    """只有一個活動時，回傳單張卡片的 dict。"""
    return build_activity_reply([event], "接下來 7 天", frontend_url=frontend_url)[1].to_dict()["contents"]


def body_texts(card: dict) -> list[str]:
    return texts_in(card["body"])


def base_event(**fields) -> dict:
    return {"title": "職涯分享", "start_at": "2026-11-12T09:00:00+08:00", "status": "published", **fields}


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_real_portal_samples_format_without_error(path):
    """每個真實樣本經 from_portal_crawler → to_dynamo_item 後，卡片與文字都能產生且在 LINE 限制內。"""
    item = from_portal_crawler(json.loads(path.read_text(encoding="utf-8"))).to_dynamo_item()

    messages = build_activity_reply([item], "接下來 7 天")
    card = messages[1].to_dict()["contents"]
    assert len(json.dumps(card, ensure_ascii=False).encode()) < 10_000  # 單張卡片上限 10 KB
    assert len(body_texts(card)[0]) <= MAX_TITLE_CHARS
    assert len(app.format_events([item])) <= app.LINE_TEXT_LIMIT


def test_long_title_is_truncated():
    """超過 30 字的標題截斷並加「…」。"""
    title = "115學年度生命科學系職涯輔導講座系列-從校園到職場：一個未跳離產業的老兵的告白"
    shown = body_texts(card_of(base_event(title=title)))[0]
    assert len(shown) == MAX_TITLE_CHARS
    assert shown.endswith("…")
    assert title.startswith(shown[:-1])


def test_missing_location_and_end_time():
    """沒有地點就不顯示地點列；沒有結束時間只顯示開始時間。"""
    texts = body_texts(card_of(base_event()))
    assert "11/12（四）09:00" in texts
    assert "地點" not in texts


def test_ongoing_event_shows_end_date_instead_of_past_start(monkeypatch):
    """展覽開始日期已經過了：文字清單、封面、海報旁的日期都改寫到哪一天，不讓學生以為已經結束。"""
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 31, 12, 0, tzinfo=TAIPEI)
    monkeypatch.setattr(search, "datetime", clock)
    exhibition = base_event(start_at="2026-10-01T09:00:00+08:00", end_at="2027-01-20T17:00:00+08:00", location="圖書館")

    assert app.format_event_line(exhibition) == "• 進行中，到 01-20 17:00 職涯分享｜圖書館"
    card = card_of(exhibition)
    assert {"進行中", "到 1/20"} <= set(texts_in(card["hero"]))
    assert "進行中，到 1/20（三）17:00" in body_texts(card)
    with_poster = body_texts(card_of(exhibition | {"poster_key": "posters/a.jpg"}, "https://web.example"))
    assert with_poster[:3] == ["進行中", "到", "1/20"]

    # 今天才開始、還沒開始、沒寫結束時間的活動，照樣顯示開始日期
    for fields in (
        {"start_at": "2026-12-31T09:00:00+08:00", "end_at": "2027-01-20T17:00:00+08:00"},
        {"start_at": "2027-01-02T09:00:00+08:00", "end_at": "2027-01-20T17:00:00+08:00"},
        {"start_at": "2026-12-30T09:00:00+08:00"},
    ):
        event = base_event(**fields)
        assert "進行中" not in app.format_event_line(event) + "".join(texts_in(card_of(event)))


def test_full_capacity_overrides_stale_status():
    """名額已滿時顯示已額滿，即使 registration_status 還是 open。"""
    texts = body_texts(card_of(base_event(capacity=200, registered_count=200, registration_status="open")))
    assert "已額滿" in texts


def test_remaining_seats_are_shown():
    texts = body_texts(card_of(base_event(capacity=200, registered_count=64, registration_status="open")))
    assert "開放報名（64/200 人）" in texts


def test_zero_passport_hours_are_hidden():
    """0 小時的學習護照類別不顯示，避免誤以為有時數。"""
    hours = [{"category": "人文藝術", "hours": 0}, {"category": "服務學習", "hours": 2}]
    texts = body_texts(card_of(base_event(learning_passport_hours=hours)))
    assert "服務學習 2 小時" in texts
    assert not any("人文藝術" in text for text in texts)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/" + "a" * 1000,  # 超過 1000 字
        "https://example.com/活動",  # 非 ASCII
        "https://example.com/a b",  # 含空白
        "javascript:alert(1)",  # 非 http(s)
    ],
)
def test_invalid_url_omits_button(url):
    """LINE 不接受的網址不放按鈕，避免整則回覆被拒（行事曆按鈕不受影響）。"""
    card = card_of(base_event(info_url=url))
    labels = [button["action"]["label"] for button in card.get("footer", {}).get("contents", [])]
    assert "查看活動" not in labels


def test_many_sessions_are_capped():
    """場次太多時只列前 3 場，其餘以「另有 N 場」帶過。"""
    sessions = [
        base_event(activity_id="cpr", source="crawler_portal", start_at=f"2026-11-1{day}T09:00:00+08:00")
        for day in range(2, 8)
    ]
    card = build_activity_reply(sessions, "接下來 7 天")[1].to_dict()["contents"]
    texts = body_texts(card)
    assert sum(text.startswith("11/1") for text in texts) == 3
    assert "另有 3 場" in texts


def test_text_reply_respects_line_limit():
    """文字回覆不超過 LINE 5000 字上限。"""
    events = [base_event(title="很長" * 1000, perks="便當" * 1000) for _ in range(8)]
    assert len(app.format_events(events)) <= app.LINE_TEXT_LIMIT


SITE = "https://example.cloudfront.net"


@pytest.mark.parametrize("ext", ["jpg", "jpeg", "png"])
def test_poster_is_shown_as_cover(ext):
    card = card_of(base_event(poster_key=f"posters/0123abcd.{ext}", info_url="https://example.com/1"), SITE)
    assert card["hero"]["type"] == "image"
    assert card["hero"]["url"] == f"{SITE}/posters/0123abcd.{ext}"
    assert card["hero"]["action"]["uri"] == "https://example.com/1"
    assert {"11 月", "12", "週四"} <= set(body_texts(card))


@pytest.mark.parametrize(
    ("poster_key", "frontend_url"),
    [
        (None, SITE),  # 主辦方沒有上傳
        ("posters/0123abcd.webp", SITE),  # LINE 不支援 WebP
        ("portal/raw.json", SITE),  # 不是海報
        ("posters/0123abcd.png", ""),  # 本機沒有設定 FRONTEND_URL
    ],
)
def test_without_usable_poster_shows_date_cover(poster_key, frontend_url):
    """沒有 LINE 能顯示的海報時，用米白底的日期封面，不留空白也不放壞掉的圖。"""
    event = base_event(poster_key=poster_key, host="職涯發展中心", tags=["餐點", "講座"])
    card = card_of(event, frontend_url)
    assert card["hero"]["type"] == "box"
    assert card["hero"]["backgroundColor"] == CREAM
    assert texts_in(card["hero"]) == ["講座", "職涯發展中心", "11/12", "週四"]
    assert body_texts(card)[:2] == ["職涯分享", "餐點"]  # 封面寫過的「講座」不再重複


def test_date_cover_survives_broken_start_time():
    card = card_of(base_event(start_at="下週三"))
    assert texts_in(card["hero"]) == ["校園活動", "日期待確認"]


def test_only_open_registration_is_green():
    def color(status):
        card = card_of(base_event(registration_status=status))
        return card["body"]["contents"][-1]["contents"][1]["contents"][0]["color"]

    assert color("open") == OPEN_GREEN
    assert OPEN_GREEN not in {color("closed"), color("full"), color("not_started")}


def test_full_carousel_stays_within_line_size_limit():
    """每張卡片欄位都塞滿時少放幾張，維持在輪播 50 KB 以內，並告知未顯示的數量。"""
    sessions = [
        base_event(
            activity_id=f"a{number}",
            source="crawler_portal",
            activity_title="活動名稱" * 10,
            title="場次名稱" * 10,
            host="主辦單位名稱" * 5,
            start_at=f"2026-11-1{day}T09:00:00+08:00",
            end_at=f"2026-11-1{day}T12:00:00+08:00",
            location="地點" * 40,
            perks="福利" * 40,
            tags=["餐點", "講座", "職涯", "運動"],
            learning_passport_hours=[{"category": "自我探索與生涯規劃", "hours": 2}],
            capacity=200,
            registered_count=64,
            registration_status="open",
            info_url="https://cis.ncu.edu.tw/iNCU/messageNotice/activityManagement/activity/2621",
            poster_key="posters/0123456789abcdef.png",
        )
        for number in range(8)
        for day in range(2, 7)
    ]
    _, flex, rest = (m.to_dict() for m in build_activity_reply(sessions, "接下來 7 天", ["講座", "抽獎"], SITE))
    shown = len(flex["contents"]["contents"])
    assert shown >= 6
    assert len(json.dumps(flex["contents"], ensure_ascii=False).encode()) <= 50_000
    assert rest["text"] == f"還有 {8 - shown} 個活動未顯示。"
