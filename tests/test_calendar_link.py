"""活動卡片的「加入行事曆」按鈕（#58）：Google 日曆新增活動的網址。不連網路。"""

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend" / "webhook"))

from activity_flex import MAX_URI_CHARS, _activity_card, google_calendar_url  # noqa: E402


def session(**overrides):
    data = {
        "title": "AI 趨勢講座 & 交流",
        "start_at": "2026-12-10T14:00:00+08:00",
        "end_at": "2026-12-10T16:30:00+08:00",
        "location": "國際會議廳",
    }
    data.update(overrides)
    return data


def query_of(url):
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "calendar.google.com", "/calendar/render")
    return {key: values[0] for key, values in parse_qs(parts.query).items()}


def test_prefills_title_time_location_and_link():
    query = query_of(google_calendar_url(session(), "https://example.org/activity/1"))

    assert query["action"] == "TEMPLATE"
    assert query["text"] == "AI 趨勢講座 & 交流"          # 特殊字元有正確編碼，解碼後不變
    assert query["dates"] == "20261210T060000Z/20261210T083000Z"   # 台灣時間轉成 UTC
    assert query["location"] == "國際會議廳"
    assert query["details"] == "活動頁面：https://example.org/activity/1"


def test_missing_end_time_defaults_to_one_hour():
    query = query_of(google_calendar_url(session(end_at=None)))

    assert query["dates"] == "20261210T060000Z/20261210T070000Z"
    assert "details" not in query


def test_end_before_start_defaults_to_one_hour():
    query = query_of(google_calendar_url(session(end_at="2026-12-10T13:00:00+08:00")))
    assert query["dates"].endswith("/20261210T070000Z")


@pytest.mark.parametrize("start_at", [None, "", "下週三", "2026-12-10T14:00:00"])
def test_unusable_start_time_has_no_link(start_at):
    """沒有開始時間、格式錯誤、或沒有時區（換算 UTC 會錯）都不產生按鈕。"""
    assert google_calendar_url(session(start_at=start_at)) is None


def test_long_text_is_shortened_to_fit_line_limit():
    long = session(title="超長活動名稱" * 40, location="某某大樓某某廳" * 40)

    url = google_calendar_url(long, "https://example.org/" + "a" * 200)

    assert url is not None and len(url) <= MAX_URI_CHARS and url.isascii()
    query = query_of(url)
    assert "details" not in query            # 先拿掉說明
    assert len(query["text"]) <= 30          # 再截短標題


def test_card_has_calendar_button_after_activity_button():
    card = _activity_card([session(info_url="https://example.org/activity/1")], "接下來 7 天")
    buttons = card["footer"]["contents"]

    assert [b["action"]["label"] for b in buttons] == ["查看活動", "加入行事曆"]
    assert query_of(buttons[1]["action"]["uri"])["text"] == "AI 趨勢講座 & 交流"


def test_card_without_activity_link_still_offers_calendar():
    card = _activity_card([session()], "接下來 7 天")
    assert [b["action"]["label"] for b in card["footer"]["contents"]] == ["加入行事曆"]


def test_multi_session_card_uses_earliest_session():
    first = session(title="CPR 第一場")
    second = session(title="CPR 第二場", start_at="2026-12-11T14:00:00+08:00", end_at=None)

    card = _activity_card([first, second], "接下來 7 天")
    uri = card["footer"]["contents"][-1]["action"]["uri"]

    assert query_of(uri)["text"] == "CPR 第一場"


def test_broken_start_time_still_shows_activity_button():
    """開始時間損壞時卡片照樣組得出來：保留「查看活動」，不顯示行事曆。"""
    card = _activity_card([session(start_at="下週三下午", info_url="https://example.org/activity/1")], "接下來 7 天")

    assert [b["action"]["label"] for b in card["footer"]["contents"]] == ["查看活動"]
    assert "時間待確認" in str(card["body"])


def test_calendar_does_not_borrow_link_from_another_session():
    """只有第二場有網址時，第一場的行事曆說明不帶第二場的連結。"""
    first = session(title="CPR 第一場")
    second = session(title="CPR 第二場", start_at="2026-12-11T14:00:00+08:00",
                     info_url="https://example.org/activity/2")

    buttons = _activity_card([first, second], "接下來 7 天")["footer"]["contents"]

    assert [b["action"]["label"] for b in buttons] == ["查看活動", "加入行事曆"]
    query = query_of(buttons[1]["action"]["uri"])
    assert query["text"] == "CPR 第一場" and "details" not in query
