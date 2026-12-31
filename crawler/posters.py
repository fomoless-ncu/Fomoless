"""把活動海報存到 S3 posters/，並在每個場次加上 poster_keys（CR-4，#28）。"""

import hashlib
import logging
from collections.abc import Callable
from io import BytesIO
from urllib.parse import urlparse

from botocore.exceptions import ClientError
from PIL import Image, ImageOps

logger = logging.getLogger("fomoless.upload")

POSTER_HOST = "cis.ncu.edu.tw"  # 其他網域目前都是內文的 emoji 小圖，而且不能把 cookie 送過去
DEFAULT_IMAGE = "/images/ncu_photo.png"  # 沒放海報的活動，Portal 會顯示這張預設圖

# LINE 卡片的圖片規定：JPEG 或 PNG、最大 1024×1024 px、10 MB
MAX_SIDE = 1024
MAX_BYTES = 10_000_000
KEEP_FORMATS = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png")}
JPEG_QUALITY = 85


def is_poster_url(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme == "https" and parts.netloc == POSTER_HOST and not parts.path.endswith(DEFAULT_IMAGE)


def prepare_poster(data: bytes) -> tuple[bytes, str, str]:
    """整理成 LINE 卡片能顯示的圖，回傳 (內容, 副檔名, Content-Type)。

    已經符合規定的 JPG、PNG 原樣回傳，不重複壓縮；WebP、GIF（取第一格）或太大的圖縮小後轉成 JPG。
    其他格式（可能是登入頁）或圖檔損壞時拋出例外。
    """
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        image.load()  # 真的解碼一次，下載不完整的圖在這裡就會失敗
        if image.format in KEEP_FORMATS and max(image.size) <= MAX_SIDE and len(data) <= MAX_BYTES:
            return data, *KEEP_FORMATS[image.format]
        upright = ImageOps.exif_transpose(image)  # 手機照片的方向存在 EXIF，轉檔後會遺失，先轉正
    if upright.mode.startswith("I"):  # 16-bit 灰階：直接轉檔會把超過 255 的亮度都變成白色，先換算成 8-bit
        upright = upright.convert("I").point(lambda value: value * (1 / 256)).convert("L")
    upright = upright.convert("RGBA")
    upright.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)  # 維持比例，只縮小不放大
    poster = Image.new("RGB", upright.size, "white")  # JPG 沒有透明，透明的地方補白
    poster.paste(upright, mask=upright.getchannel("A"))
    output = BytesIO()
    poster.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return output.getvalue(), *KEEP_FORMATS["JPEG"]


def poster_key(data: bytes, ext: str) -> str:
    """圖片內容（整理後）→ S3 路徑。內容一樣，路徑就一樣。"""
    return f"posters/{hashlib.sha256(data).hexdigest()[:16]}.{ext}"


def upload_poster(client, bucket: str, data: bytes) -> tuple[str, bool]:
    """整理並上傳一張圖，回傳 (key, 是不是新上傳的)。"""
    data, ext, content_type = prepare_poster(data)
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
