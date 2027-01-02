"""使用者與訂閱資料表的存取（docs/user-subscription-design.md）。

一位使用者有三種項目：

    PK=LINE#<line_id>   SK=LINK          LINE 帳號對應到哪個 user_id
    PK=USER#<user_id>   SK=PROFILE       推播開關與管道
    PK=USER#<user_id>   SK=SUB#<訂閱鍵>  一個訂閱一筆，GSI1 用訂閱鍵反查訂閱者

不存姓名、暱稱與大頭貼。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from shared.models import VALID_SUBSCRIPTION_KEYS

BLOCKED_DAYS = 30  # 封鎖官方帳號後，資料保留幾天


@dataclass(frozen=True)
class Settings:
    subscriptions: list[str] = field(default_factory=list)
    notifications_enabled: bool = True
    registered: bool = False  # 存過一次才是 True


class UserStore:
    def __init__(self, table: Any):
        self.table = table

    def _link(self, line_id: str, now: datetime) -> dict | None:
        """LINE 帳號的對照項。過期但 TTL 還沒刪掉的視為不存在。"""
        item = self.table.get_item(Key={"PK": f"LINE#{line_id}", "SK": "LINK"}, ConsistentRead=True).get("Item")
        return None if item and item.get("expires_at", now.timestamp()) < now.timestamp() else item

    def _create_link(self, line_id: str, now: datetime) -> dict:
        item = {"PK": f"LINE#{line_id}", "SK": "LINK", "entity_type": "LINK", "user_id": str(uuid.uuid4())}
        try:
            self.table.put_item(
                Item=item, ConditionExpression=Attr("PK").not_exists() | Attr("expires_at").lt(int(now.timestamp()))
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            # 同一個人同時送出兩次：用先建好的那一筆
            return self.table.get_item(Key={"PK": item["PK"], "SK": "LINK"}, ConsistentRead=True)["Item"]
        return item

    def _items(self, user_id: str) -> list[dict]:
        # 一位使用者最多 1 筆主檔＋36 筆訂閱，遠小於單次查詢的 1 MB，不用分頁
        return self.table.query(KeyConditionExpression=Key("PK").eq(f"USER#{user_id}"), ConsistentRead=True)["Items"]

    def set_blocked(self, line_id: str, blocked: bool, now: datetime) -> None:
        """封鎖時讓全部項目 30 天後過期，解除封鎖時取消。推播開關不動，保留使用者自己的選擇。"""
        link = self._link(line_id, now)
        if link is None:
            return
        update: dict[str, Any] = {"UpdateExpression": "REMOVE expires_at"}
        if blocked:
            expires_at = int((now + timedelta(days=BLOCKED_DAYS)).timestamp())
            update = {
                "UpdateExpression": "SET expires_at = :at",
                "ExpressionAttributeValues": {":at": expires_at},
            }
        self.table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.table.name,
                        "Key": {"PK": item["PK"], "SK": item["SK"]},
                        "ConditionExpression": "attribute_exists(PK)",  # 不要把剛取消的訂閱寫回來
                        **update,
                    }
                }
                for item in [link, *self._items(link["user_id"])]
            ]
        )

    def settings(self, line_id: str, now: datetime) -> Settings:
        link = self._link(line_id, now)
        if link is None:
            return Settings()
        items = self._items(link["user_id"])
        profile = next((i for i in items if i["SK"] == "PROFILE"), None)
        if profile is None:
            return Settings()
        return Settings(
            subscriptions=[i["subscription_key"] for i in items if i["SK"].startswith("SUB#")],
            notifications_enabled=profile["notifications_enabled"],
            registered=True,
        )

    # ---- 推播 ----
    def subscribers(self) -> dict[str, set[str]]:
        """每個有訂閱的人，以及他訂閱了哪些標籤。"""
        found: dict[str, set[str]] = {}
        for key in sorted(VALID_SUBSCRIPTION_KEYS):
            request: dict[str, Any] = {
                "IndexName": "TagSubscriptionIndex",
                "KeyConditionExpression": Key("GSI1PK").eq(f"TAG#{key}"),
            }
            while True:
                page = self.table.query(**request)
                for item in page["Items"]:
                    found.setdefault(item["PK"].removeprefix("USER#"), set()).add(key)
                if "LastEvaluatedKey" not in page:
                    break
                request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return found

    def reachable_profile(self, user_id: str) -> dict | None:
        """可以推播的人的主檔；關掉推播或封鎖官方帳號時回傳 None。"""
        item = self.table.get_item(Key={"PK": f"USER#{user_id}", "SK": "PROFILE"}, ConsistentRead=True).get("Item")
        if not item or not item["notifications_enabled"] or "expires_at" in item:
            return None
        return item

    def mark_weekly_push(self, user_id: str, week: str) -> None:
        self.table.update_item(
            Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
            UpdateExpression="SET last_weekly_push = :week",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={":week": week},
        )

    def save(self, line_id: str, subscriptions: set[str], notifications_enabled: bool, now: datetime) -> None:
        """整批覆寫設定。每個訂閱鍵都寫一次（有選就寫入、沒選就刪除），重送的結果相同。"""
        link = self._link(line_id, now) or self._create_link(line_id, now)
        user_id = link["user_id"]
        pk, stamp, name = f"USER#{user_id}", now.isoformat(), self.table.name
        # 封鎖官方帳號的人資料會在 30 天後刪除，這時新增的訂閱要一起過期
        expires = {"expires_at": link["expires_at"]} if "expires_at" in link else {}
        profile = {
            "entity_type": "PROFILE",
            "user_id": user_id,
            "line_id": line_id,
            "notifications_enabled": notifications_enabled,
            "notification_frequency": "weekly",
            "updated_at": stamp,
            **expires,
        }
        writes: list[dict] = [
            {
                "Update": {
                    "TableName": name,
                    "Key": {"PK": pk, "SK": "PROFILE"},
                    "UpdateExpression": "SET created_at = if_not_exists(created_at, :updated_at), "
                    + ", ".join(f"{key} = :{key}" for key in profile),
                    "ExpressionAttributeValues": {f":{key}": value for key, value in profile.items()},
                }
            }
        ]
        for key in sorted(VALID_SUBSCRIPTION_KEYS):
            item = {"PK": pk, "SK": f"SUB#{key}"}
            if key in subscriptions:
                item |= {
                    "GSI1PK": f"TAG#{key}",
                    "GSI1SK": pk,
                    "entity_type": "SUBSCRIPTION",
                    "user_id": user_id,
                    "subscription_key": key,
                    **expires,
                }
                writes.append({"Put": {"TableName": name, "Item": item}})
            else:
                writes.append({"Delete": {"TableName": name, "Key": item}})
        self.table.meta.client.transact_write_items(TransactItems=writes)
