"""把活動海報存到 S3 posters/，並在每個場次加上 poster_keys（CR-4，#28）。"""

import hashlib
import logging
from collections.abc import Callable
from urllib.parse import urlparse

from botocore.exceptions import ClientError

logger = logging.getLogger("fomoless.upload")

POSTER_HOST = "cis.ncu.edu.tw"  # 其他網域目前都是內文的 emoji 小圖，而且不能把 cookie 送過去
DEFAULT_IMAGE = "/images/ncu_photo.png"  # 沒放海報的活動，Portal 會顯示這張預設圖


def is_poster_url(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme == "https" and parts.netloc == POSTER_HOST and not parts.path.endswith(DEFAULT_IMAGE)


def image_type(data: bytes) -> tuple[str, str] | None:
    """看檔案開頭判斷格式 → (副檔名, Content-Type)；不是 jpg、png、webp 就回傳 None。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def poster_key(data: bytes, ext: str) -> str:
    """圖片內容 → S3 路徑。內容一樣，路徑就一樣。"""
    return f"posters/{hashlib.sha256(data).hexdigest()[:16]}.{ext}"


def upload_poster(client, bucket: str, data: bytes) -> tuple[str, bool]:
    """上傳一張圖，回傳 (key, 是不是新上傳的)。"""
    kind = image_type(data)
    if kind is None:
        raise ValueError("不是 jpg、png、webp（可能是 gif 或登入頁）")
    ext, content_type = kind
    key = poster_key(data, ext)
    try:
        # IfNoneMatch="*"：S3 上已經有這個檔案就拒絕寫入（412），不需要讀取權限
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type, IfNoneMatch="*")
    except ClientError as e:
        if e.response["Error"]["Code"] != "PreconditionFailed":
            raise
        return key, False
    return key, True


def attach_posters(records: list[dict], download: Callable[[str], bytes], client, bucket: str) -> None:
    """下載每個場次的海報並上傳，把 S3 路徑依原順序寫進 poster_keys。單張失敗只記 log，不中斷。

    失敗的那張記成 None，匯入時才分得出「沒有海報」和「這次沒拿到」，不會把原本的海報清掉。
    """
    done: dict[str, str | None] = {}  # 網址 → key；多個場次共用同一個網址時只下載一次
    new = existed = failed = 0
    for record in records:
        keys: list[str | None] = []
        for url in record.get("image_url") or []:
            if not is_poster_url(url):
                continue
            if url not in done:
                try:
                    done[url], is_new = upload_poster(client, bucket, download(url))
                    new += is_new
                    existed += not is_new
                except Exception as e:
                    done[url] = None
                    failed += 1
                    logger.warning("海報失敗，略過 %s：%s: %s", url, type(e).__name__, e)
            key = done[url]
            if key not in keys:
                keys.append(key)
        record["poster_keys"] = keys
    logger.info("海報完成：新上傳 %d 張、已存在 %d 張、失敗 %d 張", new, existed, failed)
