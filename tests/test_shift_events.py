"""scripts/shift_events.py 的測試：用 moto 模擬 DynamoDB，不連真的 AWS。"""

from datetime import datetime

import boto3
import pytest
from moto import mock_aws

import search
import shift_events
from shared.import_portal import REGION, upsert_events, write_events
from shared.models import Event, Source, Status
from shared.seed import create_local_table

TABLE = "fomoless-test-events"
NOW = datetime.fromisoformat("2026-12-29T17:00:00+08:00")


def make_event(event_id: str, start_at: str, end_at: str | None = None, **overrides) -> Event:
    fields = {
        "event_id": event_id,
        "title": f"活動 {event_id}",
        "host": "測試單位",
        "start_at": start_at,
        "end_at": end_at,
        "source": Source.CRAWLER_PORTAL,
        "status": Status.PUBLISHED,
    }
    return Event(**(fields | overrides))


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(shift_events, "now_taipei", lambda: NOW)
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name=REGION)
        create_local_table(dynamodb, TABLE)
        yield dynamodb.Table(TABLE)


def run(*args: str) -> int:
    return shift_events.main(["--table", TABLE, *args])


def stored(table) -> dict[str, dict]:
    return {item["event_id"]: item for item in table.scan()["Items"]}


def test_shifts_all_dates_and_month_and_keeps_original(table):
    write_events(
        table,
        [
            make_event(
                "a",
                "2026-11-17T10:00:00+08:00",
                "2026-11-17T12:00:00+08:00",
                activity_id="act",
                activity_title="系列活動",
                registration_start="2026-11-01T00:00:00+08:00",
                registration_end="2026-11-16T23:59:00+08:00",
            ),
            make_event("b", "2026-11-30T10:00:00+08:00"),
        ],
    )
    original = stored(table)
    assert run() == 0

    items = stored(table)
    assert {k: items[k] for k in original} == original
    a = items["test-shift-a"]
    assert (a["start_at"], a["end_at"]) == ("2026-12-30T10:00:00+08:00", "2026-12-30T12:00:00+08:00")
    assert (a["registration_start"], a["registration_end"]) == (
        "2026-12-14T00:00:00+08:00",
        "2026-12-29T23:59:00+08:00",
    )
    assert (a["month"], items["test-shift-b"]["month"]) == ("2026-12", "2027-01")
    assert a["activity_id"] == "test-shift-act"
    assert (a["title"], a["activity_title"]) == ("【測試】活動 a", "【測試】系列活動")


def test_line_query_finds_test_events(table, monkeypatch):
    monkeypatch.setattr(search, "EVENTS_TABLE", TABLE)
    write_events(table, [make_event("a", "2026-11-17T10:00:00+08:00"), make_event("b", "2026-11-30T10:00:00+08:00")])
    assert search.find_events_this_week(NOW, period="upcoming") == []

    run()

    assert [e["event_id"] for e in search.find_events_this_week(NOW)] == ["test-shift-a"]
    upcoming = search.find_events_this_week(NOW, period="upcoming")
    assert [e["event_id"] for e in upcoming] == ["test-shift-a", "test-shift-b"]


def test_only_copies_published_ended_events_from_start_date(table):
    write_events(
        table,
        [
            make_event("too-early", "2026-11-16T23:59:00+08:00"),
            make_event("draft", "2026-11-18T10:00:00+08:00", status=Status.DRAFT),
            make_event("ongoing", "2026-12-28T10:00:00+08:00", "2026-12-30T10:00:00+08:00"),
            make_event("upcoming", "2026-12-31T10:00:00+08:00"),
            make_event("today-no-end", "2026-12-29T16:00:00+08:00"),
            make_event("yesterday-no-end", "2026-12-28T16:00:00+08:00"),
            make_event("ended", "2026-11-17T00:00:00+08:00"),
        ],
    )
    run()
    copies = {k for k in stored(table) if k.startswith("test-shift-")}
    assert copies == {"test-shift-ended", "test-shift-yesterday-no-end"}


def test_rerun_and_crawler_reimport_do_not_duplicate_or_overwrite(table):
    event = make_event("a", "2026-11-17T10:00:00+08:00")
    write_events(table, [event])
    run()
    first = stored(table)["test-shift-a"]
    run()
    upsert_events(table, [event.model_copy(update={"title": "Portal 改了標題"})])

    items = stored(table)
    assert set(items) == {"a", "test-shift-a"}
    assert items["test-shift-a"] == first


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"registration_status": "closed"}, "open"),
        ({"registration_status": "closed", "capacity": 10, "registered_count": 10}, "closed"),
        ({"registration_status": "closed", "registration_end": "2026-11-10T00:00:00+08:00"}, "closed"),
        ({"registration_status": "closed", "registration_end": None}, "closed"),
        ({"registration_status": "full"}, "full"),
    ],
)
def test_reopens_registration_only_when_shifted_window_is_open(overrides, expected):
    window = {"registration_start": "2026-11-01T00:00:00+08:00", "registration_end": "2026-11-17T00:00:00+08:00"}
    event = make_event("a", "2026-11-17T10:00:00+08:00", **(window | overrides))
    assert shift_events.shift_event(event, 43, NOW).registration_status == expected


def test_long_title_is_truncated():
    event = make_event("a", "2026-11-17T10:00:00+08:00", title="長" * 120)
    title = shift_events.shift_event(event, 43, NOW).title
    assert title.startswith("【測試】") and len(title) == 120


def test_dry_run_writes_nothing(table, capsys):
    write_events(table, [make_event("a", "2026-11-17T10:00:00+08:00")])
    run("--dry-run")
    assert set(stored(table)) == {"a"}
    assert "1 筆" in capsys.readouterr().out


def test_reads_and_deletes_across_pages(table):
    # 每筆約 18 KB，80 筆超過單次 scan 的 1 MB 上限
    text = "長" * 3000
    write_events(
        table,
        [
            make_event(f"e{i:02}", "2026-11-17T10:00:00+08:00", description=text, session_description=text)
            for i in range(80)
        ],
    )
    assert table.scan().get("LastEvaluatedKey")

    run()
    assert table.item_count == 160
    run("--delete")
    assert table.meta.client.describe_table(TableName=TABLE)["Table"]["ItemCount"] == 80
    assert not any(k.startswith("test-shift-") for k in stored(table))


def test_invalid_row_is_skipped(table, capsys):
    write_events(table, [make_event("a", "2026-11-17T10:00:00+08:00")])
    table.put_item(Item={"event_id": "bad", "status": "published", "start_at": "2026-11-18T10:00:00+08:00"})
    run()
    assert set(stored(table)) == {"a", "bad", "test-shift-a"}
    assert "跳過 1 筆" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [[], ["--delete"], ["--dry-run"]])
def test_rejects_prod_table(extra):
    with pytest.raises(SystemExit):
        shift_events.main(["--table", "fomoless-prod-events", *extra])
