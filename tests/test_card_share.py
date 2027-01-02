"""活動卡片的「分享給朋友」按鈕與字級縮放（#133）。不連網路。"""

from urllib.parse import parse_qs, urlsplit

from linebot.v3.messaging import FlexContainer

import app
from activity_flex import MAX_URI_CHARS, _activity_card

SITE = "https://site.example"
SESSION = {
    "event_id": "portal-1/a",
    "title": "AI 趨勢講座 & 交流",
    "start_at": "2026-12-10T14:00:00+08:00",
    "end_at": "2026-12-10T16:30:00+08:00",
    "location": "國際會議廳",
    "tags": ["講座"],
}


def share_text(card) -> str | None:
    for button in card["footer"]["contents"]:
        if button["action"]["label"] == "分享給朋友":
            parts = urlsplit(button["action"]["uri"])
            assert (parts.scheme, parts.netloc, parts.path) == ("https", "line.me", "/R/share")
            return parse_qs(parts.query)["text"][0]
    return None


def test_share_message_has_title_time_and_public_page():
    text = share_text(_activity_card([SESSION], frontend_url=SITE))
    assert text == f"AI 趨勢講座 & 交流\n12/10（四）14:00–16:30\n{SITE}/events/#event/portal-1%2Fa"


def test_no_share_button_without_public_page():
    assert share_text(_activity_card([SESSION])) is None
    assert share_text(_activity_card([{**SESSION, "event_id": None}], frontend_url=SITE)) is None


def test_longest_title_still_fits_the_url_limit():
    card = _activity_card([{**SESSION, "title": "超長活動名稱" * 40, "event_id": "submission-" + "a" * 32}], (), SITE)
    assert share_text(card) is not None
    assert all(len(b["action"]["uri"]) <= MAX_URI_CHARS for b in card["footer"]["contents"])


def _parts(node):
    if isinstance(node, dict):
        if node.get("type") in ("text", "button"):
            yield node
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _parts(child)


def test_every_text_follows_font_size_and_never_gets_cut(monkeypatch):
    monkeypatch.setattr(app, "FRONTEND_URL", SITE)
    website = app.respond_to_text("所有活動").messages[0].contents.to_dict()
    with_poster = {**SESSION, "poster_key": "posters/abc.jpg"}
    for card in (_activity_card([SESSION], ("講座",), SITE), _activity_card([with_poster], (), SITE), website):
        FlexContainer.from_dict(card)  # SDK 接受這些欄位
        for part in _parts(card):
            assert part["scaling"] is True
            assert part.get("wrap") or part["adjustMode"] == "shrink-to-fit"
