"""爬蟲 JSON 匯入 Lambda：S3 上傳 portal/*.json 後自動轉換並寫入 DynamoDB。

流程：
    S3 ObjectCreated（portal/*.json）
      → 讀取 JSON（list 或單筆 dict）
      → convert_items()：逐筆套用規則，遮蔽活動內容與場次說明個資，壞掉的那筆跳過
      → upsert_events()：先檢查補標快取，未命中才透過 enrich() 補標
      → 新增／更新（保留 created_at）／內容與快取沒變不寫入
      → EVENTS_TABLE

失敗處理：
    - 單筆轉換失敗：記 warning 後跳過（convert_items() 負責），不影響其他筆。
    - LLM／SSM 失敗、逾時或補標預算不足：保留該筆規則結果，繼續匯入，不快取失敗。
    - 整份檔案失敗（讀不到、JSON 壞掉、DynamoDB 錯誤、所有資料都轉換失敗）：直接丟出例外，
      Lambda 非同步呼叫會自動重試，重試仍失敗就送到 SQS DLQ，並觸發 CloudWatch 告警。

log 只記檔名與筆數，不記活動內文（原始 JSON 還沒遮蔽個資）。
shared/ 由 SharedPythonLayer 提供；LLM 介面由 ActivityTaggingLayer 提供。
此函式由 S3 觸發，學生傳 LINE 訊息時不會同步執行這段補標流程。
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from typing import Any
from urllib.parse import unquote_plus

import boto3

from shared.adapters.portal import from_portal_crawler
from shared.import_portal import convert_items, upsert_events
from shared.llm_tagging import TaggingUnavailable, needs_llm_tagging, suggest_tags

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# 和 template.yaml 的 S3 事件篩選一致；多檢查一次，避免手動測試時丟進其他檔案
KEY_PREFIX = "portal/"
KEY_SUFFIX = ".json"


class IngestError(Exception):
    """整份檔案無法匯入；丟出後由 Lambda 重試，最後進 DLQ。"""


def _tagging_deadline() -> float:
    """將整批補標秒數轉為單調時鐘的截止點，設定無效時停用本次補標。

    monotonic 不受系統校時影響。上限 780 秒配合 template.yaml 的 900 秒 Lambda，
    保留名義上 120 秒餘裕；實際可否再呼叫，仍需參考 Lambda context 的剩餘時間。
    """
    try:
        seconds = float(os.getenv("LLM_TAGGING_BUDGET_SECONDS", "780"))
        if not math.isfinite(seconds):
            raise ValueError("non-finite budget")
    except ValueError:
        # 設定錯誤屬於補標功能故障，不應讓原本可成功的規則匯入整批失敗。
        logger.warning("Invalid LLM_TAGGING_BUDGET_SECONDS; using rule tags only")
        seconds = 0
    return time.monotonic() + max(0, min(seconds, 780))


def parse_items(body: bytes) -> list[Any]:
    """解析爬蟲 JSON。完整 crawl 是 list；單筆範例檔是 dict，也一併接受。"""
    # utf-8-sig：容許 Windows 存檔時加上的 BOM
    data = json.loads(body.decode("utf-8-sig"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return data
    raise IngestError(f"JSON 最外層必須是 list 或 dict，實際是 {type(data).__name__}")


def process_object(
    s3, table, bucket: str, key: str, *, context: Any = None, deadline: float | None = None
) -> dict[str, Any]:
    """匯入一個 S3 物件，回傳轉換與資料庫寫入筆數。

    handler 會傳入整次 invocation 共用的 deadline；直接呼叫此函式時才自行建立。
    context 可省略供本機測試使用，正式 Lambda 則用它避免超過平台執行期限。
    """
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    items = parse_items(body)
    events, skipped = convert_items(items, from_portal_crawler)

    # 有資料卻一筆都轉不出來，多半是爬蟲輸出格式改了：當作失敗，讓告警通知
    if items and not events:
        raise IngestError(f"{key} 共 {len(items)} 筆，全部轉換失敗")

    if deadline is None:
        deadline = _tagging_deadline()

    def enrich(event, existing_tags):
        """提供給 upsert 的補標 callback；只有快取未命中的活動才會進入此處。"""
        if not needs_llm_tagging(existing_tags):
            return []
        # 留足 SDK 各階段 timeout、SSM 與批次寫入的時間，避免耗盡 Lambda 而讓整批失敗。
        reserve = 3 * float(os.getenv("LLM_TAGGING_TIMEOUT_SECONDS", "10")) + 15
        remaining = deadline - time.monotonic()
        if context is not None:
            # 取較短的期限，避免設定的補標預算比這次 Lambda 真正剩餘時間還長。
            remaining = min(remaining, context.get_remaining_time_in_millis() / 1000)
        if remaining <= reserve:
            # 不回傳 []：[] 代表成功但無新標籤，會被快取；時間不足應允許下次匯入重試。
            raise TaggingUnavailable("tagging time budget exhausted")
        return suggest_tags(event, existing_tags, raise_on_error=True)

    # 正式部署由 SAM 明確設為 true；本機未設定時維持原本只跑規則的行為。
    # 關閉時傳 None，讓同一個 upsert 仍可用於不需要 LLM 的 CLI 匯入。
    enabled = os.getenv("LLM_TAGGING_ENABLED", "false").lower() == "true"
    result = upsert_events(table, events, tag_suggester=enrich if enabled else None)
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
    # 同一事件可能含多個 S3 Record，必須共用預算，不能每處理一份檔案就重新計時。
    deadline = _tagging_deadline()
    for record in event.get("Records") or []:
        bucket = record["s3"]["bucket"]["name"]
        # S3 事件裡的 key 是 URL 編碼（空白變 +、中文變 %XX）
        key = unquote_plus(record["s3"]["object"]["key"])
        if not (key.startswith(KEY_PREFIX) and key.endswith(KEY_SUFFIX)):
            logger.warning("略過非 %s*%s 的物件：%s", KEY_PREFIX, KEY_SUFFIX, key)
            continue
        summaries.append(process_object(s3, table, bucket, key, context=context, deadline=deadline))
    return {"files": summaries}
