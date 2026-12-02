"""爬蟲上傳 S3（crawler/s3_upload.py）的測試：用 moto 模擬 S3，不連真的 AWS。"""
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "crawler"))

import portal_activity_crawler as pac  # noqa: E402
import s3_upload  # noqa: E402

BUCKET = "fomoless-dev-ingest-123456789012"
TAIPEI = timezone(timedelta(hours=8))


@pytest.fixture
def s3(monkeypatch):
    # 假金鑰：確保就算本機有真的 AWS 設定，也不會被拿來用
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


@pytest.fixture
def output_json(tmp_path):
    path = tmp_path / "portal_activities_2026-12-01.json"
    path.write_text(json.dumps([{"pk": "portal.activity#2590#115A02237"}], ensure_ascii=False), encoding="utf-8")
    return path


class FlakyClient:
    """前 fail_times 次 put_object 丟錯，之後交給真的（moto）client。"""

    def __init__(self, real, fail_times):
        self.real, self.fail_times, self.calls = real, fail_times, 0

    def put_object(self, **kwargs):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError(f"模擬網路斷線（第 {self.calls} 次）")
        return self.real.put_object(**kwargs)


# ---- 路徑格式 ---------------------------------------------------------------
def test_build_key_format():
    assert s3_upload.build_key(datetime(2026, 12, 1, 8, 5, tzinfo=TAIPEI)) == "portal/2026-12-01T0805.json"


def test_build_key_converts_utc_to_taipei():
    # UTC 23:30 = 台灣隔天 07:30，日期要跟著換
    assert s3_upload.build_key(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)) == "portal/2026-12-01T0730.json"


def test_build_key_rejects_naive_datetime():
    with pytest.raises(ValueError):
        s3_upload.build_key(datetime(2026, 12, 1, 8, 0))


def test_uploaded_object_matches_policy_path(s3, output_json):
    key = s3_upload.build_key(datetime(2026, 12, 1, 8, 0, tzinfo=TAIPEI))
    s3_upload.upload_json(s3, output_json, BUCKET, key, sleep=lambda _: None)

    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert keys == ["portal/2026-12-01T0800.json"]
    obj = s3.get_object(Bucket=BUCKET, Key=key)
    assert obj["ContentType"] == "application/json"
    assert json.loads(obj["Body"].read()) == json.loads(output_json.read_text(encoding="utf-8"))


@pytest.mark.parametrize("key", ["posters/x.json", "portal/x.txt", "x.json"])
def test_rejects_key_outside_policy(s3, output_json, key):
    # 上傳帳號只能寫 portal/*.json，其他路徑一定 AccessDenied，在本機就先擋下
    with pytest.raises(ValueError):
        s3_upload.upload_json(s3, output_json, BUCKET, key)


# ---- 重試 -------------------------------------------------------------------
def test_retries_then_succeeds(s3, output_json):
    flaky = FlakyClient(s3, fail_times=2)
    waits = []
    s3_upload.upload_json(flaky, output_json, BUCKET, "portal/2026-12-01T0800.json", backoff=1, sleep=waits.append)

    assert flaky.calls == 3
    assert waits == [1, 2]
    assert s3.get_object(Bucket=BUCKET, Key="portal/2026-12-01T0800.json")


def test_gives_up_after_three_retries_and_logs(s3, output_json, caplog):
    flaky = FlakyClient(s3, fail_times=99)
    with caplog.at_level(logging.WARNING, logger="fomoless.upload"):
        with pytest.raises(s3_upload.UploadError):
            s3_upload.upload_json(flaky, output_json, BUCKET, "portal/2026-12-01T0800.json", sleep=lambda _: None)

    assert flaky.calls == 4  # 第一次 + 重試 3 次
    assert "重試 3 次仍失敗" in caplog.text
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_missing_bucket_fails_after_retries(s3, output_json):
    with pytest.raises(s3_upload.UploadError):
        s3_upload.upload_json(s3, output_json, "no-such-bucket", "portal/2026-12-01T0800.json", sleep=lambda _: None)


# ---- 指令層：失敗要寫進本機 log、回傳非 0 ----------------------------------------
def test_upload_output_exits_non_zero_and_writes_log(monkeypatch, tmp_path, output_json, s3):
    flaky = FlakyClient(s3, fail_times=99)
    monkeypatch.setattr(s3_upload, "make_client", lambda profile, region: flaky)
    monkeypatch.setattr(s3_upload.time, "sleep", lambda _: None)
    log_file = tmp_path / "upload.log"
    args = SimpleNamespace(upload_log=str(log_file), aws_profile="fomoless-crawler", region="ap-east-2", bucket=BUCKET)

    try:
        with pytest.raises(SystemExit) as exc:
            pac.upload_output(output_json, datetime(2026, 12, 1, 8, 0, tzinfo=TAIPEI), args)
        assert exc.value.code not in (0, None)
        assert "上傳失敗" in log_file.read_text(encoding="utf-8")
    finally:
        for h in list(s3_upload.logger.handlers):  # 關掉檔案，Windows 才刪得掉 tmp_path
            h.close()
            s3_upload.logger.removeHandler(h)


# ---- cookie 狀態檔 -----------------------------------------------------------
@pytest.mark.parametrize("state", ["沒過期", "過期", "無法確認"])
def test_cookie_status_first_line(tmp_path, state):
    path = tmp_path / "output" / "cookie_status.txt"
    pac.write_cookie_status(state, "測試", path=path)
    assert path.read_text(encoding="utf-8").splitlines()[0] == state
