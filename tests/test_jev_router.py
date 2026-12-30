"""Jev 輸入路由（#19 LB-3）的測試：規則、路由退回、Jev 請求格式。不連網路。"""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent

from llm import jev_router  # noqa: E402
from llm.factory import create_intent_classifier  # noqa: E402
from llm.jev_router import (  # noqa: E402
    INTENTS,
    IntentClassifier,
    JevIntentClassifier,
    Route,
    route_message,
    rule_intent,
)

LABELED = json.loads((ROOT / "tests" / "fixtures" / "jev_intents.json").read_text(encoding="utf-8"))


class FakeClassifier(IntentClassifier):
    """代替 Jev：回傳指定的意圖，或丟出指定的例外。"""

    def __init__(self, intent="unrelated", confidence=0.9, error=None):
        self.intent, self.confidence, self.error = intent, confidence, error
        self.calls = []

    def classify(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        return self.intent, self.confidence


# ---------------------------------------------------------------------
# 規則：明確的訊息不需要問 Jev
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "text, expected",
    [
        # 打招呼：整句比對，忽略標點、emoji、全半形與大小寫
        ("你好", "greeting"),
        ("您好！", "greeting"),
        ("Hello~", "greeting"),
        ("ＨＩ", "greeting"),
        ("哈囉～", "greeting"),
        ("嗨嗨😀", "greeting"),
        ("早安", "greeting"),
        # 問用法
        ("怎麼用？", "help"),
        ("使用說明", "help"),
        ("你可以做什麼", "help"),
        ("HELP", "help"),
        ("你好，怎麼用？", "help"),  # 打招呼加問用法 → 使用說明
        ("👍", "help"),  # 只有 emoji → 使用說明
        # 有明顯活動字詞：直接走活動查詢
        ("這週有講座嗎？", "activity_query"),
        ("你好，這週有講座嗎？", "activity_query"),  # 打招呼加查詢 → 查詢優先
        ("下週有餐點的活動嗎", "activity_query"),
        ("有人文藝術時數的活動嗎", "activity_query"),
        ("職涯相關的講座", "activity_query"),
        ("大一CPR 什麼時候", "activity_query"),  # TAG_CATALOG 的標籤
        ("有說明會嗎", "activity_query"),  # 「說明會」不是「說明」
        ("學習護照還差兩小時", "activity_query"),
    ],
)
def test_rules_decide_obvious_messages_without_jev(text, expected):
    classifier = FakeClassifier()

    route = route_message(text, classifier)

    assert route == Route(expected, "rule")
    assert classifier.calls == []


@pytest.mark.parametrize("item", LABELED, ids=lambda item: item["text"])
def test_rules_never_contradict_labeled_examples(item):
    """規則只有兩種結果：判斷不出來（交給 Jev），或跟標準答案一樣。"""
    assert rule_intent(item["text"]) in (None, item["intent"])


def test_labeled_examples_cover_every_intent():
    counts = {intent: sum(item["intent"] == intent for item in LABELED) for intent in INTENTS}
    assert all(count >= 4 for count in counts.values()), counts


@pytest.mark.parametrize("text", ["今天天氣如何", "幫我寫作業", "推薦我一些好玩的", "明天有什麼"])
def test_ambiguous_messages_are_left_to_jev(text):
    assert rule_intent(text) is None


# ---------------------------------------------------------------------
# 路由：Jev 的結果、以及所有失敗都退回活動查詢
# ---------------------------------------------------------------------
@pytest.mark.parametrize("intent", INTENTS)
def test_jev_decides_ambiguous_messages(intent):
    classifier = FakeClassifier(intent=intent, confidence=0.95)

    route = route_message("推薦我一些好玩的", classifier)

    assert route == Route(intent, "jev", 0.95)
    assert classifier.calls == ["推薦我一些好玩的"]


def test_without_classifier_falls_back_to_activity_query():
    assert route_message("幫我寫作業", None) == Route("activity_query", "fallback")


@pytest.mark.parametrize("error", [TimeoutError(), OSError("connection reset"), KeyError("answers")])
def test_jev_failure_falls_back_to_activity_query(error):
    route = route_message("幫我寫作業", FakeClassifier(error=error))

    assert route == Route("activity_query", "fallback")


def test_low_confidence_falls_back_to_activity_query():
    route = route_message("幫我寫作業", FakeClassifier(intent="unrelated", confidence=0.4), min_confidence=0.6)

    assert route == Route("activity_query", "fallback", 0.4)


def test_unknown_intent_falls_back_to_activity_query():
    assert route_message("幫我寫作業", FakeClassifier(intent="order_status")).intent == "activity_query"


def test_missing_confidence_is_accepted():
    assert route_message("幫我寫作業", FakeClassifier(confidence=None)) == Route("unrelated", "jev", None)


def test_logs_never_contain_user_text(caplog):
    secret_text = "幫我寫作業，我的電話是 0912345678"
    error = RuntimeError(f"request failed: {secret_text}")

    with caplog.at_level(logging.DEBUG):
        route_message(secret_text, FakeClassifier(error=error))

    assert "RuntimeError" in caplog.text
    assert "0912345678" not in caplog.text
    assert "幫我寫作業" not in caplog.text


# ---------------------------------------------------------------------
# Jev 請求與回應
# ---------------------------------------------------------------------
def jev_response(choice="unrelated", confidence=0.91):
    body = {
        "model": "jev-1.14.0",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
                "probabilities": {intent: 0.0 for intent in INTENTS},
            }
        },
        "usage": {"input_tokens": 300, "output_tokens": 0},
    }
    response = MagicMock()
    response.read.return_value = json.dumps(body).encode()
    response.__enter__.return_value = response
    return response


def test_jev_request_format_and_answer():
    classifier = JevIntentClassifier(
        api_key=" test-key ",
        endpoint="https://example.test/decide",
        model="jev-test",
        timeout=1.2,
    )

    with patch.object(jev_router.urllib.request, "urlopen", return_value=jev_response()) as urlopen:
        result = classifier.classify("幫我寫作業，電話 0912345678")

    assert result == ("unrelated", 0.91)
    request = urlopen.call_args.args[0]
    assert urlopen.call_args.kwargs["timeout"] == 1.2
    assert request.full_url == "https://example.test/decide"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer test-key"
    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == "jev-test"
    assert "0912345678" not in body["state"]["message"]  # 送出前遮蔽聯絡方式
    assert body["state"]["message"].startswith("幫我寫作業")
    question = body["questions"]["intent"]
    assert question["type"] == "choice"
    assert tuple(question["criteria"]) == INTENTS  # 活動查詢放第一個


def test_jev_rejects_unknown_choice():
    classifier = JevIntentClassifier(api_key="test-key")

    with (
        patch.object(jev_router.urllib.request, "urlopen", return_value=jev_response(choice="refund")),
        pytest.raises(ValueError),
    ):
        classifier.classify("幫我寫作業")


def test_jev_requires_api_key():
    with pytest.raises(ValueError):
        JevIntentClassifier(api_key="  ")


# ---------------------------------------------------------------------
# 建立分類器的設定
# ---------------------------------------------------------------------
def test_rules_mode_is_the_default(monkeypatch):
    monkeypatch.delenv("INTENT_CLASSIFIER", raising=False)

    assert create_intent_classifier(lambda name: pytest.fail("rules 模式不該讀金鑰")) is None


def test_jev_mode_reads_key_and_endpoint(monkeypatch):
    monkeypatch.setenv("INTENT_CLASSIFIER", "jev")
    monkeypatch.setenv("JEV_ENDPOINT", "https://openrouter.ai/api/alpha/decisions")
    monkeypatch.setenv("JEV_MODEL", "~typesafe/jev-latest")
    asked = []

    classifier = create_intent_classifier(lambda name: asked.append(name) or "test-key")

    assert asked == ["jev-api-key"]
    assert isinstance(classifier, JevIntentClassifier)
    assert classifier.endpoint == "https://openrouter.ai/api/alpha/decisions"
    assert classifier.model == "~typesafe/jev-latest"


def test_unknown_mode_is_rejected(monkeypatch):
    monkeypatch.setenv("INTENT_CLASSIFIER", "magic")

    with pytest.raises(ValueError):
        create_intent_classifier(lambda name: "test-key")


@pytest.mark.parametrize("text", ["下週天氣如何？", "這週末要幹嘛", "本週好累"])
def test_period_word_alone_is_left_to_jev(text):
    """只有期間詞、沒有活動詞的句子交給 Jev，讓它有機會判成 unrelated。"""
    classifier = FakeClassifier(intent="unrelated")

    assert route_message(text, classifier) == Route("unrelated", "jev", 0.9)
    assert classifier.calls == [text]


def test_classifier_provider_is_not_called_when_rules_decide():
    """傳入取得分類器的函式時，規則判斷得出來就不建立分類器（不讀金鑰）。"""

    def provider():
        raise AssertionError("規則已經判斷出來，不應建立分類器")

    assert route_message("這週有講座嗎", provider) == Route("activity_query", "rule")


def test_classifier_provider_is_used_when_rules_cannot_decide():
    classifier = FakeClassifier(intent="unrelated")

    assert route_message("幫我寫作業", lambda: classifier).intent == "unrelated"


@pytest.mark.parametrize("provider", [lambda: None, lambda: (_ for _ in ()).throw(KeyError("jev-api-key"))])
def test_unavailable_classifier_provider_falls_back(provider):
    assert route_message("幫我寫作業", provider) == Route("activity_query", "fallback")
