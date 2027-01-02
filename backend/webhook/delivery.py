"""LINE 事件的送達處理：交給背景執行、擋掉重複送來的事件。

LINE 要求 2 秒內回應 webhook，AI 查詢等不到那麼快，所以由同一支 Lambda 非同步呼叫自己。
"""

import json
import logging
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()

DELIVERIES_TABLE = os.environ.get("DELIVERIES_TABLE", "")
KEEP_SECONDS = 24 * 60 * 60  # 只需要擋短時間內的重送，之後由 DynamoDB 自動刪除
# 逾時就改在前台處理；兩邊都收到時由 first_delivery() 擋掉
_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 1})


def run_in_background(event: dict) -> bool:
    """用同一個請求內容非同步呼叫自己；沒有成功交出去就回 False，由呼叫端直接處理。"""
    function_name = os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    if not function_name:  # 本機執行
        return False
    try:
        boto3.client("lambda", config=_CONFIG).invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps({**event, "background": True}).encode(),
        )
        return True
    except Exception as error:
        logger.warning("Background dispatch failed: %s", type(error).__name__)
        return False


def first_delivery(event_id: str) -> bool:
    """這個 LINE 事件是不是第一次處理。查不了時當作第一次：寧可重複，也不要不回。"""
    if not DELIVERIES_TABLE:
        return True
    try:
        boto3.resource("dynamodb", config=_CONFIG).Table(DELIVERIES_TABLE).put_item(
            Item={"event_id": event_id, "expires_at": int(time.time()) + KEEP_SECONDS},
            ConditionExpression="attribute_not_exists(event_id)",
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("Duplicate LINE event skipped")
            return False
        logger.warning("Delivery check failed: %s", type(error).__name__)
        return True
    except Exception as error:
        logger.warning("Delivery check failed: %s", type(error).__name__)
        return True
