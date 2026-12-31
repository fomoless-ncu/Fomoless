"""投稿海報的檢查與縮圖（#49）。海報只當活動圖片，不讀上面的內容。"""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageOps

MAX_POSTER_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000  # 檔案很小但尺寸極大的圖片會吃光 Lambda 記憶體，解碼前先擋
MAX_SIDE = 1024  # LINE 卡片圖片的上限
POSTER_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class PosterError(ValueError):
    """檔案不是可用的海報圖片；訊息可以直接給主辦方看。"""


def to_jpeg(data: bytes) -> bytes:
    """重新編碼成 JPEG。以實際內容判斷格式，不相信副檔名與 Content-Type。"""
    if len(data) > MAX_POSTER_BYTES:
        raise PosterError("海報檔案太大，上限 10 MB")
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise PosterError("海報尺寸太大，請縮小後再上傳")
            image = ImageOps.exif_transpose(opened).convert("RGBA")
    except PosterError:
        raise
    except Exception as exc:  # Pillow 對壞檔會拋出多種例外
        raise PosterError("讀不到這張圖片，請改用 JPG、PNG 或 WebP") from exc
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    # JPEG 沒有透明：去背的地方補白底，直接轉換會變黑
    canvas = Image.new("RGB", image.size, "white")
    canvas.paste(image, mask=image.getchannel("A"))
    output = BytesIO()
    canvas.save(output, "JPEG", quality=85)
    return output.getvalue()
