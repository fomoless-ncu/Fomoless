"""投稿海報的檢查、縮圖與 QR code 解碼（#49）。"""

from __future__ import annotations

import logging
from io import BytesIO
from typing import NamedTuple
from urllib.parse import urlsplit

import zxingcpp
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_POSTER_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000  # 檔案很小但尺寸極大的圖片會吃光 Lambda 記憶體，解碼前先擋
MAX_SIDE = 2048  # 送給模型的長邊上限；海報文字仍清楚，傳輸和 token 也少
POSTER_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class PosterError(ValueError):
    """檔案不是可用的海報圖片；訊息可以直接給主辦方看。"""


class Poster(NamedTuple):
    jpeg: bytes
    qr_urls: list[str]


def web_url(value: str) -> str | None:
    """只接受 http(s) 網址。"""
    value = value.strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or any(c.isspace() for c in value):
        return None
    return value


def _qr_urls(image: Image.Image) -> list[str]:
    """用解碼器讀 QR code，不讓 LLM 猜網址。讀不到不影響預填。"""
    try:
        codes = zxingcpp.read_barcodes(
            image.convert("L"), formats=zxingcpp.BarcodeFormats([zxingcpp.BarcodeFormat.QRCode])
        )
    except Exception as exc:
        logger.warning("QR code decoding failed: %s", type(exc).__name__)
        return []
    return list(dict.fromkeys(url for code in codes if (url := web_url(code.text))))


def read_poster(data: bytes) -> Poster:
    """以實際內容判斷格式，不相信副檔名與 Content-Type。"""
    if len(data) > MAX_POSTER_BYTES:
        raise PosterError("海報檔案太大，上限 10 MB")
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise PosterError("海報尺寸太大，請縮小後再上傳")
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except PosterError:
        raise
    except Exception as exc:  # Pillow 對壞檔會拋出多種例外
        raise PosterError("讀不到這張圖片，請改用 JPG、PNG 或 WebP") from exc
    urls = _qr_urls(image)
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    output = BytesIO()
    image.save(output, "JPEG", quality=85)
    return Poster(output.getvalue(), urls)
