"""在本機從 Lambda handler 入口驗證 LINE 簽章、解析、查詢與回覆流程。

執行 python -X utf8 -m pytest tests/test_lambda_local.py -v -s 可查看模擬回覆。
使用測試金鑰及 mock 外部服務，無須 AWS 登入或實際 LINE reply token。
"""

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from flex_helpers import texts_in

import app
import search
import setup_rich_menu
from llm.activity_query import ActivityQuery
from shared.adapters.portal import from_portal_crawler
from shared.privacy import MASK, redact_contacts
from week import week_range

SECRET = "local-test-channel-secret"

# 固定「現在」為月中週三（台北 12:00），本週與下週都在同一個月，
# 避免月底執行時跨月查兩次，讓 query 呼叫次數不受實際執行日期影響。
USER_ID = "U00000000000000000000000000000000"
FIXED_NOW = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)


def signed_event(text: str, encoded: bool = False, source: dict | None = None) -> dict:
    """產生和 API Gateway 相同形狀的事件，使用測試 channel secret 計算簽章。"""
    body = json.dumps(
        {
            "destination": "Udeadbeefdeadbeefdeadbeefdeadbeef",
            "events": [
                {
                    "type": "message",
                    "mode": "active",
                    "timestamp": int(datetime.now(UTC).timestamp() * 1000),
                    "webhookEventId": "01LOCALTEST0000000000000000",
                    "deliveryContext": {"isRedelivery": False},
                    "replyToken": "00000000000000000000000000000000",
                    "source": source or {"type": "user", "userId": USER_ID},
                    "message": {"id": "1", "type": "text", "quoteToken": "q", "text": text},
                }
            ],
        },
        ensure_ascii=False,
    )
    signature = base64.b64encode(hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).digest()).decode()
    return {
        "version": "2.0",
        "headers": {"X-Line-Signature": signature},
        "body": base64.b64encode(body.encode()).decode() if encoded else body,
        "isBase64Encoded": encoded,
    }


@pytest.fixture
def local_services(monkeypatch, request):
    """提供本機 Lambda 設定及三個外部服務的替身，每次測試重建快取。"""
    settings = {
        "AI_PROVIDER": "gemini",
        "GEMINI_MODEL": "test-model",
        "GEMINI_API_KEY": "test-key",
        "AZURE_OPENAI_BASE_URL": "https://example.test/openai/v1/",
        "AZURE_OPENAI_DEPLOYMENT": "test-deployment",
        "AZURE_OPENAI_API_KEY": "test-key",
        "LINE_CHANNEL_SECRET": SECRET,
        "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(search, "EVENTS_TABLE", "local-test-events")
    # 替身每次查詢都回傳同一批活動，不往前查才不會重複；進行中的活動在 test_search.py 用 moto 測
    monkeypatch.setattr(search, "ONGOING_DAYS", 0)
    monkeypatch.delenv("INTENT_CLASSIFIER", raising=False)  # Jev 輸入路由只用規則，不連外部服務
    caches = (
        app._load_configured_secrets,
        app.get_secret,
        app.get_parser,
        app.get_line_config,
        app.get_query_parser,
        app._build_intent_classifier,
    )
    for cached in caches:
        cached.cache_clear()

    # 一般案例使用固定日期，跨月／跨年案例可另外指定。
    now = getattr(request, "param", FIXED_NOW)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(search, "datetime", clock)
    start, _ = week_range(now)
    next_monday = start + timedelta(days=7 - start.weekday())
    matching = {
        "title": "文學院講座",
        "host": "文學院",
        "perks": "提供便當",
        "start_at": (next_monday + timedelta(days=1, hours=12)).isoformat(),
        "status": "published",
    }
    table = Mock()
    table.query.return_value = {"Items": [matching, {**matching, "title": "管理學院講座", "host": "管理學院"}]}
    query = ActivityQuery(period="next_week", host="文學院", perks=["便當"])

    with (
        patch.object(search.boto3, "resource") as dynamodb,
        patch.object(app, "MessagingApi") as messaging,
        patch("llm.gemini_client.genai.Client") as gemini,
        patch("llm.azure_client.OpenAI") as azure,
        patch.object(search, "query_bounds", wraps=search.query_bounds) as bounds,
    ):
        dynamodb.return_value.Table.return_value = table
        gemini_client = gemini.return_value.__enter__.return_value
        gemini_client.models.generate_content.return_value.text = query.model_dump_json()
        azure.return_value.__enter__.return_value.responses.parse.return_value.output_parsed = query
        yield {
            "table": table,
            "dynamodb": dynamodb,
            "messaging": messaging,
            "gemini": gemini,
            "gemini_client": gemini_client,
            "azure": azure,
            "bounds": bounds,
            "next_monday": next_monday,
        }

    for cached in caches:
        cached.cache_clear()


@pytest.mark.parametrize("provider", ["gemini", "azure"])
@pytest.mark.parametrize("encoded", [False, True])
def test_signed_lambda_query(local_services, monkeypatch, provider, encoded):
    """兩個供應商均從簽章事件走到 LINE 回覆，並涵蓋 API Gateway base64 本文。"""
    monkeypatch.setenv("AI_PROVIDER", provider)

    response = app.handler(signed_event("下週文學院主辦且提供便當的活動", encoded), None)

    assert response["statusCode"] == 200
    local_services["messaging"].return_value.reply_message.assert_called_once()
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    text = request.messages[0].text
    assert "下週" in text and "文學院講座" in text
    assert "管理學院講座" not in text
    local_services["dynamodb"].assert_called_once_with("dynamodb")
    assert local_services["bounds"].call_args.args == (
        local_services["next_monday"],
        local_services["next_monday"] + timedelta(days=7),
    )
    expression = local_services["table"].query.call_args.kwargs["FilterExpression"]
    assert expression.get_expression()["values"][1] == "published"
    print(f"\n供應商 {provider}，base64={encoded}，HTTP {response['statusCode']}\n{text}")


@pytest.mark.parametrize("provider", ["gemini", "azure"])
@pytest.mark.parametrize(
    "text",
    [
        "下週文學院主辦且提供便當的活動，聯絡王小姐 test@example.org 0912-345-678 分機12345",
        "下週文學院主辦且提供便當的活動",
        "下週文學院主辦的活動，網址 https://example.org/?id=0912345678",
        "有關專員培訓的講座",  # 稱謂規則會誤遮這句，查詢只遮聯絡方式
    ],
)
def test_query_uses_shared_redaction_before_provider(local_services, monkeypatch, provider, text):
    """從 LINE 入口檢查兩家 SDK 的實際輸入；全部 API 與資料庫仍使用 mock。"""
    monkeypatch.setenv("AI_PROVIDER", provider)

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    if provider == "gemini":
        arguments = local_services["gemini_client"].models.generate_content.call_args.kwargs
        model_input = arguments["contents"]
    else:
        client = local_services["azure"].return_value.__enter__.return_value
        model_input = client.responses.parse.call_args.kwargs["input"]

    assert model_input == redact_contacts(text)
    assert "test@example.org" not in model_input
    assert "0912-345-678" not in model_input
    assert "分機12345" not in model_input
    # 不含聯絡方式的查詢及網址參數應保留原值，不改變既有篩選語意。
    if MASK not in model_input:
        assert model_input == text
    local_services["messaging"].return_value.reply_message.assert_called_once()


def test_invalid_signature_is_rejected(local_services):
    """錯誤簽章回傳 400，服務替身均不應被呼叫。"""
    event = signed_event("下週活動")
    event["headers"]["X-Line-Signature"] = "invalid-signature"

    assert app.handler(event, None)["statusCode"] == 400
    local_services["dynamodb"].assert_not_called()
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()
    local_services["messaging"].assert_not_called()


def test_fixed_this_week_query_reports_no_matches_without_ai(local_services):
    """固定查詢查無活動時，仍回覆正確期間。"""
    local_services["table"].query.return_value = {"Items": []}

    assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()
    local_services["table"].query.assert_called_once()
    local_services["messaging"].return_value.reply_message.assert_called_once()
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == "接下來 7 天沒有符合查詢條件的活動。"


@pytest.mark.parametrize(
    "local_services",
    [
        datetime(2026, 11, 25, 6, tzinfo=UTC),
        datetime(2026, 12, 29, 6, tzinfo=UTC),
    ],
    indirect=True,
)
def test_week_query_reads_both_months(local_services):
    """月底及年底的七天範圍都應查詢兩個月份，這不是重複查詢或備援重試。"""
    local_services["table"].query.return_value = {"Items": []}

    assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    assert local_services["table"].query.call_count == 2
    local_services["messaging"].return_value.reply_message.assert_called_once()


def test_this_week_tag_query_replies_with_matching_flex_card(local_services):
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    matching = {
        "title": "職涯分享",
        "tags": ["講座", "抽獎"],
        "start_at": (tomorrow + timedelta(hours=13)).isoformat(),
        "status": "published",
    }
    local_services["table"].query.return_value = {
        "Items": [matching, {**matching, "title": "國際交流", "tags": ["講座"]}],
    }
    local_services["gemini_client"].models.generate_content.return_value.text = json.dumps(
        {
            "period": "this_week",
            "tags": ["講座", "抽獎"],
        }
    )

    response = app.handler(signed_event("這週有抽獎的講座嗎？"), None)

    assert response["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    notice, message = (m.to_dict() for m in request.messages)
    assert notice["text"] == "接下來 7 天的活動，共 2 個\n依符合的標籤數排序，符合越多排越前面。"
    assert message["type"] == "flex"
    cards = [texts_in(card["body"]) for card in message["contents"]["contents"]]
    assert [card[0] for card in cards] == ["職涯分享", "國際交流"]
    assert "符合 2/2" in cards[0]
    assert "符合 1/2" in cards[1]


def tag_query_reply(local_services, items, *, period="this_week", tags=("講座", "抽獎")):
    """AI 解析出指定標籤時，回傳 LINE 收到的訊息清單。"""
    local_services["table"].query.return_value = {"Items": items}
    local_services["gemini_client"].models.generate_content.return_value.text = json.dumps(
        {"period": period, "tags": list(tags)}
    )
    assert app.handler(signed_event("有抽獎的講座嗎？"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    return [m.to_dict() for m in request.messages]


def card_day(day):
    """卡片上的日期，例如「11/12（四）」。"""
    return f"{day.month}/{day.day}（{'一二三四五六日'[day.weekday()]}）"


def tagged_session(start, title, tags, **fields):
    return {"title": title, "tags": tags, "start_at": start.isoformat(), "status": "published", **fields}


def test_full_matches_have_no_partial_match_labels(local_services):
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    messages = tag_query_reply(
        local_services, [tagged_session(tomorrow + timedelta(hours=9), "職涯分享", ["講座", "抽獎"])]
    )

    assert [m["type"] for m in messages] == ["text", "flex"]
    assert "符合" not in json.dumps(messages, ensure_ascii=False)


def test_no_tag_matched_says_no_activity(local_services):
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    messages = tag_query_reply(local_services, [tagged_session(tomorrow + timedelta(hours=9), "路跑", ["運動"])])

    assert [m["text"] for m in messages] == ["接下來 7 天沒有符合查詢條件的活動。"]


def test_text_reply_marks_partial_matches(local_services):
    """下週的查詢用文字清單回覆，一樣要標示與排序。"""
    monday = local_services["next_monday"]
    [message] = tag_query_reply(
        local_services,
        [
            tagged_session(monday + timedelta(hours=9), "國際交流", ["講座"]),
            tagged_session(monday + timedelta(hours=14), "職涯分享", ["講座", "抽獎"]),
        ],
        period="next_week",
    )

    lines = message["text"].splitlines()
    assert lines[:2] == ["📅 下週的活動：", "依符合的標籤數排序，符合越多排越前面。"]
    assert "職涯分享" in lines[2] and "符合 2/2" in lines[3]
    assert "國際交流" in lines[4] and "符合 1/2" in lines[5]


def test_card_lists_only_best_matching_sessions(local_services):
    """同活動只有第二場有抽獎時，標「符合 2/2」的卡片不能列出沒有抽獎的第一場。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    shared = {"activity_id": "100", "source": "crawler_portal", "activity_title": "系列講座"}
    _, message = tag_query_reply(
        local_services,
        [
            tagged_session(tomorrow + timedelta(hours=9), "第一場", ["講座"], **shared),
            tagged_session(tomorrow + timedelta(hours=14), "第二場", ["講座", "抽獎"], **shared),
        ],
    )

    texts = texts_in(message["contents"]["body"])
    assert "符合 2/2" in texts
    assert f"{card_day(tomorrow)}14:00" in texts
    assert "09:00" not in json.dumps(texts, ensure_ascii=False)


@pytest.mark.parametrize("text", ["本週活動", "這週有什麼活動", " 這週有什麼活動？ "])
def test_fixed_this_week_query_renders_portal_activity_as_flex(local_services, text):
    """真實 Portal 樣本從匯入格式一路轉成卡片，欄位與按鈕正確。"""
    path = Path(__file__).parent / "fixtures" / "portal" / "learning_passport_2621.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    raw["start_at"] = (tomorrow + timedelta(hours=13)).isoformat()
    raw["end_at"] = (tomorrow + timedelta(hours=17)).isoformat()
    event = from_portal_crawler(raw).to_dynamo_item()
    local_services["table"].query.return_value = {"Items": [event]}
    local_services["gemini_client"].models.generate_content.side_effect = TimeoutError()

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    message = request.messages[1].to_dict()
    assert message["type"] == "flex"
    card = message["contents"]
    assert texts_in(card["body"]) == [
        "當人文學遇見AI：研究方法、知識生產與教學實踐工作坊",
        "AI／科技",
        "時間",
        f"{card_day(tomorrow)}13:00–17:00",
        "地點",
        "文學一館A-107文學院學士班巢映電影空間",
        "時數",
        "人文藝術 3 小時",
        "報名",
        "已截止（0/80 人）",
    ]
    action = card["footer"]["contents"][0]["action"]
    assert action["label"] == "查看活動"
    assert action["uri"] == "https://cis.ncu.edu.tw/iNCU/messageNotice/activityManagement/activity/2621"
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()


@pytest.mark.parametrize("text", ["下週有什麼活動？", "下週有什麼活動?", "下週有什麼活動"])
def test_fixed_next_week_query_lists_unfiltered_events_without_ai(local_services, text):
    """固定下週問句沿用文字清單與下週的日期範圍。"""
    local_services["gemini_client"].models.generate_content.side_effect = TimeoutError()

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    message = request.messages[0].to_dict()
    assert message["type"] == "text"
    assert "下週的活動" in message["text"]
    assert "文學院講座" in message["text"]
    assert "管理學院講座" in message["text"]
    next_monday = local_services["next_monday"]
    assert local_services["bounds"].call_args.args == (next_monday, next_monday + timedelta(days=7))
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()


@pytest.mark.parametrize(
    ("text", "expected_title"),
    [
        ("這週有自我探索與生涯規劃時數的活動嗎？", "生涯實體工作坊"),
        ("這週有人文藝術時數的活動嗎？", "線上藝術講座"),
        ("這週有線上的活動嗎？", "線上藝術講座"),
        ("這週 職涯發展中心 辦的活動", "生涯實體工作坊"),
        ("這週文學院主辦的活動？", "線上藝術講座"),
    ],
)
def test_demo_filtered_query_returns_only_matching_flex_without_ai(local_services, text, expected_title):
    """Demo 篩選問句以現有活動欄位查詢，即使 AI 逾時也只回符合的卡片。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    start_at = (tomorrow + timedelta(hours=9)).isoformat()
    events = [
        {
            "title": "生涯實體工作坊",
            "start_at": start_at,
            "host": "學務處職涯發展中心",
            "mode": "onsite",
            "learning_passport_hours": [{"category": "自我探索與生涯規劃", "hours": 1}],
        },
        {
            "title": "線上藝術講座",
            "start_at": start_at,
            "host": "文學院",
            "mode": "online",
            "learning_passport_hours": [{"category": "人文藝術", "hours": 2}],
        },
        {
            "title": "混合藝術活動",
            "start_at": start_at,
            "host": "外語中心",
            "mode": "hybrid",
            "learning_passport_hours": [{"category": "人文藝術", "hours": 0}],
        },
    ]
    local_services["table"].query.return_value = {"Items": events}
    local_services["gemini_client"].models.generate_content.side_effect = TimeoutError()

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    message = request.messages[1].to_dict()
    assert message["type"] == "flex"
    assert message["contents"]["type"] == "bubble"
    assert message["contents"]["body"]["contents"][0]["text"] == expected_title
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()


def test_this_week_groups_matching_sessions_in_one_card(local_services):
    """同活動的多場次合併成一張卡，逐場列出時間與地點。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    session = {
        "event_id": "portal-1",
        "activity_id": "100",
        "source": "crawler_portal",
        "activity_title": "CPR 急救訓練",
        "title": "CPR 第一場",
        "start_at": (tomorrow + timedelta(hours=9)).isoformat(),
        "location": "第一教室",
        "status": "published",
    }
    second = {
        **session,
        "event_id": "portal-2",
        "title": "CPR 第二場",
        "start_at": (tomorrow + timedelta(hours=14)).isoformat(),
        "location": "第二教室",
    }
    other = {
        **session,
        "event_id": "manual-1",
        "activity_id": None,
        "activity_title": None,
        "title": "職涯分享",
        "start_at": (tomorrow + timedelta(days=1, hours=9)).isoformat(),
        "location": None,
    }
    local_services["table"].query.return_value = {"Items": [second, other, session]}
    local_services["gemini_client"].models.generate_content.return_value.text = ActivityQuery(
        period="this_week"
    ).model_dump_json()

    assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    cards = request.messages[1].to_dict()["contents"]["contents"]
    assert [card["body"]["contents"][0]["text"] for card in cards] == ["CPR 急救訓練", "職涯分享"]
    texts = texts_in(cards[0]["body"])
    assert f"{card_day(tomorrow)}09:00｜第一教室" in texts
    assert f"{card_day(tomorrow)}14:00｜第二教室" in texts
    assert "以下資訊以最近一場為準" in texts
    # 沒有活動網址：不放「查看活動」按鈕（行事曆按鈕不受影響）
    assert "查看活動" not in [b["action"]["label"] for b in cards[1].get("footer", {}).get("contents", [])]


def test_this_week_counts_hidden_activities_after_grouping(local_services):
    """合併後超過 8 個活動時，附文字說明未顯示的數量。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    events = [
        {
            "event_id": f"event-{number}",
            "activity_id": f"activity-{number}",
            "title": f"活動 {number}",
            "start_at": (tomorrow + timedelta(hours=number)).isoformat(),
            "status": "published",
        }
        for number in range(9)
    ]
    extra_session = {**events[0], "event_id": "extra-session"}
    local_services["table"].query.return_value = {"Items": [extra_session, *events]}
    local_services["gemini_client"].models.generate_content.return_value.text = ActivityQuery(
        period="this_week"
    ).model_dump_json()

    assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    cards = request.messages[1].to_dict()["contents"]["contents"]
    assert len(cards) == 8
    assert cards[-1]["body"]["contents"][0]["text"] == "活動 7"
    assert request.messages[2].text == "還有 1 個活動未顯示。"


def test_this_week_paraphrase_also_gets_flex(local_services):
    """一般活動問句由 AI 解析，篩選後用卡片呈現。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    event = {
        "title": "線上職涯分享",
        "start_at": (tomorrow + timedelta(hours=9)).isoformat(),
        "status": "published",
        "mode": "online",
    }
    onsite = {**event, "title": "實體職涯分享", "mode": "onsite"}
    local_services["table"].query.return_value = {"Items": [event, onsite]}
    local_services["gemini_client"].models.generate_content.return_value.text = ActivityQuery(
        period="this_week", mode="online"
    ).model_dump_json()

    assert app.handler(signed_event("我想找這週能線上參加的活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    message = request.messages[1].to_dict()
    assert message["type"] == "flex"
    assert message["contents"]["body"]["contents"][0]["text"] == "線上職涯分享"
    local_services["gemini_client"].models.generate_content.assert_called_once()


def test_flex_rejected_falls_back_to_text(local_services):
    """LINE 拒絕卡片時改送文字清單，學生不會收不到回覆。"""
    tomorrow, _ = week_range(FIXED_NOW + timedelta(days=1))
    event = {"title": "職涯分享", "start_at": (tomorrow + timedelta(hours=9)).isoformat(), "status": "published"}
    local_services["table"].query.return_value = {"Items": [event]}
    local_services["gemini_client"].models.generate_content.return_value.text = ActivityQuery(
        period="this_week"
    ).model_dump_json()
    reply_message = local_services["messaging"].return_value.reply_message
    reply_message.side_effect = [RuntimeError("400 Bad Request"), None]

    assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    assert reply_message.call_count == 2
    fallback = reply_message.call_args.args[0].messages[0]
    assert "職涯分享" in fallback.text


def test_missing_provider_uses_keyword_fallback(local_services, monkeypatch):
    """缺少 AI 設定時仍提供本週清單，並明確說明未套用篩選條件。"""
    monkeypatch.delenv("AI_PROVIDER")

    assert app.handler(signed_event("本週有線上的活動嗎？"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert "接下來 7 天" in request.messages[0].text
    assert "未套用其他篩選條件" in request.messages[0].text
    local_services["table"].query.assert_called_once()
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()


def test_ai_failure_uses_keyword_fallback(local_services):
    """AI 逾時時提供基本清單，提醒原本的下週與福利條件未套用。"""
    local_services["gemini_client"].models.generate_content.side_effect = TimeoutError()

    assert app.handler(signed_event("下週有便當的活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert "暫時無法解析查詢條件" in request.messages[0].text
    assert "接下來 7 天" in request.messages[0].text
    assert "未套用其他篩選條件" in request.messages[0].text
    local_services["table"].query.assert_called_once()


def test_ai_failure_without_keyword_sends_retry_message(local_services):
    """AI 失效且沒有活動關鍵字時，不查詢資料庫，回覆稍後再試。"""
    local_services["gemini_client"].models.generate_content.side_effect = TimeoutError()

    # 「你好」現在由 Jev 輸入路由直接回歡迎詞，改用規則判斷不出來、會走到 AI 的句子
    assert app.handler(signed_event("推薦我一些好玩的"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert "暫時無法查詢" in request.messages[0].text
    local_services["dynamodb"].assert_not_called()


# ---------------------------------------------------------------------
# Jev 輸入路由（#19）
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "text, expected",
    [
        ("你好", app.WELCOME_TEXT),
        ("哈囉～", app.WELCOME_TEXT),
        ("怎麼用？", app.HELP_TEXT),
        ("你好，可以做什麼？", app.HELP_TEXT),
    ],
)
def test_greeting_and_help_reply_without_ai_or_database(local_services, text, expected):
    """打招呼、問用法由規則判斷，直接回固定文字，不呼叫 LLM、不查資料庫。"""
    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == expected
    local_services["gemini"].assert_not_called()
    local_services["dynamodb"].assert_not_called()


RICH_MENU_TEXTS = [
    button.target
    for tab in setup_rich_menu.TABS
    for row in tab.rows
    for button in row
    if not button.target.startswith("/")
]


@pytest.mark.parametrize("text", dict.fromkeys([*app.QUICK_REPLY_TEXTS, *RICH_MENU_TEXTS]))
def test_menu_and_quick_reply_texts_answer_without_ai(local_services, monkeypatch, text):
    """rich menu 與快速回覆送出的文字都不經過 AI，回覆下方也都附上快速回覆。"""
    monkeypatch.setattr(app, "FRONTEND_URL", "https://example.cloudfront.net")
    classifier = Mock(side_effect=AssertionError("不該呼叫 Jev"))
    monkeypatch.setattr(app, "get_intent_classifier", classifier)

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    labels = [item.action.text for item in request.messages[-1].quick_reply.items]
    assert labels[:2] == ["本週活動", "所有活動"]
    local_services["gemini"].assert_not_called()
    local_services["azure"].assert_not_called()


@pytest.mark.parametrize("text", ["所有活動", "所有活動？", "所有活動 ?"])
def test_all_activities_replies_with_website_card(local_services, monkeypatch, text):
    monkeypatch.setattr(app, "FRONTEND_URL", "https://example.cloudfront.net")

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    message = request.messages[0].to_dict()
    assert message["type"] == "flex"
    button = message["contents"]["footer"]["contents"][0]
    assert button["action"]["uri"] == "https://example.cloudfront.net/events/"
    local_services["dynamodb"].assert_not_called()


def test_all_activities_without_website_url_replies_without_ai(local_services, monkeypatch):
    """本機沒有設定 FRONTEND_URL 時也回固定文字，不會落到 AI 解析。"""
    monkeypatch.setattr(app, "FRONTEND_URL", "")

    assert app.handler(signed_event("所有活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == app.NO_WEBSITE_TEXT
    local_services["gemini"].assert_not_called()


def test_switching_rich_menu_tab_sends_no_reply(local_services):
    """切換分頁時 LINE 會送 postback 事件，不用回覆學生。"""
    event = json.loads(signed_event("x")["body"])
    event["events"][0].pop("message")
    event["events"][0] |= {
        "type": "postback",
        "postback": {"data": "tab=help", "params": {"newRichMenuAliasId": "help", "status": "SUCCESS"}},
    }
    body = json.dumps(event)
    signature = base64.b64encode(hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).digest()).decode()

    response = app.handler({"headers": {"X-Line-Signature": signature}, "body": body}, None)
    assert response["statusCode"] == 200
    local_services["messaging"].assert_not_called()


class StubClassifier:
    """代替 Jev 的分類器。"""

    def __init__(self, intent=None, error=None):
        self.intent, self.error = intent, error

    def classify(self, text):
        if self.error:
            raise self.error
        return self.intent, 0.9


def test_jev_unrelated_reply_without_ai_or_database(local_services, monkeypatch):
    """規則判斷不出來、Jev 判斷為無關請求時，婉拒並提示可以問什麼。"""
    monkeypatch.setattr(app, "get_intent_classifier", lambda: StubClassifier(intent="unrelated"))

    assert app.handler(signed_event("幫我寫作業"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == app.UNRELATED_TEXT
    local_services["gemini"].assert_not_called()
    local_services["dynamodb"].assert_not_called()


def test_jev_failure_still_answers_as_activity_query(local_services, monkeypatch):
    """Jev 逾時時退回活動查詢，學生照樣收到 LLM 解析後的結果。"""
    monkeypatch.setattr(app, "get_intent_classifier", lambda: StubClassifier(error=TimeoutError()))

    assert app.handler(signed_event("推薦我一些好玩的"), None)["statusCode"] == 200
    local_services["gemini"].assert_called()
    local_services["table"].query.assert_called()


def test_jev_without_api_key_routes_with_rules_only(local_services, monkeypatch):
    """jev 模式但 Parameter Store 沒有金鑰時，不讓 webhook 壞掉，改用規則判斷。"""
    monkeypatch.setenv("INTENT_CLASSIFIER", "jev")
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    real_get_secret = app.get_secret

    def get_secret_without_jev(name):
        if name == "jev-api-key":
            raise KeyError(name)  # 模擬 Parameter Store 找不到這個金鑰
        return real_get_secret(name)

    monkeypatch.setattr(app, "get_secret", get_secret_without_jev)

    assert app.get_intent_classifier() is None
    assert app.handler(signed_event("你好"), None)["statusCode"] == 200


def test_jev_key_failure_is_retried_on_next_message(local_services, monkeypatch):
    """第一次讀金鑰暫時失敗時不快取 None，Parameter Store 恢復後下一則訊息就能用 Jev。"""
    monkeypatch.setenv("INTENT_CLASSIFIER", "jev")
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    real_get_secret = app.get_secret
    attempts = []

    def flaky_get_secret(name):
        if name == "jev-api-key":
            attempts.append(name)
            if len(attempts) == 1:
                raise TimeoutError("SSM 暫時無法連線")
            return "test-jev-key"
        return real_get_secret(name)

    monkeypatch.setattr(app, "get_secret", flaky_get_secret)

    assert app.get_intent_classifier() is None
    assert app.get_intent_classifier() is not None
    assert app.get_intent_classifier() is app.get_intent_classifier()  # 成功後才快取
    assert len(attempts) == 2


def test_database_failure_does_not_retry_as_keyword_query(local_services):
    """AI 成功但資料庫失敗時，回覆錯誤，避免備援重複查詢相同資料庫。"""
    local_services["table"].query.side_effect = RuntimeError("database unavailable")

    assert app.handler(signed_event("下週文學院的活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert "暫時無法查詢" in request.messages[0].text
    local_services["table"].query.assert_called_once()


def test_empty_database_result(local_services):
    """資料庫回傳空清單時，回覆對應期間的查無符合條件訊息。"""
    local_services["table"].query.return_value = {"Items": []}

    assert app.handler(signed_event("下週文學院的活動"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == "下週沒有符合查詢條件的活動。"


# ---------------------------------------------------------------------
# #47 開放報名中與新上架
# ---------------------------------------------------------------------
def upcoming_items(local_services, *events):
    """接下來 30 天會跨兩個月查兩次：第一個月回傳活動，第二個月回傳空的。"""
    local_services["table"].query.side_effect = [{"Items": list(events)}, {"Items": []}]
    local_services["table"].query.return_value = None


def session(title, days, **fields):
    start, _ = week_range(FIXED_NOW + timedelta(days=days))
    return {"title": title, "status": "published", "start_at": (start + timedelta(hours=13)).isoformat(), **fields}


def reply_text(local_services) -> str:
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    return json.dumps([m.to_dict() for m in request.messages], ensure_ascii=False)


@pytest.mark.parametrize("text", ["有開放報名的活動嗎？", "還能報名的活動", "開放報名中的活動"])
def test_open_registration_query_lists_only_open_sessions_without_ai(local_services, text):
    """問卷：「問這週有什麼活動可能已經截止」→ 只列還能報名的，下個月的也查得到。"""
    upcoming_items(
        local_services,
        session(
            "下個月工作坊",
            20,
            registration_status="open",
            registration_start="2026-11-01T12:00:00+08:00",
            registration_end="2026-12-01T12:00:00+08:00",
        ),
        session("已截止講座", 2, registration_status="closed"),
        session("額滿說明會", 3, registration_status="open", capacity=30, registered_count=30),
    )

    assert app.handler(signed_event(text), None)["statusCode"] == 200
    reply = reply_text(local_services)
    assert "下個月工作坊" in reply
    assert "已截止講座" not in reply and "額滿說明會" not in reply
    assert "接下來 30 天開放報名中" in reply
    local_services["gemini"].assert_not_called()
    assert local_services["table"].query.call_count == 2  # 11 月與 12 月


def test_newly_listed_query_without_ai(local_services):
    """問卷：「改成新上架的活動可能比較適合」→ 7 天內第一次收錄的活動。"""
    upcoming_items(
        local_services,
        session("剛上架", 10, created_at="2026-11-10T09:00:00+08:00"),
        session("上個月上架", 5, created_at="2026-10-20T09:00:00+08:00"),
    )

    assert app.handler(signed_event("新上架的活動"), None)["statusCode"] == 200
    reply = reply_text(local_services)
    assert "剛上架" in reply and "上個月上架" not in reply
    assert "接下來 30 天新上架" in reply
    local_services["gemini"].assert_not_called()


def test_open_registration_with_no_match_says_so(local_services):
    upcoming_items(local_services, session("已截止講座", 2, registration_status="closed"))

    assert app.handler(signed_event("有開放報名的活動嗎"), None)["statusCode"] == 200
    request = local_services["messaging"].return_value.reply_message.call_args.args[0]
    assert request.messages[0].text == "接下來 30 天開放報名中沒有符合查詢條件的活動。"


def test_llm_parsed_registration_condition_is_applied(local_services):
    """LLM 解析出「這週」＋「還能報名」時，只查本週並套用報名狀態。"""
    local_services["table"].query.return_value = {
        "Items": [
            session("本週開放", 1, registration_status="open", registration_end="2026-11-20T12:00:00+08:00"),
            session("本週截止", 2, registration_status="closed"),
        ]
    }
    local_services["gemini_client"].models.generate_content.return_value.text = json.dumps(
        {
            "period": "this_week",
            "tags": ["講座"],
            "registration_open": True,
        }
    )
    for item in local_services["table"].query.return_value["Items"]:
        item["tags"] = ["講座"]

    assert app.handler(signed_event("這週還能報名的講座"), None)["statusCode"] == 200
    reply = reply_text(local_services)
    assert "本週開放" in reply and "本週截止" not in reply
    assert "接下來 7 天開放報名中" in reply


# ---------------------------------------------------------------------
# #124 等 AI 時顯示載入動畫
# ---------------------------------------------------------------------
AI_QUESTION = "下週文學院主辦且提供便當的活動"


def line_calls(local_services) -> list[str]:
    """依序列出呼叫過的 LINE API。"""
    return [name for name, _, _ in local_services["messaging"].return_value.method_calls]


def test_loading_animation_shows_before_ai_reply(local_services):
    assert app.handler(signed_event(AI_QUESTION), None)["statusCode"] == 200

    # 動畫比回覆晚到的話，學生會看到回覆後還在轉圈
    assert line_calls(local_services) == ["show_loading_animation", "reply_message"]
    call = local_services["messaging"].return_value.show_loading_animation.call_args
    assert call.args[0].to_dict() == {"chatId": USER_ID, "loadingSeconds": app.LOADING_SECONDS}
    assert call.kwargs["_request_timeout"] == app.LOADING_TIMEOUT_SECONDS


@pytest.mark.parametrize("text", ["本週活動", "所有活動", "試試這樣問", "你好", "你好，可以做什麼？"])
def test_no_loading_animation_for_instant_replies(local_services, text):
    app.handler(signed_event(text), None)
    assert line_calls(local_services) == ["reply_message"]


@pytest.mark.parametrize(
    "source",
    [
        {"type": "group", "groupId": "C" + "0" * 32, "userId": USER_ID},
        {"type": "room", "roomId": "R" + "0" * 32, "userId": USER_ID},
    ],
)
def test_no_loading_animation_outside_one_on_one_chat(local_services, source):
    app.handler(signed_event(AI_QUESTION, source=source), None)
    assert line_calls(local_services) == ["reply_message"]


def test_loading_animation_failure_does_not_block_reply(local_services, caplog):
    show = local_services["messaging"].return_value.show_loading_animation
    show.side_effect = RuntimeError(f"rejected {USER_ID}")

    assert app.handler(signed_event(AI_QUESTION), None)["statusCode"] == 200

    assert "文學院講座" in reply_text(local_services)
    assert "RuntimeError" in caplog.text
    assert USER_ID not in caplog.text


# ---------------------------------------------------------------------
# 冷啟動預熱：批次讀取 SSM 金鑰與 Init 預載
# ---------------------------------------------------------------------
def test_get_secret_loads_configured_ssm_secrets_in_single_batch(local_services, monkeypatch):
    """雲端無環境變數金鑰時，透過單次 get_parameters 批次取回所有需要的金鑰。"""
    for env_name in (
        "LINE_CHANNEL_SECRET",
        "LINE_CHANNEL_ACCESS_TOKEN",
        "AZURE_OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "JEV_API_KEY",
    ):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("AI_PROVIDER", "azure")
    monkeypatch.setenv("INTENT_CLASSIFIER", "jev")

    prefix = f"{app.SSM_PREFIX}/"
    ssm = Mock()
    ssm.get_parameters.return_value = {
        "Parameters": [
            {"Name": f"{prefix}line-channel-secret", "Value": "s-line"},
            {"Name": f"{prefix}line-channel-access-token", "Value": "s-token"},
            {"Name": f"{prefix}azure-openai-api-key", "Value": "s-azure"},
            {"Name": f"{prefix}jev-api-key", "Value": "s-jev"},
        ]
    }
    with patch.object(app.boto3, "client", return_value=ssm) as boto_client:
        assert app.get_secret("line-channel-secret") == "s-line"
        assert app.get_secret("line-channel-access-token") == "s-token"
        assert app.get_secret("azure-openai-api-key") == "s-azure"
        assert app.get_secret("jev-api-key") == "s-jev"

    boto_client.assert_called_once_with("ssm", config=app._SSM_CONFIG)
    assert app._SSM_CONFIG.connect_timeout == 2
    assert app._SSM_CONFIG.read_timeout == 2
    assert app._SSM_CONFIG.retries == {"total_max_attempts": 1}
    ssm.get_parameters.assert_called_once_with(
        Names=[
            f"{prefix}line-channel-secret",
            f"{prefix}line-channel-access-token",
            f"{prefix}azure-openai-api-key",
            f"{prefix}jev-api-key",
        ],
        WithDecryption=True,
    )
    ssm.get_parameter.assert_not_called()


def test_missing_secret_in_batch_falls_back_and_retries(local_services, monkeypatch):
    """批次讀取缺少選用金鑰（如 jev-api-key）時不快取失敗，補齊後可再次讀取成功。"""
    for env_name in ("LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN", "GEMINI_API_KEY", "JEV_API_KEY"):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("INTENT_CLASSIFIER", "jev")

    prefix = f"{app.SSM_PREFIX}/"
    ssm = Mock()
    ssm.get_parameters.return_value = {
        "Parameters": [
            {"Name": f"{prefix}line-channel-secret", "Value": "s-line"},
            {"Name": f"{prefix}line-channel-access-token", "Value": "s-token"},
            {"Name": f"{prefix}gemini-api-key", "Value": "s-gemini"},
        ],
        "InvalidParameters": [f"{prefix}jev-api-key"],
    }
    ssm.get_parameter.side_effect = [
        KeyError("ParameterNotFound"),
        {"Parameter": {"Value": "s-jev-later"}},
    ]

    with patch.object(app.boto3, "client", return_value=ssm):
        assert app.get_secret("line-channel-secret") == "s-line"
        with pytest.raises(KeyError):
            app.get_secret("jev-api-key")
        assert app.get_secret("jev-api-key") == "s-jev-later"


def test_batch_secret_failure_falls_back_to_single_read_and_still_replies(local_services, monkeypatch, caplog):
    """批次讀取金鑰失敗時改成單筆讀取：LINE 仍收到 200，學生仍收到回覆，log 不含錯誤內文。"""
    event = signed_event("本週活動")  # 先用測試金鑰簽章，再拿掉環境變數
    secrets = {name: os.environ[name.upper().replace("-", "_")] for name in app._configured_secret_names()[:2]}
    for name in secrets:
        monkeypatch.delenv(name.upper().replace("-", "_"))
    ssm = Mock()
    ssm.get_parameters.side_effect = TimeoutError("secret-token-should-not-leak")
    ssm.get_parameter.side_effect = lambda Name, WithDecryption: {
        "Parameter": {"Value": secrets[Name.removeprefix(f"{app.SSM_PREFIX}/")]}
    }

    with patch.object(app.boto3, "client", return_value=ssm):
        assert app.handler(event, None)["statusCode"] == 200

    local_services["messaging"].return_value.reply_message.assert_called_once()
    assert "TimeoutError" in caplog.text
    assert "secret-token-should-not-leak" not in caplog.text


def test_warmup_on_init_preloads_sdk_and_handles_failures_safely(local_services, monkeypatch, caplog):
    """Init 預熱失敗時只記錯誤類型不拋錯、不快取失敗，也不外洩例外內文。"""
    for env_name in ("LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN", "GEMINI_API_KEY"):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("AI_PROVIDER", "gemini")

    prefix = f"{app.SSM_PREFIX}/"
    ssm = Mock()
    ssm.get_parameters.side_effect = [
        TimeoutError("secret-token-should-not-leak"),
        {"Parameters": [{"Name": f"{prefix}line-channel-secret", "Value": "recovered-secret"}]},
    ]

    with (
        patch.object(app, "preload_llm_sdk", side_effect=ImportError("internal-sdk-detail")) as preload,
        patch.object(app.boto3, "client", return_value=ssm),
    ):
        app.warmup_on_init()
        preload.assert_called_once()
        # Init 失敗不得被快取，後續真實請求應可重試成功
        assert app.get_secret("line-channel-secret") == "recovered-secret"

    assert "ImportError" in caplog.text
    assert "TimeoutError" in caplog.text
    assert "internal-sdk-detail" not in caplog.text
    assert "secret-token-should-not-leak" not in caplog.text
