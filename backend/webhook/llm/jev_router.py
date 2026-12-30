"""Jev 輸入路由：在 LLM 解析之前，先判斷學生訊息的意圖（#19 LB-3）。

意圖只有四種：
    activity_query  活動查詢 → 走原本的 LLM 解析 → 活動搜尋 → 回覆
    help            使用說明 → 固定文字
    greeting        打招呼   → 固定文字
    unrelated       無關請求 → 婉拒並提示可以問什麼

判斷順序（便宜的先做）：
    1. 規則：整句是打招呼或問用法、或句子裡有明顯的活動字詞 → 直接決定，不連網路
    2. Jev：規則判斷不出來時，呼叫 TypeSafe 的 Jev（System One 決策模型）做 Choice 分類
    3. 退回活動查詢：沒有設定 Jev、呼叫失敗或逾時、信心值太低 → 一律當成 activity_query，
       讓訊息走原本的流程，學生一定收得到回覆

Jev 不是 LLM：只回傳「選哪一個」和機率，不生成文字，所以比 LLM 解析快很多也便宜很多。
這裡直接用 HTTP 呼叫，不依賴 typesafe-sdk；端點和模型可以設定，
所以同一份程式可以接 TypeSafe 官方 API，也可以接 OpenRouter 等相容服務（見 docs/jev-router.md）。

log 只記錄意圖與判斷來源，不記錄使用者原文。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast, get_args

from shared.models import TAG_CATALOG
from shared.privacy import redact_contacts

logger = logging.getLogger(__name__)

Intent = Literal["activity_query", "help", "greeting", "unrelated"]
RouteSource = Literal["rule", "jev", "fallback"]
INTENTS: tuple[str, ...] = get_args(Intent)

DEFAULT_JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_JEV_MODEL = "jev-latest"
DEFAULT_TIMEOUT_SECONDS = 1.5  # 學生在等回覆，Jev 正常是幾百毫秒，超過就放棄改走活動查詢
DEFAULT_MIN_CONFIDENCE = 0.6  # 低於這個信心值就不採用 Jev 的判斷


@dataclass(frozen=True)
class Route:
    """一則訊息的路由結果。source 說明是誰決定的：規則、Jev，或退回活動查詢。"""

    intent: Intent
    source: RouteSource
    confidence: float | None = None


class IntentClassifier(ABC):
    """規則判斷不出來時使用的意圖分類器。換供應商時只要換這個實作。"""

    @abstractmethod
    def classify(self, text: str) -> tuple[str, float | None]:
        """回傳（意圖, 信心值）。信心值不提供時為 None。失敗時直接拋出例外。"""


# =====================================================================
# 一、規則
# =====================================================================
# 去掉空白、標點、emoji，全形轉半形、英文轉小寫，讓「你好！！」「ＨＩ～」都能整句比對
_NOISE = re.compile(r"[\W_]+")


def normalize(text: str) -> str:
    return _NOISE.sub("", unicodedata.normalize("NFKC", text)).casefold()


# 整句只有這些內容才算打招呼／問用法；句子裡還有別的內容就交給後面判斷
GREETINGS = frozenset(
    map(
        normalize,
        (
            "你好",
            "您好",
            "你好啊",
            "哈囉",
            "哈嘍",
            "哈摟",
            "哈囉你好",
            "嗨",
            "嗨嗨",
            "嗨你好",
            "安安",
            "早安",
            "午安",
            "晚安",
            "早",
            "hi",
            "hello",
            "hey",
            "yo",
        ),
    )
)
HELP_PHRASES = frozenset(
    map(
        normalize,
        (
            "怎麼用",
            "要怎麼用",
            "怎麼使用",
            "如何使用",
            "使用說明",
            "使用方式",
            "說明",
            "教學",
            "幫助",
            "help",
            "功能",
            "有什麼功能",
            "你會做什麼",
            "你可以做什麼",
            "你能做什麼",
            "可以做什麼",
            "能做什麼",
            "可以問什麼",
            "要怎麼問",
            "怎麼問",
            "怎麼查",
            "怎麼查詢",
            "指令",
        ),
    )
)

# 出現這些字詞就一定是在問活動，不用再問 Jev。
# 期間詞（本週、下週、今天、週末）單獨出現不算：「下週天氣如何」不是在問活動，交給 Jev 判斷。
# 「下週有講座嗎」有「講座」，仍然直接走活動查詢。
_ACTIVITY_WORDS = (
    "活動",
    "講座",
    "演講",
    "工作坊",
    "說明會",
    "時數",
    "學習護照",
    "報名",
    "名額",
    "便當",
    "餐點",
    "點心",
    "抽獎",
    "贈品",
)
ACTIVITY_SIGNALS = tuple(dict.fromkeys(normalize(word) for word in (*_ACTIVITY_WORDS, *TAG_CATALOG) if normalize(word)))


def rule_intent(text: str) -> Intent | None:
    """用規則判斷意圖；判斷不出來回傳 None。"""
    normalized = normalize(text)
    if not normalized:
        return "help"  # 只有貼圖文字、emoji、標點：回使用說明
    if normalized in HELP_PHRASES:
        return "help"
    if normalized in GREETINGS:
        return "greeting"
    for greeting in GREETINGS:  # 「你好，怎麼用？」：打招呼加問用法，回使用說明
        if normalized.startswith(greeting) and normalized[len(greeting) :] in HELP_PHRASES:
            return "help"
    if any(signal in normalized for signal in ACTIVITY_SIGNALS):
        return "activity_query"
    return None


# =====================================================================
# 二、路由
# =====================================================================
def route_message(
    text: str,
    classifier: IntentClassifier | Callable[[], IntentClassifier | None] | None,
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> Route:
    """決定訊息要走哪條路。永遠不會拋出例外，判斷不了就當成活動查詢。

    classifier 也可以傳「取得分類器的函式」：規則判斷得出來時不會呼叫，
    不用為了打招呼、問用法去讀金鑰或建立分類器。
    """
    intent = rule_intent(text)
    if intent is not None:
        return Route(intent, "rule")
    if classifier is not None and not isinstance(classifier, IntentClassifier):
        try:
            classifier = classifier()
        except Exception as error:
            logger.warning("Jev unavailable: %s", type(error).__name__)
            classifier = None
    if classifier is None:
        return Route("activity_query", "fallback")

    try:
        choice, confidence = classifier.classify(text)
    except Exception as error:
        # 只記錯誤類型；錯誤訊息可能夾帶請求內容
        logger.warning("Jev routing failed: %s", type(error).__name__)
        return Route("activity_query", "fallback")

    if choice not in INTENTS:
        logger.warning("Jev returned an unknown intent")
        return Route("activity_query", "fallback")
    if confidence is not None and confidence < min_confidence:
        return Route("activity_query", "fallback", confidence)
    return Route(cast(Intent, choice), "jev", confidence)


# =====================================================================
# 三、Jev（TypeSafe System One）
# =====================================================================
INTENT_INSTRUCTIONS = (
    "A university student sent this message to a campus-activity LINE bot. "
    "Messages are usually in Traditional Chinese. Which intent does the message express?"
)
# 選項順序會影響 Jev 的判斷（官方文件），最常見的活動查詢放第一個
INTENT_CRITERIA = {
    "activity_query": (
        "Wants to find or ask about campus activities: events, lectures, workshops, "
        "learning-passport hours, registration, or perks such as free meals "
        "(e.g. 這週有講座嗎、有便當的活動嗎、推薦一些職涯相關的)."
    ),
    "help": "Asks how to use the bot or what it can do (e.g. 怎麼用、你可以幫我做什麼).",
    "greeting": "Only greets or makes small talk, with no request (e.g. 你好、嗨、早安、謝謝).",
    "unrelated": ("Asks for something unrelated to campus activities (e.g. 幫我寫作業、今天天氣如何、講個笑話)."),
}


class JevIntentClassifier(IntentClassifier):
    """用 Jev 的 Choice 問題分類意圖。

    endpoint 與 model 可以設定：
        TypeSafe 官方：https://api.typesafe.ai/v1/systemone、jev-latest
        OpenRouter：  https://openrouter.ai/api/alpha/decisions、~typesafe/jev-latest
                     （端點只在 OpenRouter 部落格出現、API 文件沒寫，alpha 版可能變動）
    兩者的請求格式相同（model、state、questions）。
    """

    def __init__(
        self,
        *,
        api_key: str,
        endpoint: str = DEFAULT_JEV_ENDPOINT,
        model: str = DEFAULT_JEV_MODEL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        if not api_key or not api_key.strip():
            raise ValueError("缺少 Jev API 金鑰")
        self.api_key = api_key.strip()
        self.endpoint = endpoint
        self.model = model
        self.timeout = timeout

    def build_request_body(self, text: str) -> dict:
        """送出的內容只有遮蔽過的訊息，不含 LINE userId 等身分資料。"""
        return {
            "model": self.model,
            "state": {"message": redact_contacts(text) or ""},  # 只遮信箱、電話、分機，同 LLM 解析
            "questions": {
                "intent": {
                    "type": "choice",
                    "instructions": INTENT_INSTRUCTIONS,
                    "criteria": INTENT_CRITERIA,
                },
            },
        }

    def classify(self, text: str) -> tuple[str, float | None]:
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(self.build_request_body(text), ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        # 不重試：重試會吃掉 reply token 的時間，失敗就交給 route_message 退回活動查詢
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))

        answer = payload["answers"]["intent"]
        choice = answer["choice"]
        if choice not in INTENTS:
            raise ValueError("Jev 回傳了未定義的意圖")
        confidence = answer.get("confidence")
        return choice, None if confidence is None else float(confidence)
