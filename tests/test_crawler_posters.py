"""爬蟲上傳海報（crawler/posters.py）的測試：用 moto 模擬 S3，不連真的 AWS 和學校網站。"""

import hashlib
from io import BytesIO

import boto3
import pytest
from moto import mock_aws
from PIL import Image

import posters

BUCKET = "fomoless-dev-ingest-123456789012"
BASE = "https://cis.ncu.edu.tw/iNCU/messageNotice/activityManagement/activity/showImage/"


def picture(fmt: str, size=(40, 30), color="navy", mode="RGB", **options) -> bytes:
    output = BytesIO()
    Image.new(mode, size, color).save(output, fmt, **options)
    return output.getvalue()


PNG = picture("PNG")
JPG = picture("JPEG")


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def s3_keys(s3) -> list[str]:
    return [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]


def key_of(data: bytes, ext: str) -> str:
    return f"posters/{hashlib.sha256(data).hexdigest()[:16]}.{ext}"


def uploaded(s3, data: bytes) -> Image.Image:
    """上傳後從 S3 讀回來的圖。"""
    key, _ = posters.upload_poster(s3, BUCKET, data)
    stored = s3.get_object(Bucket=BUCKET, Key=key)
    assert key.endswith(".jpg")
    assert stored["ContentType"] == "image/jpeg"
    image = Image.open(BytesIO(stored["Body"].read()))
    assert image.format == "JPEG"
    return image


@pytest.mark.parametrize("data, ext, content_type", [(PNG, "png", "image/png"), (JPG, "jpg", "image/jpeg")])
def test_small_jpg_and_png_are_stored_unchanged(s3, data, ext, content_type):
    key, is_new = posters.upload_poster(s3, BUCKET, data)
    assert (key, is_new) == (key_of(data, ext), True)
    assert s3.get_object(Bucket=BUCKET, Key=key)["ContentType"] == content_type
    assert s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() == data


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_large_poster_is_shrunk_to_line_limit(s3, fmt):
    """直式大海報縮到 1024 以內，比例不變。"""
    assert uploaded(s3, picture(fmt, (1500, 3000))).size == (512, 1024)


def test_small_webp_becomes_jpg_without_enlarging(s3):
    assert uploaded(s3, picture("WEBP")).size == (40, 30)


def test_animated_gif_becomes_jpg_of_first_frame(s3):
    output = BytesIO()
    first, second = (Image.new("RGB", (40, 30), color) for color in ("black", "white"))
    first.save(output, "GIF", save_all=True, append_images=[second])
    image = uploaded(s3, output.getvalue())
    assert image.size == (40, 30)
    assert max(image.getpixel((5, 5))) < 10


def test_16_bit_grayscale_keeps_brightness(s3):
    """中灰色轉檔後還是中灰色，不會變成全白。"""
    image = uploaded(s3, picture("PNG", (1500, 3000), color=32768, mode="I;16"))
    assert image.getpixel((5, 5)) == pytest.approx((128, 128, 128), abs=2)


def test_transparent_area_becomes_white(s3):
    image = uploaded(s3, picture("WEBP", color=(0, 0, 0, 0), mode="RGBA", lossless=True))
    assert image.getpixel((5, 5)) == (255, 255, 255)


def test_rotated_photo_is_turned_upright(s3):
    """EXIF 標示要轉 90 度的照片，轉檔後不會躺著。"""
    exif = Image.Exif()
    exif[0x0112] = 6
    assert uploaded(s3, picture("JPEG", (2048, 1024), exif=exif)).size == (512, 1024)


@pytest.mark.parametrize(
    "data",
    [b"<html>login</html>", picture("BMP"), picture("PNG", (300, 300))[:-60]],
    ids=["html", "bmp", "truncated"],
)
def test_unusable_image_is_not_uploaded(s3, data):
    with pytest.raises(OSError):
        posters.upload_poster(s3, BUCKET, data)
    assert s3_keys(s3) == []


def test_same_image_in_two_sessions_is_stored_once(s3):
    """驗收：兩個場次共用同一張圖（網址不同、內容相同），S3 只有一個檔案。"""
    records = [{"image_url": [BASE + "a"]}, {"image_url": [BASE + "b"]}]
    posters.attach_posters(records, lambda url: PNG, s3, BUCKET)
    assert s3_keys(s3) == [key_of(PNG, "png")]
    assert records[0]["poster_keys"] == records[1]["poster_keys"] == [key_of(PNG, "png")]


def test_rerun_creates_no_new_file(s3):
    """驗收：重跑爬蟲不會產生新檔名，已經有的圖會略過；轉檔過的圖也一樣。"""
    webp = picture("WEBP", (1500, 3000))
    first, _ = posters.upload_poster(s3, BUCKET, webp)
    assert posters.upload_poster(s3, BUCKET, webp) == (first, False)
    s3.delete_object(Bucket=BUCKET, Key=first)
    for _ in range(2):
        posters.attach_posters([{"image_url": [BASE + "a"]}], lambda url: PNG, s3, BUCKET)
    assert s3_keys(s3) == [key_of(PNG, "png")]
    assert posters.upload_poster(s3, BUCKET, PNG) == (key_of(PNG, "png"), False)


def test_failed_posters_are_marked_and_others_keep_order(s3):
    def download(url):
        if url.endswith("bad"):
            raise ConnectionError("模擬下載失敗")
        return {"html": b"<html>login</html>", "a": JPG, "b": PNG}[url.removeprefix(BASE)]

    records = [{"image_url": [BASE + "bad", BASE + "a", BASE + "html", BASE + "b"]}]
    posters.attach_posters(records, download, s3, BUCKET)
    assert records[0]["poster_keys"] == [None, key_of(JPG, "jpg"), key_of(PNG, "png")]


def test_skips_emoji_and_default_image(s3):
    def download(url):
        raise AssertionError(f"不應該下載 {url}")

    records = [
        {
            "image_url": [
                "https://cis.ncu.edu.tw/iNCU/images/ncu_photo.png",
                "https://static.xx.fbcdn.net/images/emoji.php/v9/t36/1/16/269b.png",
            ]
        },
        {},
    ]
    posters.attach_posters(records, download, s3, BUCKET)
    assert [r["poster_keys"] for r in records] == [[], []]
