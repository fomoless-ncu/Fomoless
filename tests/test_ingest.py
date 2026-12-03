"""backend/ingest/app.py 的測試：用 moto 模擬 S3 和 DynamoDB，不連真的 AWS。

轉換用真的 from_portal_crawler()，資料來自 tests/fixtures/portal/。
"""

import copy
import importlib.util
import json
import logging
import sys
from pathlib import Path
from urllib.parse import quote_plus

import boto3
import pytest
from moto import mock_aws

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from shared.build_layer import LAYER_MODULES, build_layer  # noqa: E402
from shared.seed import create_local_table  # noqa: E402

# webhook 也叫 app.py：用不同模組名稱載入，避免和 test_lambda_local 的 `import app` 互相覆蓋
_spec = importlib.util.spec_from_file_location("ingest_app", REPO / "backend" / "ingest" / "app.py")
ingest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ingest)

BUCKET = "fomoless-test-ingest-123456789012"
TABLE = "fomoless-test-events"
FIXTURES = REPO / "tests" / "fixtures" / "portal"
SECRET_PHONE = "0912-345-678"


def portal_items() -> list[dict]:
    items = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURES.glob("*.json"))]
    # 活動內文夾帶承辦人手機：寫入前要遮蔽，log 也不能出現
    items[0].setdefault("raw_fields", {})["活動內容"] = f"報名問題請洽王小姐 {SECRET_PHONE}"
    return items


def s3_event(key: str, bucket: str = BUCKET) -> dict:
    # S3 事件裡的 key 是 URL 編碼
    return {"Records": [{"s3": {"bucket": {"name": bucket}, "object": {"key": quote_plus(key)}}}]}


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("EVENTS_TABLE", TABLE)
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-east-2"})
        dynamodb = boto3.resource("dynamodb")
        create_local_table(dynamodb, TABLE)
        yield s3, dynamodb.Table(TABLE)


def upload(s3, key: str, data) -> None:
    body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
    s3.put_object(Bucket=BUCKET, Key=key, Body=body)


def stored(table) -> list[dict]:
    return table.scan()["Items"]


# ---------------------------------------------------------------------------
# 正常流程
# ---------------------------------------------------------------------------
def test_upload_creates_events(aws):
    s3, table = aws
    items = portal_items()
    upload(s3, "portal/2026-11-29.json", items)

    result = ingest.handler(s3_event("portal/2026-11-29.json"), None)

    summary = result["files"][0]
    assert summary["total"] == summary["converted"] == summary["created"] == len(items)
    assert summary["skipped"] == summary["updated"] == summary["unchanged"] == 0
    rows = stored(table)
    assert len(rows) == len(items)
    assert all(row["status"] == "published" for row in rows)  # LINE 才查得到
    assert all("content_hash" in row for row in rows)


def test_description_pii_is_redacted_before_write(aws):
    s3, table = aws
    upload(s3, "portal/a.json", portal_items())
    ingest.handler(s3_event("portal/a.json"), None)

    descriptions = [row.get("description") or "" for row in stored(table)]
    assert not any(SECRET_PHONE in d for d in descriptions)
    assert any("（已遮蔽）" in d for d in descriptions)


def test_reupload_same_content_is_unchanged(aws):
    s3, table = aws
    items = portal_items()
    upload(s3, "portal/day1.json", items)
    ingest.handler(s3_event("portal/day1.json"), None)
    created_at = {row["event_id"]: row["created_at"] for row in stored(table)}

    upload(s3, "portal/day2.json", items)
    summary = ingest.handler(s3_event("portal/day2.json"), None)["files"][0]

    assert summary["unchanged"] == len(items)
    assert summary["created"] == summary["updated"] == 0
    assert {row["event_id"]: row["created_at"] for row in stored(table)} == created_at


def test_changed_content_updates_and_keeps_created_at(aws):
    s3, table = aws
    items = portal_items()
    upload(s3, "portal/day1.json", items)
    ingest.handler(s3_event("portal/day1.json"), None)
    before = {row["event_id"]: row for row in stored(table)}

    changed = copy.deepcopy(items)
    changed[1]["location"] = "國鼎圖書館 B1"
    upload(s3, "portal/day2.json", changed)
    summary = ingest.handler(s3_event("portal/day2.json"), None)["files"][0]

    assert summary["updated"] == 1
    assert summary["unchanged"] == len(items) - 1
    for event_id, row in {row["event_id"]: row for row in stored(table)}.items():
        assert row["created_at"] == before[event_id]["created_at"]


def test_single_dict_file_is_accepted(aws):
    s3, table = aws
    upload(s3, "portal/one.json", portal_items()[0])
    summary = ingest.handler(s3_event("portal/one.json"), None)["files"][0]
    assert summary["created"] == 1


def test_utf8_bom_is_accepted(aws):
    s3, table = aws
    body = "﻿".encode("utf-8") + json.dumps(portal_items(), ensure_ascii=False).encode("utf-8")
    upload(s3, "portal/bom.json", body)
    assert ingest.handler(s3_event("portal/bom.json"), None)["files"][0]["created"] == 3


def test_url_encoded_key_is_decoded(aws):
    s3, table = aws
    key = "portal/2026 11 29 活動.json"
    upload(s3, key, portal_items())
    assert ingest.handler(s3_event(key), None)["files"][0]["key"] == key


def test_empty_list_is_ok(aws):
    s3, table = aws
    upload(s3, "portal/empty.json", [])
    summary = ingest.handler(s3_event("portal/empty.json"), None)["files"][0]
    assert summary["total"] == summary["created"] == 0


# ---------------------------------------------------------------------------
# 失敗處理
# ---------------------------------------------------------------------------
def test_bad_item_is_skipped_and_others_written(aws):
    s3, table = aws
    items = portal_items()
    bad = {"title": "沒有 pk 的壞資料"}
    upload(s3, "portal/mixed.json", [*items, bad, "不是 dict"])

    summary = ingest.handler(s3_event("portal/mixed.json"), None)["files"][0]

    assert summary["total"] == len(items) + 2
    assert summary["converted"] == summary["created"] == len(items)
    assert summary["skipped"] == 2
    assert len(stored(table)) == len(items)


def test_all_items_failing_raises_so_dlq_alarm_fires(aws):
    # 全部轉換失敗多半是爬蟲格式改了，要讓 Lambda 失敗 → 重試 → DLQ → 告警
    s3, table = aws
    upload(s3, "portal/broken.json", [{"title": "a"}, {"title": "b"}])
    with pytest.raises(ingest.IngestError):
        ingest.handler(s3_event("portal/broken.json"), None)
    assert stored(table) == []


def test_invalid_json_raises(aws):
    s3, table = aws
    upload(s3, "portal/bad.json", b"{not json")
    with pytest.raises(json.JSONDecodeError):
        ingest.handler(s3_event("portal/bad.json"), None)


def test_non_list_or_dict_json_raises(aws):
    s3, table = aws
    upload(s3, "portal/str.json", "只是字串")
    with pytest.raises(ingest.IngestError):
        ingest.handler(s3_event("portal/str.json"), None)


def test_missing_object_raises(aws):
    s3, table = aws
    with pytest.raises(s3.exceptions.NoSuchKey):
        ingest.handler(s3_event("portal/gone.json"), None)


@pytest.mark.parametrize("key", ["posters/a.json", "portal/a.jpg", "other.json"])
def test_keys_outside_portal_json_are_ignored(aws, key):
    s3, table = aws
    upload(s3, key, portal_items())
    assert ingest.handler(s3_event(key), None) == {"files": []}
    assert stored(table) == []


# ---------------------------------------------------------------------------
# log 不記活動內文
# ---------------------------------------------------------------------------
def test_logs_counts_without_event_content(aws, caplog):
    s3, table = aws
    items = portal_items()
    upload(s3, "portal/log.json", [*items, {"title": "壞資料標題"}])

    with caplog.at_level(logging.INFO):
        ingest.handler(s3_event("portal/log.json"), None)

    text = caplog.text
    assert "portal/log.json" in text
    assert "新增 3" in text and "跳過 1" in text
    assert SECRET_PHONE not in text
    assert "壞資料標題" not in text
    for item in items:
        assert item["title"] not in text


# ---------------------------------------------------------------------------
# Layer 打包
# ---------------------------------------------------------------------------
def test_layer_contains_modules_ingest_imports(tmp_path):
    package = build_layer(tmp_path)
    assert package == tmp_path / "python" / "shared"
    for relative in LAYER_MODULES:
        assert (package / relative).is_file()
    # 只放白名單，不打包測試資料和腳本
    assert not (package / "sample_events.json").exists()
    assert not (package / "seed.py").exists()


def test_layer_is_importable_on_its_own(tmp_path):
    # 模擬 Lambda：shared 只能從 Layer（/opt/python）載入，確認 ingest 用到的模組都有打包
    import subprocess

    build_layer(tmp_path)
    code = (
        f"import sys; sys.path.insert(0, {str(tmp_path / 'python')!r}); "
        "from shared.adapters.portal import from_portal_crawler; "
        "from shared.import_portal import convert_items, upsert_events; "
        "import shared; print(shared.__file__)"
    )
    # -I：不把 repo 和 PYTHONPATH 加進 sys.path，只看得到 Layer 和已安裝的套件
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert str(tmp_path) in out.stdout
