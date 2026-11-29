"""shared/import_portal.py 的 upsert_events() 測試：用 moto 模擬 DynamoDB，不連真的 AWS。"""

import sys
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import import_portal  # noqa: E402
from shared.import_portal import UpsertResult, upsert_events  # noqa: E402
from shared.models import Event, Source, Status, make_event_id  # noqa: E402
from shared.seed import create_local_table  # noqa: E402

TABLE = "fomoless-test-events"


def make_event(
    n: int,
    *,
    title: str | None = None,
    created_at: str = "2026-11-01T10:00:00+08:00",
    updated_at: str = "2026-11-01T10:00:00+08:00",
    scraped_at: str | None = "2026-11-01T10:00:00+08:00",
    views: int | None = 10,
    **overrides,
) -> Event:
    return Event(
        event_id=make_event_id(Source.CRAWLER_PORTAL, f"portal.activity#{n}#115A{n:05d}"),
        title=title or f"活動 {n}",
        host="測試單位",
        start_at="2026-11-18T12:00:00+08:00",
        source=Source.CRAWLER_PORTAL,
        status=Status.PUBLISHED,
        created_at=created_at,
        updated_at=updated_at,
        scraped_at=scraped_at,
        views=views,
        **overrides,
    )


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name=import_portal.REGION)
        create_local_table(dynamodb, TABLE)
        yield dynamodb.Table(TABLE)


def test_upsert_empty_list(table):
    assert upsert_events(table, []) == UpsertResult(created=0, updated=0, skipped=0)


def test_upsert_creates_new_events(table):
    events = [make_event(1), make_event(2)]
    result = upsert_events(table, events)

    assert result == UpsertResult(created=2, updated=0, skipped=0)
    assert table.scan(Select="COUNT")["Count"] == 2

    stored = table.get_item(Key={"event_id": events[0].event_id})["Item"]
    assert stored["title"] == "活動 1"
    assert stored["content_hash"] == events[0].compute_content_hash()
    assert stored["created_at"] == "2026-11-01T10:00:00+08:00"


def test_upsert_skips_unchanged_without_writing(table):
    first = make_event(
        1,
        created_at="2026-11-01T10:00:00+08:00",
        updated_at="2026-11-01T10:00:00+08:00",
        scraped_at="2026-11-01T10:00:00+08:00",
        views=10,
    )
    assert upsert_events(table, [first]) == UpsertResult(created=1, updated=0, skipped=0)

    # 第二次抓到同一筆：僅 created_at / updated_at / scraped_at / views 變動，內容沒變
    second = make_event(
        1,
        created_at="2026-11-02T09:00:00+08:00",
        updated_at="2026-11-02T09:00:00+08:00",
        scraped_at="2026-11-02T09:00:00+08:00",
        views=999,
    )
    with patch.object(table, "batch_writer", wraps=table.batch_writer) as spy_writer:
        result = upsert_events(table, [second])

    assert result == UpsertResult(created=0, updated=0, skipped=1)
    spy_writer.assert_not_called()

    stored = table.get_item(Key={"event_id": first.event_id})["Item"]
    assert stored["created_at"] == "2026-11-01T10:00:00+08:00"
    assert stored["updated_at"] == "2026-11-01T10:00:00+08:00"
    assert stored["views"] == 10


def test_upsert_updates_changed_content_and_preserves_created_at(table):
    first = make_event(
        1,
        title="舊標題",
        created_at="2026-11-01T10:00:00+08:00",
        updated_at="2026-11-01T10:00:00+08:00",
    )
    assert upsert_events(table, [first]) == UpsertResult(created=1, updated=0, skipped=0)

    changed = make_event(
        1,
        title="新標題",
        created_at="2026-11-05T08:00:00+08:00",
        updated_at="2026-11-05T08:00:00+08:00",
    )
    result = upsert_events(table, [changed])

    assert result == UpsertResult(created=0, updated=1, skipped=0)
    stored = table.get_item(Key={"event_id": first.event_id})["Item"]
    assert stored["title"] == "新標題"
    assert stored["created_at"] == "2026-11-01T10:00:00+08:00"
    assert stored["updated_at"] == "2026-11-05T08:00:00+08:00"
    assert stored["content_hash"] == changed.compute_content_hash()


def test_upsert_handles_legacy_item_without_content_hash(table):
    legacy = make_event(
        1,
        created_at="2026-10-20T12:00:00+08:00",
        updated_at="2026-10-20T12:00:00+08:00",
    )
    table.put_item(Item=legacy.to_dynamo_item())

    rerun = make_event(
        1,
        created_at="2026-11-02T12:00:00+08:00",
        updated_at="2026-11-02T12:00:00+08:00",
    )
    # 舊資料沒有 content_hash → 補寫一次並保留原本 created_at
    assert upsert_events(table, [rerun]) == UpsertResult(created=0, updated=1, skipped=0)
    stored = table.get_item(Key={"event_id": legacy.event_id})["Item"]
    assert stored["created_at"] == "2026-10-20T12:00:00+08:00"
    assert stored["content_hash"] == rerun.compute_content_hash()

    # 再跑一次就完全跳過
    assert upsert_events(table, [rerun]) == UpsertResult(created=0, updated=0, skipped=1)


def test_upsert_over_100_events_batches_batch_get_item(table):
    events = [make_event(n) for n in range(1, 251)]

    with patch.object(
        table.meta.client, "batch_get_item", wraps=table.meta.client.batch_get_item
    ) as spy_get:
        first_result = upsert_events(table, events)

    assert first_result == UpsertResult(created=250, updated=0, skipped=0)
    assert table.scan(Select="COUNT")["Count"] == 250
    assert spy_get.call_count == 3
    batch_sizes = [len(call.kwargs["RequestItems"][TABLE]["Keys"]) for call in spy_get.call_args_list]
    assert batch_sizes == [100, 100, 50]

    # 第二批：前 10 筆修改、其餘 240 筆不變、外加 5 筆新活動
    second_batch = (
        [make_event(n, title=f"更新後 {n}", updated_at="2026-11-10T10:00:00+08:00") for n in range(1, 11)]
        + events[10:]
        + [make_event(n) for n in range(251, 256)]
    )
    second_result = upsert_events(table, second_batch)
    assert second_result == UpsertResult(created=5, updated=10, skipped=240)
    assert table.scan(Select="COUNT")["Count"] == 255


def test_upsert_retries_unprocessed_keys(table):
    e1 = make_event(1, title="原標題", created_at="2026-11-01T10:00:00+08:00")
    e2 = make_event(2, title="原標題 2", created_at="2026-11-01T10:00:00+08:00")
    upsert_events(table, [e1, e2])

    real_batch_get = table.meta.client.batch_get_item
    call_count = 0

    def flaky_batch_get(**kwargs):
        nonlocal call_count
        call_count += 1
        resp = real_batch_get(**kwargs)
        if call_count == 1:
            items = resp["Responses"][TABLE]
            held_back = items.pop()
            resp["UnprocessedKeys"] = {TABLE: {"Keys": [{"event_id": held_back["event_id"]}]}}
        return resp

    with patch.object(table.meta.client, "batch_get_item", side_effect=flaky_batch_get), \
            patch.object(import_portal.time, "sleep") as fake_sleep:
        result = upsert_events(
            table,
            [
                make_event(1, title="新標題", updated_at="2026-11-03T10:00:00+08:00"),
                make_event(2, title="原標題 2", updated_at="2026-11-03T10:00:00+08:00"),
            ],
        )

    assert call_count == 2
    assert result == UpsertResult(created=0, updated=1, skipped=1)
    fake_sleep.assert_called_once_with(import_portal.BATCH_GET_BACKOFF_SECONDS)


def test_upsert_gives_up_after_max_retries_with_backoff(table):
    # 一直被限流：每次等待時間加倍，超過上限就丟出例外（匯入 Lambda 會重試，最後進 DLQ）
    upsert_events(table, [make_event(1)])

    def always_unprocessed(**kwargs):
        return {"Responses": {TABLE: []}, "UnprocessedKeys": kwargs["RequestItems"]}

    with patch.object(table.meta.client, "batch_get_item", side_effect=always_unprocessed) as spy_get, \
            patch.object(import_portal.time, "sleep") as fake_sleep, \
            pytest.raises(RuntimeError, match="重試"):
        upsert_events(table, [make_event(1, title="新標題")])

    retries = import_portal.BATCH_GET_MAX_RETRIES
    assert spy_get.call_count == retries + 1
    base = import_portal.BATCH_GET_BACKOFF_SECONDS
    assert [c.args[0] for c in fake_sleep.call_args_list] == [base * 2**n for n in range(retries)]
    # 沒讀到現有資料就不能寫入，否則會蓋掉 created_at
    assert table.get_item(Key={"event_id": make_event(1).event_id})["Item"]["title"] == "活動 1"
