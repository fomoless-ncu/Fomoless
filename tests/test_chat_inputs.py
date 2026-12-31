"""選日期、貼圖與群組訊息（#134）。"""

from datetime import datetime

import pytest
from test_lambda_local import USER_ID, line_calls, local_services, signed_event  # noqa: F401

import app
from week import TAIPEI

GROUP = {"type": "group", "groupId": "C" + "0" * 32, "userId": USER_ID}
STICKER = {"id": "1", "type": "sticker", "quoteToken": "q", "packageId": "1", "stickerId": "1"}
STICKER |= {"stickerResourceType": "STATIC"}


def pick(day: str, **options) -> dict:
    return signed_event("", type="postback", postback={"data": "pick-date", "params": {"date": day}}, **options)


def first_text(local_services) -> str:  # noqa: F811
    return local_services["messaging"].return_value.reply_message.call_args.args[0].messages[0].text


def quick_reply_labels(local_services) -> list[str]:  # noqa: F811
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    return [item.action.label for item in request.messages[-1].quick_reply.items]


def test_picked_date_lists_that_day(local_services):  # noqa: F811
    app.handler(pick("2026-11-17"), None)
    low, high = local_services["bounds"].call_args.args
    assert (low.isoformat(), high.isoformat()) == ("2026-11-17T00:00:00+08:00", "2026-11-18T00:00:00+08:00")
    assert first_text(local_services).startswith("11/17（二）的活動")


def test_picked_date_without_events(local_services):  # noqa: F811
    local_services["table"].query.return_value = {"Items": []}
    app.handler(pick("2026-11-17"), None)
    assert first_text(local_services) == "11/17（二）還沒有收錄到活動，換一天看看吧！"


def test_picked_date_database_failure_still_replies(local_services, caplog):  # noqa: F811
    local_services["table"].query.side_effect = RuntimeError("secret detail")
    app.handler(pick("2026-11-17"), None)
    assert "暫時無法查詢" in first_text(local_services)
    assert "secret detail" not in caplog.text


def test_date_picker_starts_from_today():
    [picker] = app.quick_reply(in_group=True).items
    assert picker.action.min == datetime.now(TAIPEI).date().isoformat()


def test_sticker_gets_usage_hint(local_services):  # noqa: F811
    app.handler(signed_event("", message=STICKER), None)
    assert first_text(local_services) == app.NOT_TEXT_TEXT


@pytest.mark.parametrize("options", [{}, {"message": STICKER}])
def test_group_chatter_is_ignored(local_services, options):  # noqa: F811
    app.handler(signed_event("本週活動", source=GROUP, **options), None)
    assert line_calls(local_services) == []


@pytest.mark.parametrize(
    ("text", "mention"),
    # LINE 的位置以 UTF-16 計算，一個 emoji 算 2
    [("@FomoLess 所有活動", (0, 9)), ("所有活動 @FomoLess", (5, 9)), ("🎉@FomoLess 所有活動", (2, 9))],
)
def test_mention_is_removed_from_the_question(local_services, monkeypatch, text, mention):  # noqa: F811
    asked = []
    monkeypatch.setattr(app, "respond_to_text", lambda question, _: asked.append(question.strip("🎉 ")) or "好")
    app.handler(signed_event(text, source=GROUP, mention=mention), None)
    assert asked == ["所有活動"]
    assert first_text(local_services) == "好"


def test_bare_mention_explains_usage(local_services):  # noqa: F811
    app.handler(signed_event("@FomoLess", source=GROUP, mention=(0, 9)), None)
    assert first_text(local_services) == app.HELP_TEXT
    assert quick_reply_labels(local_services) == ["選日期"]  # 其他按鈕送出的文字沒有 @，群組裡不會回


def test_picked_date_in_group_is_answered(local_services):  # noqa: F811
    app.handler(pick("2026-11-17", source=GROUP), None)
    assert first_text(local_services).startswith("11/17（二）的活動")


def test_joining_a_group_explains_mention(local_services):  # noqa: F811
    app.handler(signed_event("", type="join", source=GROUP), None)
    assert first_text(local_services) == app.JOIN_TEXT
