"""爬蟲 JSON 匯入 Lambda：S3 上傳 portal/*.json 後自動轉換並寫入 DynamoDB。

流程：
    S3 ObjectCreated（portal/*.json）
      → 讀取 JSON（list 或單筆 dict）
      → convert_items()：逐筆 from_portal_crawler() ＋ 遮蔽 description 個資，壞掉的那筆跳過
      → upsert_events()：新增／更新（保留 created_at）／內容沒變不寫入
      → EVENTS_TABLE

失敗處理：
    - 單筆轉換失敗：記 warning 後跳過（convert_items() 負責），不影響其他筆。
    - 整份檔案失敗（讀不到、JSON 壞掉、DynamoDB 錯誤、所有資料都轉換失敗）：直接丟出例外，
      Lambda 非同步呼叫會自動重試，重試仍失敗就送到 SQS DLQ，並觸發 CloudWatch 告警。

log 只記檔名與筆數，不記活動內文（原始 JSON 還沒遮蔽個資）。
shared/ 由 SharedPythonLayer 提供（見 shared/build_layer.py）。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any
from urllib.parse import unquote_plus

import boto3

from shared.adapters.portal import from_portal_crawler
from shared.import_portal import convert_items, upsert_events

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# 和 template.yaml 的 S3 事件篩選一致；多檢查一次，避免手動測試時丟進其他檔案
KEY_PREFIX = "portal/"
KEY_SUFFIX = ".json"


class IngestError(Exception):
    """整份檔案無法匯入；丟出後由 Lambda 重試，最後進 DLQ。"""


def parse_items(body: bytes) -> list[Any]:
    """解析爬蟲 JSON。完整 crawl 是 list；單筆範例檔是 dict，也一併接受。"""
    # utf-8-sig：容許 Windows 存檔時加上的 BOM
    data = json.loads(body.decode("utf-8-sig"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return data
    raise IngestError(f"JSON 最外層必須是 list 或 dict，實際是 {type(data).__name__}")


def process_object(s3, table, bucket: str, key: str) -> dict[str, Any]:
    """匯入一個 S3 物件，回傳各項筆數。"""
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    items = parse_items(body)
    events, skipped = convert_items(items, from_portal_crawler)

    # 有資料卻一筆都轉不出來，多半是爬蟲輸出格式改了：當作失敗，讓告警通知
    if items and not events:
        raise IngestError(f"{key} 共 {len(items)} 筆，全部轉換失敗")

    result = upsert_events(table, events)
    summary = {
        "key": key,
        "total": len(items),
        "converted": len(events),
        "skipped": skipped,
        "created": result.created,
        "updated": result.updated,
        "unchanged": result.skipped,
    }
    logger.info(
        "匯入完成 %s：共 %d 筆，成功 %d、跳過 %d；新增 %d、更新 %d、沒變 %d",
        key,
        summary["total"],
        summary["converted"],
        summary["skipped"],
        summary["created"],
        summary["updated"],
        summary["unchanged"],
        extra={"ingest": summary},
    )
    return summary


def handler(event: dict, context: Any) -> dict[str, Any]:
    """S3 事件進入點。一次事件通常只有一個 Record，仍逐一處理。"""
    s3 = boto3.client("s3")
    table = boto3.resource("dynamodb").Table(os.environ["EVENTS_TABLE"])

    summaries = []
    for record in event.get("Records") or []:
        bucket = record["s3"]["bucket"]["name"]
        # S3 事件裡的 key 是 URL 編碼（空白變 +、中文變 %XX）
        key = unquote_plus(record["s3"]["object"]["key"])
        if not (key.startswith(KEY_PREFIX) and key.endswith(KEY_SUFFIX)):
            logger.warning("略過非 %s*%s 的物件：%s", KEY_PREFIX, KEY_SUFFIX, key)
            continue
        summaries.append(process_object(s3, table, bucket, key))
    return {"files": summaries}
