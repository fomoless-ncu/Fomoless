"""每週推播（#138）：把接下來 7 天符合訂閱標籤的活動，推播給有開啟推播的人。

由排程叫起來（template.yaml 的 WeeklyPushFunction，部署參數 PushEnabled 控制，預設關閉）。
有人沒送成功時最後會丟出錯誤，讓 Lambda 自動重試；已經送過的人會跳過，不會重複收到。
"""

import logging
from datetime import datetime

from app import get_line_config, get_secret, get_user_store
from line_push import QuotaExceeded, push_text
from push_service import PushResult, create_push_writer, generate_push
from search import find_events_this_week
from week import TAIPEI

logger = logging.getLogger()
logger.setLevel(logging.INFO)

STOP_BEFORE_MS = 30_000  # 剩不到 30 秒就停，剩下的人留給重試


def _writer():
    """沒有設定 AI 時用固定模板，推播照樣送。"""
    try:
        return create_push_writer(get_secret)
    except Exception as error:
        logger.warning("Push writer unavailable: %s", type(error).__name__)
        return None


def handler(event, context):
    now = datetime.now(TAIPEI)
    year, number, _ = now.isocalendar()
    week = f"{year}-W{number:02d}"
    store = get_user_store()
    events = find_events_this_week(now)
    writer = _writer()
    messages: dict[tuple[str, ...], PushResult] = {}  # 標籤相同的人共用文案，不重複呼叫 AI
    sent = failed = 0
    for user_id, subscribed in store.subscribers().items():
        if context.get_remaining_time_in_millis() < STOP_BEFORE_MS:
            failed += 1
            break
        tags = tuple(sorted(subscribed))
        try:
            profile = store.reachable_profile(user_id)
            if profile is None or profile.get("last_weekly_push") == week:
                continue
            if tags not in messages:
                messages[tags] = generate_push(events, list(tags), now=now, writer=writer)
            text = messages[tags].text
            if not text:
                continue  # 沒有符合的活動就不送
            push_text(get_line_config(), profile["line_id"], text, f"weekly|{week}")
            store.mark_weekly_push(user_id, week)
            sent += 1
        except QuotaExceeded:
            logger.error("Weekly push stopped: LINE quota or rate limit reached, sent=%d", sent)
            return {"sent": sent}  # 額度用完，重試也沒有用
        except Exception as error:
            # 不記錯誤訊息全文，裡面可能有 LINE userId
            failed += 1
            logger.warning("Weekly push failed for one user: %s", type(error).__name__)
    logger.info("Weekly push done: sent=%d failed=%d", sent, failed)
    if failed:
        raise RuntimeError("weekly push incomplete")
    return {"sent": sent}
