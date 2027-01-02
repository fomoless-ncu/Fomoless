"""FomoLess LINE Webhook（M1）。

【這支程式在做什麼】
學生在 LINE 傳訊息給 FomoLess 官方帳號時，LINE 平台會把訊息送到我們的 Webhook 網址，
API Gateway 收到後交給這支 Lambda 處理：

    學生傳訊息 → LINE 平台 → API Gateway（POST /webhook）→ 這支 Lambda 的 handler()
      1. 驗證簽章：確認請求真的是 LINE 送來的，不是別人偽造的
      2. Jev 輸入路由判斷意圖：打招呼、問用法、無關請求直接回固定文字（llm/jev_router.py）
      3. 活動查詢才使用 Azure／Gemini 解析文字條件，再查詢及篩選 DynamoDB 活動資料
      4. 用 Reply API 回覆學生（免費，不計入 LINE 訊息額度）

【建議閱讀順序】
從檔案最下面的 handler() 開始往上看：handler → handle_event → respond_to_text → route_message → search_events
"""

# ---------- 匯入套件 ----------
import base64  # 解碼 API Gateway 可能用 base64 包裝的請求內容
import json
import logging  # 寫日誌，可用 `sam logs` 或 CloudWatch 查看
import os  # 讀取環境變數（template.yaml 裡設定的 EVENTS_TABLE 等）
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache, lru_cache  # 快取：同一個 Lambda 執行環境內，金鑰只需要讀一次

import boto3  # AWS 官方 Python SDK，用來存取 DynamoDB、Parameter Store
from linebot.v3 import WebhookParser  # LINE SDK：驗證簽章並解析事件
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (  # LINE SDK：送出回覆訊息
    ApiClient,
    Configuration,
    FlexMessage,
    MessageAction,
    MessagingApi,
    QuickReply,
    QuickReplyItem,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
)
from linebot.v3.webhooks import FollowEvent, MessageEvent, TextMessageContent, UserSource

from activity_flex import PARTIAL_MATCH_NOTICE, ActivityReply, build_activity_reply, build_website_reply, match_label
from llm.activity_query import ActivityQuery, ActivityQueryParser
from llm.factory import create_intent_classifier, create_query_parser
from llm.jev_router import DEFAULT_MIN_CONFIDENCE, IntentClassifier, route_message, rule_intent
from search import count_matched_tags, find_events_this_week, is_ongoing, search_events
from shared.privacy import redact_contacts

# ---------- 全域設定 ----------
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# 這兩個值由 template.yaml 的 Environment.Variables 傳進來，dev 和 prod 會不同
SSM_PREFIX = os.environ.get("SSM_PREFIX", "/fomoless/dev")  # 金鑰在 Parameter Store 的路徑前綴
FRONTEND_URL = os.environ.get("FRONTEND_URL", "").rstrip("/")  # 活動網頁的網址，「所有活動」卡片與海報用

# LLM 無法解析時，用既有關鍵字提供接下來 7 天的活動清單。
LINE_TEXT_LIMIT = 5000  # LINE 文字訊息字數上限
WEEK_KEYWORDS = ("本週", "這週", "本周", "這周", "活動")

# 完整比對固定問句，讓其他說法與複合條件沿用 AI 解析。
FIXED_ACTIVITY_QUERIES = {
    "本週活動": ActivityQuery(period="this_week"),
    "這週有什麼活動": ActivityQuery(period="this_week"),
    "這週有自我探索與生涯規劃時數的活動嗎": ActivityQuery(
        period="this_week", learning_passport_category="自我探索與生涯規劃"
    ),
    "這週有人文藝術時數的活動嗎": ActivityQuery(period="this_week", learning_passport_category="人文藝術"),
    "這週有講座嗎": ActivityQuery(period="this_week", tags=["講座"]),
    "有供餐的活動": ActivityQuery(period="upcoming", tags=["餐點"]),
    "下週有什麼活動": ActivityQuery(period="next_week"),
    "這週有線上的活動嗎": ActivityQuery(period="this_week", mode="online"),
    # #47：問卷反映查到的活動常已截止，也想看新上架的活動
    "有開放報名的活動嗎": ActivityQuery(period="upcoming", registration_open=True),
    "開放報名中的活動": ActivityQuery(period="upcoming", registration_open=True),
    "還能報名的活動": ActivityQuery(period="upcoming", registration_open=True),
    "新上架的活動": ActivityQuery(period="upcoming", newly_listed=True),
    "最近新上架的活動": ActivityQuery(period="upcoming", newly_listed=True),
    "有什麼新活動": ActivityQuery(period="upcoming", newly_listed=True),
}

ALL_ACTIVITIES_TEXT = "所有活動"  # 回一張連到活動網頁的卡片
TRY_ASKING_TEXT = "試試這樣問"  # rich menu 的按鈕（scripts/setup_rich_menu.py）

# 每則回覆下方的快速回覆，點了就送出同樣的文字；都由固定問句處理，不經過 AI。
# 打開鍵盤時 rich menu 會收起來，所以最常用的兩個放最前面。
QUICK_REPLY_TEXTS = (
    "本週活動",
    ALL_ACTIVITIES_TEXT,
    "這週有講座嗎",
    "有供餐的活動",
    "還能報名的活動",
    "最近新上架的活動",
)
QUICK_REPLY = QuickReply(
    items=[QuickReplyItem(action=MessageAction(label=text, text=text)) for text in QUICK_REPLY_TEXTS]
)

# 回覆標題的期間文字
PERIOD_LABELS = {
    "this_week": "接下來 7 天",
    "next_week": "下週",
    "upcoming": "接下來 30 天",
}
WEEKLY_HOST_QUESTION = re.compile(
    r"(?:本週|這週)\s*(?P<host>[^\s的?？!！,，。；;][^的?？!！,，。；;\r\n]*?)"
    r"\s*(?:主辦|舉辦|辦)的活動"
)

# 固定的回覆文字
WELCOME_TEXT = "歡迎加入 FomoLess！\n點下方的按鈕，或輸入「本週活動」看看接下來 7 天有哪些校內活動。"
HELP_TEXT = (
    "Hello FomoLess！👋\n"
    "直接用聊天的方式問我校內活動，例如：\n"
    "・本週活動\n"
    "・這週有講座嗎？\n"
    "・下週有餐點的活動嗎？\n"
    "・這週有人文藝術時數的活動嗎？"
)
UNRELATED_TEXT = "我只能幫你找校內活動喔！🙌\n可以問我「本週活動」或「下週有講座嗎？」"
NO_WEBSITE_TEXT = "活動網頁暫時無法開啟，先輸入「本週活動」看看吧！"  # 沒有設定 FRONTEND_URL 時
# Jev 輸入路由判斷不是活動查詢時的固定回覆
INTENT_REPLIES = {
    "greeting": WELCOME_TEXT,
    "help": HELP_TEXT,
    "unrelated": UNRELATED_TEXT,
}
# 等 AI 時的載入動畫：bot 一回覆就會消失，秒數只是上限，和 Lambda 逾時一樣長
LOADING_SECONDS = 15
LOADING_TIMEOUT_SECONDS = 1.0  # 顯示動畫本身不能拖慢回覆，超過就放棄
# Jev 信心值低於這個門檻就不採用，改走活動查詢
JEV_MIN_CONFIDENCE = float(os.environ.get("JEV_MIN_CONFIDENCE") or DEFAULT_MIN_CONFIDENCE)


@dataclass
class _Timings:
    """單則文字訊息各階段耗時（毫秒）；只含固定階段名稱與數字，不記錄使用者原文。"""

    path: str = "instant"
    verify_ms: int = 0
    route_ms: int = 0
    llm_ms: int = 0
    search_ms: int = 0
    loading_ms: int = 0
    loading_wait_ms: int = 0
    reply_ms: int = 0


def _elapsed_ms(started: float) -> int:
    """計算從 started（perf_counter）經過的毫秒數。"""
    return round((time.perf_counter() - started) * 1000)


# =====================================================================
# 一、讀取金鑰
# LINE 的金鑰不寫在程式碼裡（會被 commit 到 GitHub），而是存在 AWS Parameter Store。
# =====================================================================
@cache
def get_secret(name: str) -> str:
    """讀取金鑰：本機測試時優先讀環境變數，部署到 AWS 後讀 Parameter Store。

    Parameter Store 名稱：{SSM_PREFIX}/line-channel-secret、{SSM_PREFIX}/line-channel-access-token
    本機環境變數名稱：  LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN（寫在 env.json）
    """
    env_name = name.upper().replace("-", "_")  # line-channel-secret → LINE_CHANNEL_SECRET
    if os.environ.get(env_name):
        return os.environ[env_name]
    ssm = boto3.client("ssm")
    # WithDecryption=True：金鑰以 SecureString 加密儲存，讀取時要解密
    resp = ssm.get_parameter(Name=f"{SSM_PREFIX}/{name}", WithDecryption=True)
    return resp["Parameter"]["Value"]


@cache
def get_parser() -> WebhookParser:
    """簽章驗證器：用 Channel secret 檢查請求是否真的來自 LINE。"""
    return WebhookParser(get_secret("line-channel-secret"))


@cache
def get_line_config() -> Configuration:
    """回覆訊息用的設定：用 Channel access token 呼叫 LINE API。"""
    return Configuration(access_token=get_secret("line-channel-access-token"))


@lru_cache(maxsize=1)
def get_query_parser() -> ActivityQueryParser:
    """依供應商設定建立並快取活動查詢解析器。"""
    return create_query_parser(get_secret)


@lru_cache(maxsize=1)
def _build_intent_classifier() -> IntentClassifier | None:
    """建立並快取分類器。lru_cache 不會記住拋出的例外：讀金鑰暫時失敗時，下一則訊息會重試。"""
    return create_intent_classifier(get_secret)


def get_intent_classifier() -> IntentClassifier | None:
    """取得 Jev 輸入路由的分類器。

    沒有設定（rules 模式）時回傳 None 並快取；還沒拿到金鑰（Parameter Store 沒有 jev-api-key
    或暫時讀不到）時回傳 None 但不快取。兩種情況都只用規則判斷，不影響學生收到回覆。
    """
    try:
        return _build_intent_classifier()
    except Exception as error:
        logger.warning("Jev unavailable, routing with rules only: %s", type(error).__name__)
        return None


# =====================================================================
# 二、把活動整理成 LINE 訊息文字
# =====================================================================
def _num(v) -> str:
    """把數字轉成好看的字串：2 → "2"、Decimal("0.66") → "0.66"。
    DynamoDB 讀出來的數字是 Decimal 型別，直接印會很醜。"""
    f = float(v)
    return str(int(f)) if f.is_integer() else f"{f:g}"


def format_event_line(e: dict, tags: Sequence[str] = ()) -> str:
    """一筆活動的顯示文字，例如：
    • 11-10 10:00 院週會｜國際會議廳
      ⏱ 院週會 2h｜👥 已額滿
    進行中的活動（例如展覽）開始日期已經過了，改顯示「進行中，到 01-20 17:00」。
    第二行只在有時數、名額或福利時才會出現；有傳 tags 時最前面加上「🏷 符合 2/3」。
    """
    when = e.get("start_at", "")[5:16].replace("T", " ")  # 2026-11-10T10:00:00+08:00 → 11-10 10:00
    if is_ongoing(e):
        when = f"進行中，到 {e['end_at'][5:16].replace('T', ' ')}"
    place = f"｜{e['location']}" if e.get("location") else ""
    line = f"• {when} {e.get('title', '（未命名活動）')}{place}"

    extras = []
    if tags:
        extras.append(f"🏷 {match_label(e, tags)}")
    hours = e.get("learning_passport_hours") or []
    if hours:  # 學習護照時數，例如「⏱ 院週會 2h」
        extras.append("⏱ " + "、".join(f"{h['category']} {_num(h['hours'])}h" for h in hours))
    cap, cnt = e.get("capacity"), e.get("registered_count")
    if cap is not None and cnt is not None:  # 名額，例如「👥 64/200」或「👥 已額滿」
        extras.append("👥 已額滿" if cnt >= cap else f"👥 {_num(cnt)}/{_num(cap)}")
    if e.get("perks"):  # 福利，例如「🎁 出席即提供晚餐」
        extras.append(f"🎁 {e['perks']}")
    return line + ("\n  " + "｜".join(extras) if extras else "")


def format_events(
    events: list[dict],
    label: str = "接下來 7 天",
    tags: Sequence[str] = (),
) -> str:
    """把活動清單組成一則訊息；最多列 8 筆，避免訊息太長。tags 有值時標示每筆符合幾個標籤。"""
    if not events:
        return f"{label}還沒有收錄到活動，之後再來看看！"
    lines = [f"📅 {label}的活動："]
    if tags:
        lines.append(PARTIAL_MATCH_NOTICE)
    lines.extend(format_event_line(e, tags) for e in events[:8])
    if len(events) > 8:
        lines.append(f"…還有 {len(events) - 8} 個活動")
    text = "\n".join(lines)
    # LINE 文字訊息上限 5000 字，超過會整則被拒。
    return text if len(text) <= LINE_TEXT_LIMIT else text[: LINE_TEXT_LIMIT - 1] + "…"


# =====================================================================
# 三、回覆學生
# =====================================================================
def query_label(query: ActivityQuery) -> str:
    """回覆標題：期間加上報名狀態與上架條件，例如「接下來 30 天開放報名中」。"""
    conditions = []
    if query.newly_listed:
        conditions.append("新上架")
    if query.registration_open:
        conditions.append("開放報名中")
    return PERIOD_LABELS.get(query.period, "接下來 7 天") + "且".join(conditions)


def fixed_activity_query(text: str) -> ActivityQuery | None:
    """比對固定查詢與主辦單位問句，保留實際的主辦單位名稱。"""
    question = text.rstrip("?？").rstrip()
    if query := FIXED_ACTIVITY_QUERIES.get(question):
        return query
    if match := WEEKLY_HOST_QUESTION.fullmatch(question):
        return ActivityQuery(period="this_week", host=match["host"].strip())
    return None


def show_loading(user_id: str) -> None:
    """在一對一聊天顯示載入動畫；失敗只記 log，不影響回覆。

    在背景執行緒呼叫，並在送出回覆前等待完成，避免晚於回覆送到讓學生看到回覆後還在轉圈。
    """
    try:
        config = Configuration(access_token=get_secret("line-channel-access-token"))
        config.retries = 0  # SDK 預設連線失敗會重試 3 次，等待時間會變成好幾倍
        with ApiClient(config) as api_client:
            MessagingApi(api_client).show_loading_animation(
                ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=LOADING_SECONDS),
                _request_timeout=LOADING_TIMEOUT_SECONDS,
            )
    except Exception as error:
        logger.warning("Loading animation failed: %s", type(error).__name__)


def respond_to_text(
    text: str,
    user_id: str | None = None,
    *,
    timings: _Timings | None = None,
) -> str | ActivityReply:
    """固定查詢直接處理；其餘訊息先由 Jev 判斷意圖，活動查詢才交給 LLM 解析。

    user_id 有值（一對一聊天）時，需要等 AI 的訊息會在背景顯示載入動畫，
    並於回傳回覆內容前等待動畫請求結束。
    """
    text = text.strip()

    if not text:
        return HELP_TEXT
    question = text.rstrip("?？").rstrip()  # 跟固定問句一樣，結尾有沒有問號都算
    if question == TRY_ASKING_TEXT:
        return HELP_TEXT
    if question == ALL_ACTIVITIES_TEXT:
        return build_website_reply(f"{FRONTEND_URL}/events/") if FRONTEND_URL else NO_WEBSITE_TEXT

    query = fixed_activity_query(text)
    if query is not None and timings is not None:
        timings.path = "fixed"

    loading_thread: threading.Thread | None = None
    try:
        if query is None:
            # 規則就能判斷的打招呼、問用法會馬上回覆，不用顯示動畫
            if user_id and rule_intent(text) not in INTENT_REPLIES:

                def _run_loading(chat_id: str) -> None:
                    loading_started = time.perf_counter()
                    show_loading(chat_id)
                    if timings is not None:
                        timings.loading_ms = _elapsed_ms(loading_started)

                loading_thread = threading.Thread(target=_run_loading, args=(user_id,), daemon=True)
                loading_thread.start()
            # Jev 輸入路由：打招呼、問用法、無關請求直接回固定文字，不花 LLM 和資料庫查詢
            route_started = time.perf_counter()
            route = route_message(text, get_intent_classifier, min_confidence=JEV_MIN_CONFIDENCE)
            if timings is not None:
                timings.route_ms = _elapsed_ms(route_started)
            logger.info("Jev route: intent=%s source=%s", route.intent, route.source)
            if route.intent != "activity_query":
                if timings is not None:
                    timings.path = "route"
                return INTENT_REPLIES[route.intent]

        try:
            if query is None:
                llm_started = time.perf_counter()
                try:
                    parser = get_query_parser()  # 依設定取得 Azure 或 Gemini 解析器
                    # 送進模型前遮掉信箱、電話、分機（規則在 shared.privacy，與 Push 共用）。
                    # 不遮「王小姐」這類稱謂：那條規則會誤遮「有關專員培訓」等一般查詢，改變篩選語意。
                    # 原始 text 保留給本機關鍵字備援，不直接送進模型。
                    query = parser.parse(redact_contacts(text) or "")
                    if timings is not None:
                        timings.llm_ms = _elapsed_ms(llm_started)
                        timings.path = "ai"
                except Exception as error:
                    if timings is not None:
                        timings.llm_ms = _elapsed_ms(llm_started)
                        timings.path = "fallback"
                    logger.warning("Activity parsing failed: %s", type(error).__name__)
                    # 只有 LLM 設定或解析失敗才備援；資料庫失敗由外層處理。
                    if any(keyword in text for keyword in WEEK_KEYWORDS):
                        search_started = time.perf_counter()
                        events = find_events_this_week()
                        if timings is not None:
                            timings.search_ms = _elapsed_ms(search_started)
                        return (
                            "暫時無法解析查詢條件，先提供接下來 7 天的活動清單（未套用其他篩選條件）：\n"
                            + format_events(events)
                        )
                    return "暫時無法查詢活動，請稍後再試。"

            if query.period == "unsupported":
                return "目前支援本週、下週、開放報名中及新上架的活動查詢，請換個方式詢問。"

            # 依解析出的期間查詢資料，再套用其他條件
            search_started = time.perf_counter()
            matched = search_events(query)
            if timings is not None:
                timings.search_ms = _elapsed_ms(search_started)

            label = query_label(query)

            if not matched:
                return f"{label}沒有符合查詢條件的活動。"

            # 有活動只符合部分標籤時，才標示各活動符合幾個；全部都符合就不用多說
            partial = any(count_matched_tags(event, query.tags) < len(query.tags) for event in matched)
            tags = query.tags if partial else []
            text_reply = format_events(matched, label=label, tags=tags)
            # 本週與接下來 30 天以卡片呈現，下週沿用文字清單。
            if query.period in ("this_week", "upcoming"):
                return ActivityReply(build_activity_reply(matched, label, tags, FRONTEND_URL), text_reply)
            return text_reply

        except Exception as error:
            logger.warning("Activity query failed: %s", type(error).__name__)
            return "暫時無法查詢活動，請稍後再試。"
    finally:
        if loading_thread is not None:
            wait_started = time.perf_counter()
            loading_thread.join()
            if timings is not None:
                timings.loading_wait_ms = _elapsed_ms(wait_started)


def reply(reply_token: str, content: str | list[FlexMessage | TextMessage]) -> None:
    """用 Reply API 回覆文字或活動卡片，並附上快速回覆。

    reply_token 是 LINE 隨事件附上的「回覆憑證」，只能用一次、而且要在短時間內使用。
    用 Reply API 回覆不計入官方帳號的每月訊息額度；主動推播（Push API）才會計費。
    """
    messages = [TextMessage(text=content)] if isinstance(content, str) else content
    messages[-1].quick_reply = QUICK_REPLY  # LINE 只顯示最後一則訊息的快速回覆
    with ApiClient(get_line_config()) as api_client:
        MessagingApi(api_client).reply_message(ReplyMessageRequest(reply_token=reply_token, messages=messages))


def handle_event(event, *, verify_ms: int = 0) -> None:
    """依事件類型決定怎麼回覆。之後要新增指令（例如「訂閱」），就在這裡加判斷。"""
    if isinstance(event, FollowEvent):
        # 學生加好友（或解除封鎖）
        reply(event.reply_token, WELCOME_TEXT)
    elif isinstance(event, MessageEvent) and isinstance(event.message, TextMessageContent):
        # 先產生回覆內容，再交給 LINE Reply API。
        # 載入動畫只支援一對一聊天，群組與多人聊天室不傳 user_id
        started = time.perf_counter()
        timings = _Timings(verify_ms=verify_ms)
        user_id = event.source.user_id if isinstance(event.source, UserSource) else None
        try:
            content = respond_to_text(event.message.text, user_id, timings=timings)
            reply_started = time.perf_counter()
            if isinstance(content, ActivityReply):
                try:
                    reply(event.reply_token, content.messages)
                except Exception as error:
                    # 卡片被 LINE 拒絕（格式不符）時 reply token 尚未使用，改送文字清單。
                    logger.warning("Flex reply failed, falling back to text: %s", type(error).__name__)
                    reply(event.reply_token, content.fallback_text)
            else:
                reply(event.reply_token, content)
            timings.reply_ms = _elapsed_ms(reply_started)
        finally:
            logger.info(
                "Webhook timing: path=%s verify_ms=%d route_ms=%d llm_ms=%d search_ms=%d "
                "loading_ms=%d loading_wait_ms=%d reply_ms=%d total_ms=%d",
                timings.path,
                timings.verify_ms,
                timings.route_ms,
                timings.llm_ms,
                timings.search_ms,
                timings.loading_ms,
                timings.loading_wait_ms,
                timings.reply_ms,
                _elapsed_ms(started),
            )
    # 其他事件（貼圖、圖片、封鎖等）目前不處理


# =====================================================================
# 四、Lambda 進入點：API Gateway 收到請求後，會呼叫這個函式
# （template.yaml 裡的 Handler: app.handler 指的就是這裡）
# =====================================================================
def _response(status: int, body: str) -> dict:
    """回給 API Gateway 的格式，API Gateway 會再轉成 HTTP 回應給 LINE。"""
    return {"statusCode": status, "body": body}


def handler(event, context):
    """event：API Gateway 傳來的 HTTP 請求內容（標頭、body）；context：Lambda 執行資訊（這裡沒用到）。"""
    # 1. 取出 LINE 附上的簽章與請求內容
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}  # 標頭名稱統一轉小寫
    signature = headers.get("x-line-signature", "")
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")

    # 2. 驗證簽章：簽章不符代表不是 LINE 送來的，直接拒絕（回 400）
    verify_started = time.perf_counter()
    try:
        line_events = get_parser().parse(body, signature)
    except InvalidSignatureError:
        logger.warning("Invalid LINE signature")
        return _response(400, "Invalid signature")
    verify_ms = _elapsed_ms(verify_started)

    # 3. 一次請求可能包含多個事件，逐一處理
    for line_event in line_events:
        try:
            handle_event(line_event, verify_ms=verify_ms)
        except Exception:
            # 某個事件出錯時記錄下來，但繼續處理其他事件。
            # LINE 只需要收到 200；若回錯誤，LINE 可能重送，學生會收到重複回覆。
            logger.exception("Failed to handle event type=%s", getattr(line_event, "type", "?"))

    # 4. 告訴 LINE「收到了」
    return _response(200, json.dumps({"ok": True}))
