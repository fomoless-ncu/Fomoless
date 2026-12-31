"""投稿資料表的存取與狀態轉換（#49）。

草稿不放進活動表：投稿 API 不用登入，讓它完全沒有活動表的權限，審核通過才由審核工具寫入。

    draft（可修改）→ submitted（等審核）→ approved（已寫入活動表）
          ↑ 修改　　　　　　　　　　└→ rejected（可以修改後重新送審）

一筆投稿：submission_id、state、event（Event 草稿）、submitter_email（只用來通知，不進 Event）、
edit_token_hash、poster_key、review_note（上次退回原因）、version（這次送審的版本）、reviewed_by（誰審的）、created_at、updated_at、expires_at（DynamoDB TTL）。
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
EDITABLE_STATES = ("draft", "rejected")
QUOTA_PREFIX = "quota#"


class SubmissionError(Exception):
    """可以直接回給使用者的錯誤。"""

    def __init__(self, status: int, code: str, message: str, fields: list[dict] | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.fields = status, code, message, fields


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _expires(now: datetime, days: int) -> int:
    return int((now + timedelta(days=days)).timestamp())


def _is_condition_failure(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] in ("ConditionalCheckFailedException", "TransactionCanceledException")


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

    def create(self, submission_id: str, event: Event, email: str, poster_key: str | None, now: datetime) -> str:
        """存草稿，回傳修改權杖；資料表只存雜湊，權杖之後無法再查。"""
        token = secrets.token_urlsafe(32)
        item = {
            "submission_id": submission_id,
            "state": "draft",
            "event": event.to_dynamo_item(),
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

    def update(self, item: dict, event: Event, email: str, poster_key: str | None, now: datetime) -> None:
        """整份取代草稿；被退回的投稿修改後回到草稿。item 要先由 get_owned() 取得。"""
        self._transition(
            item["submission_id"],
            item["state"] if item["state"] in EDITABLE_STATES else "draft",
            {
                "state": "draft",
                "event": event.to_dynamo_item(),
                "submitter_email": email,
                "poster_key": poster_key,
                "updated_at": now.isoformat(),
                "expires_at": _expires(now, DRAFT_DAYS),
            },
            "已經送出審核，不能再修改",
        )

    def submit(self, item: dict, now: datetime) -> bool:
        """重複送出視為成功（使用者連點或網路重試）；這次才送出的回傳 True。"""
        if item["state"] == "submitted":
            return False
        self._transition(
            item["submission_id"],
            "draft",
            {
                "state": "submitted",
                "submitted_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "version": secrets.token_hex(4),  # 每次送審都不同，審核時核對看過的是不是這一版
            },
            "這份投稿已經處理過了",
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
        info_url: str | None,
        poster_key: str | None,
        reviewer: str,
    ) -> Event:
        """同一個交易內發布活動並更新投稿狀態，不會只做一半。"""
        draft = Event.from_dynamo_item(item["event"])
        # created_at 用核准時間：「新上架」看的是學生何時看得到
        changes = {
            "status": Status.PUBLISHED,
            "created_at": now,
            "updated_at": now,
            "info_url": info_url or draft.registration_url,
            "poster_key": poster_key,
        }
        event = Event.model_validate(draft.model_dump() | changes)
        event.content_hash = event.compute_content_hash()
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": events_table,
                            "Item": event.to_dynamo_item(),
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        }
                    },
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"submission_id": item["submission_id"]},
                            "UpdateExpression": "SET #s = :new, reviewed_at = :now, reviewed_by = :by, expires_at = :expires",
                            # 退回後可以重新送審，要確認發布的就是審核者看過的那一版
                            "ConditionExpression": "#s = :submitted AND version = :seen",
                            "ExpressionAttributeNames": {"#s": "state"},
                            "ExpressionAttributeValues": {
                                ":new": "approved",
                                ":submitted": "submitted",
                                ":seen": item["version"],
                                ":now": now.isoformat(),
                                ":by": reviewer,
                                ":expires": _expires(now, REVIEWED_DAYS),
                            },
                        }
                    },
                ]
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                raise
            raise SubmissionError(409, "invalid_state", "這份投稿不是待審核狀態，或活動已經發布") from None
        return event

    def reject(self, item: dict, reason: str, now: datetime, *, reviewer: str) -> None:
        self._transition(
            item["submission_id"],
            "submitted",
            {
                "state": "rejected",
                "review_note": reason,
                "reviewed_at": now.isoformat(),
                "reviewed_by": reviewer,
                "expires_at": _expires(now, REVIEWED_DAYS),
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
