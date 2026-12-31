"""活動提醒（#139）：每天晚上把明天有收藏的活動推播給學生，一個人一天最多一則。

由排程叫起來（template.yaml 的 EventRemindersFunction，部署參數 PushEnabled 控制，預設關閉）。
只看目前還在架上的活動，已取消或下架的不會提醒；改期的會在新日期的前一天提醒。
"""

import logging
from datetime import datetime, timedelta
from urllib.parse import quote

from app import FRONTEND_URL, get_line_config, get_user_store
from line_push import QuotaExceeded, push_text
from search import find_events_this_week
from week import TAIPEI

logger = logging.getLogger()
logger.setLevel(logging.INFO)

STOP_BEFORE_MS = 30_000  # 剩不到 30 秒就停，剩下的人留給重試
MAX_LISTED = 10  # 一則訊息最多列幾場


def reminder_text(events: list[dict]) -> str:
    lines = ["明天有你收藏的活動："]
    for event in events[:MAX_LISTED]:
        start = datetime.fromisoformat(event["start_at"]).astimezone(TAIPEI)
        place = f"｜{event['location']}" if event.get("location") else ""
        lines.append(f"\n{event['title']}\n{start:%H:%M}{place}")
        if FRONTEND_URL:
            lines.append(f"{FRONTEND_URL}/events/#event/{quote(event['event_id'])}")
    if len(events) > MAX_LISTED:
        lines.append(f"\n還有 {len(events) - MAX_LISTED} 場，請到活動網頁查看。")
    return "\n".join(lines)


def handler(event, context):
    now = datetime.now(TAIPEI)
    tomorrow = (now + timedelta(days=1)).date()
    store = get_user_store()
    favorites: dict[str, list[dict]] = {}
    for activity in find_events_this_week(now, day=tomorrow):
        # 查詢結果也包含更早開始、還在進行的展覽，那些不用提醒
        if datetime.fromisoformat(activity["start_at"]).astimezone(TAIPEI).date() != tomorrow:
            continue
        for user_id in store.users_to_remind(activity["event_id"]):
            favorites.setdefault(user_id, []).append(activity)

    sent = failed = 0
    for user_id, activities in favorites.items():
        if context.get_remaining_time_in_millis() < STOP_BEFORE_MS:
            failed += 1
            break
        try:
            profile = store.reachable_profile(user_id)
            if profile is None:
                continue
            push_text(get_line_config(), profile["line_id"], reminder_text(activities), f"remind|{tomorrow}")
            for activity in activities:
                store.mark_reminded(user_id, activity["event_id"])
            sent += 1
        except QuotaExceeded:
            logger.error("Reminders stopped: LINE quota or rate limit reached, sent=%d", sent)
            return {"sent": sent}  # 額度用完，重試也沒有用
        except Exception as error:
            # 不記錯誤訊息全文，裡面可能有 LINE userId
            failed += 1
            logger.warning("Reminder failed for one user: %s", type(error).__name__)
    logger.info("Reminders done: sent=%d failed=%d", sent, failed)
    if failed:
        raise RuntimeError("reminders incomplete")
    return {"sent": sent}
