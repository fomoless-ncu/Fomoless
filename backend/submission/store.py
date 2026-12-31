"""投稿資料表的存取與狀態轉換（#49）。

草稿不放進活動表：投稿 API 不用登入，讓它完全沒有活動表的權限，審核通過才由審核工具寫入。

    draft（可修改）→ submitted（等審核）→ approved（已寫入活動表）
          ↑ 修改　　　　　　　　　　└→ rejected（可以修改後重新送審）

已發布的也可以修改（approved → draft → 再審一次），核准前線上的活動不變；申請取消同樣要審核，
核准後是 cancelled，不能再改。

一筆投稿：submission_id、state、event（Event 草稿，第一場）、sessions（其他場次，只存 SESSION_FIELDS）、submitter_email（只用來通知，不進 Event）、
edit_token_hash、poster_key、review_note（上次退回原因）、version（這次送審的版本）、reviewed_by（誰審的）、created_at、updated_at、expires_at（DynamoDB TTL）、
published（線上的版本，第一場是完整的 Event，其他場次同 sessions；沒發布過就沒有）、cancel（這次送審的是取消申請）。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from shared.models import Event, Source, Status, make_event_id

# 投稿含 email，不永久保存；等審核的投稿不會過期
DRAFT_DAYS = 30
REVIEWED_DAYS = 90
EDITABLE_STATES = ("draft", "rejected", "approved")
QUOTA_PREFIX = "quota#"
# 每個場次不同的欄位。其他欄位都跟第一場一樣，不重複存：DynamoDB 一筆最多 400 KB
SESSION_FIELDS = ("event_id", "start_at", "end_at", "location", "created_at", "info_url")


class SubmissionError(Exception):
    """可以直接回給使用者的錯誤。"""

    def __init__(self, status: int, code: str, message: str, fields: list[dict] | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.fields = status, code, message, fields


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _expires(now: datetime, days: int, published: list[dict] | None = None) -> int:
    """已發布的從活動結束開始算，活動前才都能修改。"""
    ends = [datetime.fromisoformat(e.get("end_at") or e["start_at"]) for e in published or []]
    return int((max([now, *ends]) + timedelta(days=days)).timestamp())


def _is_condition_failure(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] in ("ConditionalCheckFailedException", "TransactionCanceledException")


def compact(events: list[Event]) -> list[dict]:
    """其他場次只留 SESSION_FIELDS。"""
    return [{k: v for k, v in e.to_dynamo_item().items() if k in SESSION_FIELDS} for e in events]


def expand(first: dict, others: list[dict]) -> list[Event]:
    """compact() 的反向：每個場次還原成完整的 Event。"""
    shared = {k: v for k, v in first.items() if k not in SESSION_FIELDS}
    return [Event.from_dynamo_item(item) for item in (first, *(shared | s for s in others))]


class SubmissionStore:
    def __init__(self, table: Any):
        self.table = table

    # ---- 主辦方 ----
    def use_quota(self, action: str, limit: int, now: datetime) -> None:
        """每日次數上限；API 不用登入，要避免 AI 費用失控。"""
        try:
            self.table.update_item(
                Key={"submission_id": f"{QUOTA_PREFIX}{action}#{now:%Y-%m-%d}"},
                UpdateExpression="ADD used :one SET expires_at = :expires",
                ConditionExpression="attribute_not_exists(used) OR used < :limit",
                ExpressionAttributeValues={":one": 1, ":limit": limit, ":expires": _expires(now, 2)},
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                raise
            raise SubmissionError(429, "daily_limit", "今天的次數已達上限，請明天再試") from None

    @staticmethod
    def new_id() -> tuple[str, str]:
        """新的投稿編號，以及核准後在活動表的 event_id。"""
        submission_id = secrets.token_hex(16)
        return submission_id, make_event_id(Source.HOST_SUBMISSION, submission_id)

    def create(self, submission_id: str, events: list[Event], email: str, poster_key: str | None, now: datetime) -> str:
        """存草稿，回傳修改權杖；資料表只存雜湊，權杖之後無法再查。"""
        token = secrets.token_urlsafe(32)
        item = {
            "submission_id": submission_id,
            "state": "draft",
            "event": events[0].to_dynamo_item(),
            "sessions": compact(events[1:]),
            "submitter_email": email,
            "edit_token_hash": _hash(token),
            "poster_key": poster_key,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "expires_at": _expires(now, DRAFT_DAYS),
        }
        self.table.put_item(Item=item, ConditionExpression=Attr("submission_id").not_exists())
        return token

    def get_owned(self, submission_id: str, token: str) -> dict:
        """編號不存在和權杖錯誤的回應一樣，不透露投稿是否存在。"""
        item = self.table.get_item(Key={"submission_id": submission_id}, ConsistentRead=True).get("Item")
        if not item or not hmac.compare_digest(item.get("edit_token_hash", ""), _hash(token)):
            raise SubmissionError(404, "not_found", "找不到這份投稿")
        return item

    def update(self, item: dict, events: list[Event], email: str, poster_key: str | None, now: datetime) -> None:
        """整份取代草稿；被退回或已發布的投稿修改後回到草稿。item 要先由 get_owned() 取得。"""
        self._transition(
            item["submission_id"],
            item["state"] if item["state"] in EDITABLE_STATES else "draft",
            {
                "state": "draft",
                "event": events[0].to_dynamo_item(),
                "sessions": compact(events[1:]),
                "submitter_email": email,
                "poster_key": poster_key,
                "updated_at": now.isoformat(),
                "expires_at": _expires(now, DRAFT_DAYS, item.get("published")),
            },
            "審核中或已取消的投稿不能修改",
        )

    def submit(self, item: dict, now: datetime, *, cancel: bool = False) -> bool:
        """送審，或申請取消已發布的活動。重複送出視為成功（使用者連點或網路重試）；這次才送出的回傳 True。"""
        if item["state"] == "submitted" and item.get("cancel", False) == cancel:
            return False
        if cancel and not item.get("published"):
            raise SubmissionError(409, "invalid_state", "活動還沒發布，不用申請取消")
        self._transition(
            item["submission_id"],
            item["state"] if cancel and item["state"] in EDITABLE_STATES else "draft",
            {
                "state": "submitted",
                "cancel": cancel,
                "submitted_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "version": secrets.token_hex(4),  # 每次送審都不同，審核時核對看過的是不是這一版
            },
            "正在審核或已經處理過了，請重新整理後再看一次",
            remove="expires_at",
        )
        return True

    # ---- 審核者（review.py）----
    def list_submitted(self) -> list[dict]:
        kwargs: dict = {"FilterExpression": Attr("state").eq("submitted")}
        items: list[dict] = []
        while True:
            page = self.table.scan(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return sorted(items, key=lambda i: i["submitted_at"])
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def get(self, submission_id: str) -> dict:
        item = self.table.get_item(Key={"submission_id": submission_id}, ConsistentRead=True).get("Item")
        if not item or "state" not in item:
            raise SubmissionError(404, "not_found", "找不到這份投稿")
        return item

    def approve(
        self,
        item: dict,
        events_table: str,
        now: datetime,
        *,
        frontend_url: str,
        poster_key: str | None,
        reviewer: str,
    ) -> Event:
        """同一個交易內發布（或更新、取消）活動並更新投稿狀態，不會只做一半。回傳第一場。"""
        published = item.get("published") or []
        live = {e.event_id: e for e in expand(published[0], published[1:])} if published else {}
        cancel = item.get("cancel", False)
        events = []
        for draft in [] if cancel else expand(item["event"], item.get("sessions") or []):
            changes = {
                "status": Status.PUBLISHED,
                # 「新上架」看的是學生何時第一次看得到，之後的修改不算
                "created_at": live[draft.event_id].created_at if draft.event_id in live else now,
                "updated_at": now,
                "info_url": f"{frontend_url}/events/#event/{draft.event_id}",
                "poster_key": poster_key,
            }
            events.append(Event.model_validate(draft.model_dump() | changes))
        kept = {e.event_id for e in events}
        # 整個取消，或修改時拿掉的場次；已經辦完的不算取消
        dropped = [
            e.model_copy(update={"status": Status.CANCELLED, "updated_at": now})
            for e in live.values()
            if e.event_id not in kept and (e.end_at or e.start_at) > now
        ]
        for event in (*events, *dropped):
            event.content_hash = event.compute_content_hash()
        if events:
            published = [events[0].to_dynamo_item(), *compact(events[1:])]
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    *(
                        {
                            "Put": {
                                "TableName": events_table,
                                "Item": event.to_dynamo_item(),
                                "ConditionExpression": "attribute_exists(event_id)"
                                if event.event_id in live
                                else "attribute_not_exists(event_id)",
                            }
                        }
                        for event in (*events, *dropped)
                    ),
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"submission_id": item["submission_id"]},
                            "UpdateExpression": "SET #s = :new, published = :published, "
                            "reviewed_at = :now, reviewed_by = :by, expires_at = :expires REMOVE review_note",
                            # 退回後可以重新送審，要確認發布的就是審核者看過的那一版
                            "ConditionExpression": "#s = :submitted AND version = :seen",
                            "ExpressionAttributeNames": {"#s": "state"},
                            "ExpressionAttributeValues": {
                                ":new": "cancelled" if cancel else "approved",
                                ":published": published,
                                ":submitted": "submitted",
                                ":seen": item["version"],
                                ":now": now.isoformat(),
                                ":by": reviewer,
                                ":expires": _expires(now, REVIEWED_DAYS, published),
                            },
                        }
                    },
                ]
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                raise
            raise SubmissionError(409, "invalid_state", "這份投稿已經處理過，請重新整理後再看一次") from None
        return events[0] if events else next(iter(live.values()))

    def reject(self, item: dict, reason: str, now: datetime, *, reviewer: str) -> None:
        self._transition(
            item["submission_id"],
            "submitted",
            {
                "state": "rejected",
                "review_note": reason,
                "reviewed_at": now.isoformat(),
                "reviewed_by": reviewer,
                "expires_at": _expires(now, REVIEWED_DAYS, item.get("published")),
            },
            "這份投稿不是待審核狀態，或主辦方重新送審過",
            version=item["version"],
        )

    def _transition(
        self,
        submission_id: str,
        expected: str,
        values: dict,
        conflict: str,
        *,
        remove: str | None = None,
        version: str | None = None,
    ) -> None:
        """只有目前狀態（和看過的版本）符合才寫入，避免送審後又被另一個分頁覆蓋。"""
        condition = Attr("state").eq(expected)
        if version:
            condition &= Attr("version").eq(version)
        names = {f"#{key}": key for key in values}
        expression = "SET " + ", ".join(f"#{key} = :{key}" for key in values)
        if remove:
            expression += f" REMOVE {remove}"
        try:
            self.table.update_item(
                Key={"submission_id": submission_id},
                UpdateExpression=expression,
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues={f":{k}": v for k, v in values.items()},
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                raise
            raise SubmissionError(409, "invalid_state", conflict) from None
