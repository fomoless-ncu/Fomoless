"""爬蟲上傳海報（crawler/posters.py）的測試：用 moto 模擬 S3，不連真的 AWS 和學校網站。"""

import hashlib

import boto3
import pytest
from moto import mock_aws

import posters

BUCKET = "fomoless-dev-ingest-123456789012"
BASE = "https://cis.ncu.edu.tw/iNCU/messageNotice/activityManagement/activity/showImage/"
PNG = b"\x89PNG\r\n\x1a\n" + b"a" * 20
JPG = b"\xff\xd8\xff" + b"b" * 20
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"c" * 20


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


@pytest.mark.parametrize(
    "data, ext, content_type",
    [(PNG, "png", "image/png"), (JPG, "jpg", "image/jpeg"), (WEBP, "webp", "image/webp")],
)
def test_key_and_content_type(s3, data, ext, content_type):
    key, is_new = posters.upload_poster(s3, BUCKET, data)
    assert (key, is_new) == (key_of(data, ext), True)
    assert s3.get_object(Bucket=BUCKET, Key=key)["ContentType"] == content_type


def test_same_image_in_two_sessions_is_stored_once(s3):
    """驗收：兩個場次共用同一張圖（網址不同、內容相同），S3 只有一個檔案。"""
    records = [{"image_url": [BASE + "a"]}, {"image_url": [BASE + "b"]}]
    posters.attach_posters(records, lambda url: PNG, s3, BUCKET)
    assert s3_keys(s3) == [key_of(PNG, "png")]
    assert records[0]["poster_keys"] == records[1]["poster_keys"] == [key_of(PNG, "png")]


def test_rerun_creates_no_new_file(s3):
    """驗收：重跑爬蟲不會產生新檔名，已經有的圖會略過。"""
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
