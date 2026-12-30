"""backend/ingest/app.py 的測試：用 moto 模擬 S3 和 DynamoDB，不連真的 AWS。

轉換用真的 from_portal_crawler()，資料來自 tests/fixtures/portal/。
補標案例只替換模型工廠，仍經過真正的輸入整理、驗證與 upsert，檢查整段接線是否完整。
一般匯入案例明確關閉補標，避免本機環境設定影響原本的規則匯入測試。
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

from types import SimpleNamespace  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from build_tagging_layer import build_layer as build_tagging_layer  # noqa: E402
from llm.activity_tagging import TaggingOutput, TagSuggestion  # noqa: E402
from shared import llm_tagging  # noqa: E402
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
    # 基礎案例維持只跑規則；需要驗證補標的案例會自行開啟，不能依賴開發者的環境變數。
    monkeypatch.setenv("LLM_TAGGING_ENABLED", "false")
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


def unclassified_item():
    """沿用合法 Portal fixture，但換成標題看不出類型、內文可判斷為實作的活動。"""
    raw = portal_items()[0]
    raw["title"] = raw["session_name"] = "信心娃娃"
    raw["raw_fields"]["活動內容"] = "一起動手製作信心娃娃。"
    raw["raw_fields"]["場次說明"] = "認識自己並分享感受。"
    return raw


def test_ingest_calls_llm_after_rules_and_persists_cache(aws, monkeypatch):
    """從 S3 通知走到 DynamoDB：首次寫入依據，重送相同檔案則不再呼叫模型。"""
    s3, table = aws
    monkeypatch.setenv("LLM_TAGGING_ENABLED", "true")
    monkeypatch.setenv("LLM_TAGGING_BUDGET_SECONDS", "780")
    # 只替換最外部的模型實作，保留 suggest_tags() 的原文與目錄驗證。
    tagger = Mock(
        tag=Mock(
            return_value=TaggingOutput(
                suggestions=[
                    TagSuggestion(tag="工作坊", evidence="動手製作信心娃娃"),
                ]
            )
        )
    )
    monkeypatch.setattr(llm_tagging, "create_activity_tagger", Mock(return_value=tagger))
    raw = unclassified_item()
    upload(s3, "portal/llm.json", [raw])
    assert ingest.handler(s3_event("portal/llm.json"), None)["files"][0]["created"] == 1
    row = stored(table)[0]
    assert "工作坊" in row["tags"]
    assert row["llm_tag_evidence"] == {"工作坊": "動手製作信心娃娃"}
    assert row["session_description"] == "認識自己並分享感受。"
    tagger.tag.assert_called_once()
    # 同一 S3 檔案重送，不能再呼叫 LLM 或寫入。
    assert ingest.handler(s3_event("portal/llm.json"), None)["files"][0]["unchanged"] == 1
    tagger.tag.assert_called_once()
    assert stored(table)[0] == row


@pytest.mark.parametrize(
    "context,budget",
    [
        # 分別模擬平台只剩一秒、預算主動設為零，以及無效設定；三者都應安全回退。
        (SimpleNamespace(get_remaining_time_in_millis=lambda: 1000), "780"),
        (None, "0"),
        (None, "invalid"),
    ],
)
def test_low_time_budget_falls_back_and_allows_next_import_to_retry(aws, monkeypatch, context, budget):
    """沒時間補標仍完成規則匯入，且不能把這次未呼叫模型誤記為成功的空結果。"""
    s3, table = aws
    monkeypatch.setenv("LLM_TAGGING_ENABLED", "true")
    monkeypatch.setenv("LLM_TAGGING_BUDGET_SECONDS", budget)
    suggest = Mock(return_value=[("工作坊", "動手製作信心娃娃")])
    monkeypatch.setattr(ingest, "suggest_tags", suggest)
    upload(s3, "portal/budget.json", [unclassified_item()])
    assert ingest.handler(s3_event("portal/budget.json"), context)["files"][0]["created"] == 1
    suggest.assert_not_called()
    assert "llm_tagging_hash" not in stored(table)[0]
    # 恢復預算後重送同一內容，應補跑並更新資料；失敗時若寫了快取，這裡就不會呼叫。
    monkeypatch.setenv("LLM_TAGGING_BUDGET_SECONDS", "780")
    assert ingest.handler(s3_event("portal/budget.json"), None)["files"][0]["updated"] == 1
    suggest.assert_called_once()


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
    body = "﻿".encode() + json.dumps(portal_items(), ensure_ascii=False).encode("utf-8")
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


def test_ingest_with_both_layers_is_importable_on_its_own(tmp_path):
    """模擬只有 ingest 程式與兩個 Layer 的部署環境，排除 repository 幫忙補齊相依。"""
    import subprocess

    build_layer(tmp_path)
    package = build_tagging_layer(tmp_path)
    # 白名單只應包含補標相依；檢查沒有把 webhook 進入點或其他功能整包帶進 Layer。
    assert not (package.parent / "app.py").exists()
    assert not (package / "activity_push.py").exists()
    assert not (package / "jev_router.py").exists()
    code = (
        "import sys; sys.path[:0] = sys.argv[1:]; "
        "from app import handler; from shared.llm_tagging import suggest_tags; "
        "from llm.azure_client import AzureLLMClient; "
        "from llm.gemini_client import GeminiLLMClient; "
        "assert callable(handler); assert callable(suggest_tags)"
    )
    # -I 關閉目前目錄與 PYTHONPATH 的隱式載入，明確只加入 ingest 及 Layer 產物路徑。
    # 同時 import 兩家 SDK adapter，確認切換供應商時不會因漏打包而在雲端才失敗。
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(REPO / "backend" / "ingest"), str(tmp_path / "python")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
