"""測試用：把 dev 已結束的活動複製一份，日期整批往後推（DB-10，#97）。

學期末沒有接下來的活動，LINE 查詢又只看真實時間，所以複製舊活動當測試資料。原本的活動不會被改到。

用法（在 repo 根目錄執行，需要 dev 資料表的讀寫權限）：
    # 先看會寫入幾筆、日期落在哪裡，不寫入
    python scripts/shift_events.py --table fomoless-dev-events --dry-run

    # 11/17 起的活動往後推 43 天（11/17 → 12/30）
    python scripts/shift_events.py --table fomoless-dev-events

    # 測完刪掉所有測試活動
    python scripts/shift_events.py --table fomoless-dev-events --delete

測試活動的 event_id 固定是「test-shift-原本的 id」，重跑只會覆寫同一批，爬蟲重新匯入也不會蓋掉。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import boto3
from boto3.dynamodb.conditions import Attr
from pydantic import ValidationError

from shared.import_portal import REGION, write_events
from shared.models import TAIPEI, Event, RegistrationStatus, Status, now_taipei

ID_PREFIX = "test-shift-"
TITLE_PREFIX = "【測試】"
MAX_TITLE_CHARS = 120  # 同 Event.title 的長度上限


def shift_event(event: Event, days: int, now: datetime) -> Event:
    """複製成日期往後推 days 天的測試活動；month 由 Event 依新的 start_at 重新計算。"""
    delta = timedelta(days=days)

    def later(value: datetime | None) -> datetime | None:
        return value + delta if value else None

    def mark(title: str | None) -> str | None:
        return f"{TITLE_PREFIX}{title}"[:MAX_TITLE_CHARS] if title else None

    opens, closes = later(event.registration_start), later(event.registration_end)
    status = event.registration_status
    # 已結束的活動多半存成 closed，不改的話推了日期還是顯示「已截止」
    in_window = closes is not None and now < closes and (opens is None or opens <= now)
    if status == RegistrationStatus.CLOSED and in_window and not event.is_full:
        status = RegistrationStatus.OPEN

    return Event.model_validate(
        {
            **event.model_dump(),
            "event_id": ID_PREFIX + event.event_id,
            "activity_id": ID_PREFIX + event.activity_id if event.activity_id else None,
            "title": mark(event.title),
            "activity_title": mark(event.activity_title),
            "start_at": later(event.start_at),
            "end_at": later(event.end_at),
            "registration_start": opens,
            "registration_end": closes,
            "registration_status": status,
        }
    )


def _scan(table, **request: Any) -> Iterator[dict[str, Any]]:
    """讀完整張表：一次最多回 1 MB，要接著讀下一頁。"""
    while True:
        resp = table.scan(**request)
        yield from resp["Items"]
        if not resp.get("LastEvaluatedKey"):
            return
        request["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def build_test_events(table, *, days: int, start: date, now: datetime) -> tuple[list[Event], int]:
    """選出 start 之後、現在已經結束的已發布場次並推移日期。回傳 (測試活動, 驗證失敗而跳過的筆數)。"""
    since = datetime.combine(start, time(), TAIPEI).isoformat()
    condition = (
        Attr("status").eq(Status.PUBLISHED.value)
        & Attr("start_at").gte(since)
        & ~Attr("event_id").begins_with(ID_PREFIX)
    )
    shifted: list[Event] = []
    invalid = 0
    for item in _scan(table, FilterExpression=condition):
        try:
            event = Event.from_dynamo_item(item)
            # 還沒結束的真實活動不複製，避免同一場出現兩次。
            # 沒有 end_at 時 LINE 當天都還查得到（week.has_ended()），隔天起才算結束
            ended = event.end_at <= now if event.end_at else event.start_at.date() < now.date()
            if ended:
                shifted.append(shift_event(event, days, now))
        except ValidationError:
            invalid += 1
    return sorted(shifted, key=lambda e: e.start_at), invalid


def delete_test_events(table) -> int:
    """刪除所有測試活動，回傳刪掉的筆數。"""
    condition = Attr("event_id").begins_with(ID_PREFIX)
    ids = [item["event_id"] for item in _scan(table, FilterExpression=condition, ProjectionExpression="event_id")]
    with table.batch_writer() as batch:
        for event_id in ids:
            batch.delete_item(Key={"event_id": event_id})
    return len(ids)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="複製已結束的活動並把日期往後推，當作 dev 測試資料")
    parser.add_argument("--table", required=True, help="資料表名稱，例如 fomoless-dev-events；不接受 prod")
    parser.add_argument("--days", type=int, default=43, help="往後推幾天（預設 43：11/17 → 12/30）")
    parser.add_argument(
        "--from", dest="start", type=date.fromisoformat, default=date(2026, 11, 17), help="從哪天的活動開始推"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="只印出結果，不寫入")
    action.add_argument("--delete", action="store_true", help="刪掉所有測試活動")
    args = parser.parse_args(argv)
    if "prod" in args.table.lower():
        parser.error("測試活動不能寫進 prod 資料表")
    if args.days <= 0:
        parser.error("--days 要大於 0")

    table = boto3.resource("dynamodb", region_name=REGION).Table(args.table)
    if args.delete:
        print(f"已刪除 {delete_test_events(table)} 筆測試活動")
        return 0

    events, invalid = build_test_events(table, days=args.days, start=args.start, now=now_taipei())
    if invalid:
        print(f"跳過 {invalid} 筆格式不符的活動")
    if not events:
        print("沒有符合條件的活動")
        return 0
    span = f"{events[0].start_at:%Y-%m-%d}～{events[-1].start_at:%Y-%m-%d}"
    if args.dry_run:
        print(f"[dry-run] 會寫入 {len(events)} 筆測試活動，日期 {span}（未寫入）")
        return 0
    print(f"已寫入 {write_events(table, events)} 筆測試活動，日期 {span}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
