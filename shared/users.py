"""使用者與訂閱資料表的存取（docs/user-subscription-design.md）。

一位使用者有四種項目：

    PK=LINE#<line_id>   SK=LINK          LINE 帳號對應到哪個 user_id
    PK=USER#<user_id>   SK=PROFILE       推播開關與管道
    PK=USER#<user_id>   SK=SUB#<訂閱鍵>  一個訂閱一筆，GSI1 用訂閱鍵反查訂閱者
    PK=USER#<user_id>   SK=FAV#<event_id>  一個收藏一筆，GSI1 用活動反查還沒提醒的人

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
FAVORITE_DAYS = 30  # 活動開始後，收藏再保留幾天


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
        # 主檔和訂閱，不含收藏（FAV# 排在 PROFILE 前面）。最多 37 筆，遠小於單次查詢的 1 MB，不用分頁
        condition = Key("PK").eq(f"USER#{user_id}") & Key("SK").gte("PROFILE")
        return self.table.query(KeyConditionExpression=condition, ConsistentRead=True)["Items"]

    def _query_all(self, **request: Any) -> list[dict]:
        items: list[dict] = []
        while True:
            page = self.table.query(**request)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return items
            request["ExclusiveStartKey"] = page["LastEvaluatedKey"]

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
            registered="updated_at" in profile,  # 只收藏過活動的人也有主檔，但還沒存過訂閱
        )

    # ---- 推播 ----
    def subscribers(self) -> dict[str, set[str]]:
        """每個有訂閱的人，以及他訂閱了哪些標籤。"""
        found: dict[str, set[str]] = {}
        for key in sorted(VALID_SUBSCRIPTION_KEYS):
            for user_id in self._users_in_index(f"TAG#{key}"):
                found.setdefault(user_id, set()).add(key)
        return found

    def _users_in_index(self, value: str) -> list[str]:
        items = self._query_all(IndexName="TagSubscriptionIndex", KeyConditionExpression=Key("GSI1PK").eq(value))
        return [item["PK"].removeprefix("USER#") for item in items]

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

    # ---- 收藏（#139） ----
    def favorites(self, line_id: str, now: datetime) -> list[str]:
        link = self._link(line_id, now)
        if link is None:
            return []
        condition = Key("PK").eq(f"USER#{link['user_id']}") & Key("SK").begins_with("FAV#")
        items = self._query_all(KeyConditionExpression=condition, ConsistentRead=True)
        return [item["SK"].removeprefix("FAV#") for item in items]

    def add_favorite(self, line_id: str, event_id: str, start_at: str, now: datetime) -> None:
        link = self._link(line_id, now) or self._create_link(line_id, now)
        pk = f"USER#{link['user_id']}"
        # 沒存過訂閱的人也要有主檔，提醒才知道要送給誰；已經有主檔就不動裡面的設定
        profile = {
            "entity_type": "PROFILE",
            "user_id": link["user_id"],
            "line_id": line_id,
            "notifications_enabled": True,
            "created_at": now.isoformat(),
        }
        if "expires_at" in link:
            profile["expires_at"] = link["expires_at"]
        self.table.update_item(
            Key={"PK": pk, "SK": "PROFILE"},
            UpdateExpression="SET " + ", ".join(f"{key} = if_not_exists({key}, :{key})" for key in profile),
            ExpressionAttributeValues={f":{key}": value for key, value in profile.items()},
        )
        expires = max(datetime.fromisoformat(start_at), now) + timedelta(days=FAVORITE_DAYS)
        self.table.put_item(
            Item={
                "PK": pk,
                "SK": f"FAV#{event_id}",
                "GSI1PK": f"EVENT#{event_id}",
                "GSI1SK": pk,
                "entity_type": "FAVORITE",
                "expires_at": int(expires.timestamp()),
            }
        )

    def remove_favorite(self, line_id: str, event_id: str, now: datetime) -> None:
        link = self._link(line_id, now)
        if link is not None:
            self.table.delete_item(Key={"PK": f"USER#{link['user_id']}", "SK": f"FAV#{event_id}"})

    def users_to_remind(self, event_id: str) -> list[str]:
        """收藏了這場活動、還沒提醒過的人。"""
        return self._users_in_index(f"EVENT#{event_id}")

    def mark_reminded(self, user_id: str, event_id: str) -> None:
        """從索引拿掉，之後就查不到，同一場不會再提醒；收藏本身還在。"""
        self.table.update_item(
            Key={"PK": f"USER#{user_id}", "SK": f"FAV#{event_id}"},
            UpdateExpression="REMOVE GSI1PK, GSI1SK",
            ConditionExpression="attribute_exists(PK)",  # 不要把剛取消的收藏寫回來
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
