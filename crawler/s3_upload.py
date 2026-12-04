"""把爬蟲輸出的 JSON 上傳到 S3 ingest bucket（之後由 PU-5 的 Lambda 自動寫進 DynamoDB）。

上傳規則見 docs/crawler-upload.md：
  - 路徑：portal/<YYYY-MM-DD>T<HHMM>.json（爬取開始時間，台灣時間）
  - 上傳帳號只能 PutObject 到 portal/*.json，不能讀、列出、刪除
  - 金鑰放在本機 AWS profile（~/.aws/credentials），不進程式碼和 repo

在程式裡用：
  from s3_upload import make_client, build_key, upload_json
  client = make_client("fomoless-crawler")
  upload_json(client, "output/x.json", "fomoless-dev-ingest-<帳號ID>", build_key(start_time))
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

TAIPEI = timezone(timedelta(hours=8))
KEY_PREFIX = "portal/"
DEFAULT_PROFILE = "fomoless-crawler"
DEFAULT_REGION = "ap-east-2"
MAX_RETRIES = 3  # 第一次失敗後再試 3 次（最多 4 次）
BACKOFF_SECONDS = 5  # 每次重試前等待：5、10、20 秒
DEFAULT_LOG_FILE = "upload.log"

logger = logging.getLogger("fomoless.upload")


class UploadError(RuntimeError):
    """重試後仍然上傳失敗。"""


def build_key(when: datetime) -> str:
    """爬取時間 → S3 路徑，例如 portal/2026-12-01T0800.json（一律換成台灣時間）。"""
    if when.tzinfo is None:
        raise ValueError("when 必須帶時區，例如 datetime.now(TAIPEI)")
    return f"{KEY_PREFIX}{when.astimezone(TAIPEI):%Y-%m-%dT%H%M}.json"


def make_client(profile: str | None = DEFAULT_PROFILE, region: str = DEFAULT_REGION):
    """用本機 AWS profile 建立 S3 client。

    關掉 boto3 自己的重試（max_attempts=1），重試次數只由 upload_json() 控制，
    「重試 3 次」才會是真的 3 次。
    """
    import boto3  # 延遲 import：沒裝 boto3 的人照樣可以只跑爬蟲、不上傳
    from botocore.config import Config

    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    return session.client(
        "s3",
        region_name=region,
        config=Config(retries={"max_attempts": 1, "mode": "standard"}),
    )


def upload_json(
    client,
    path: str | Path,
    bucket: str,
    key: str,
    retries: int = MAX_RETRIES,
    backoff: float = BACKOFF_SECONDS,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """上傳一個 JSON 檔。失敗會重試 retries 次，全部失敗就寫 log 並丟出 UploadError。"""
    if not key.startswith(KEY_PREFIX) or not key.endswith(".json"):
        # 上傳帳號只能寫 portal/*.json，路徑不對一定會 AccessDenied，不如直接報錯
        raise ValueError(f"S3 路徑必須是 {KEY_PREFIX}*.json，實際是 {key}")
    sleep = sleep or time.sleep
    body = Path(path).read_bytes()

    attempts = retries + 1
    for attempt in range(1, attempts + 1):
        try:
            client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
            logger.info("上傳成功 %s → s3://%s/%s（第 %d 次，%d bytes）", path, bucket, key, attempt, len(body))
            return
        except Exception as exc:  # 網路斷線、權限、bucket 不存在…都算失敗，交給重試
            if attempt == attempts:
                logger.error(
                    "上傳失敗 %s → s3://%s/%s：重試 %d 次仍失敗，最後錯誤 %s: %s",
                    path,
                    bucket,
                    key,
                    retries,
                    type(exc).__name__,
                    exc,
                )
                raise UploadError(f"上傳 s3://{bucket}/{key} 失敗：{type(exc).__name__}: {exc}") from exc
            wait = backoff * 2 ** (attempt - 1)
            logger.warning(
                "上傳失敗（第 %d/%d 次）%s: %s，%g 秒後重試", attempt, attempts, type(exc).__name__, exc, wait
            )
            sleep(wait)


def setup_log(log_file: str | Path = DEFAULT_LOG_FILE) -> None:
    """上傳的 log 同時印到畫面和寫進本機檔案（排程沒人看畫面，要靠檔案查）。"""
    if any(isinstance(h, logging.FileHandler) for h in logger.handlers):
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(file_handler)
    logger.addHandler(console)
    logger.setLevel(logging.INFO)
    logger.propagate = False
