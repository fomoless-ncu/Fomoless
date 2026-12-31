"""已發布的投稿可以修改、取消（#116）：審核前線上不變，網址不變，學生看得出已取消。"""

import json
from datetime import datetime, timedelta

import boto3
import submission_api
from test_review_api import aws, review, ssm, stored, submitted  # noqa: F401
from test_submission_api import START, call, create, draft, upload_poster
from test_submission_notify import sent  # noqa: F401

import events_api

EDIT, SUBMIT, CANCEL = (
    "PUT /submissions/{submission_id}",
    "POST /submissions/{submission_id}/submit",
    "POST /submissions/{submission_id}/cancel",
)


def decide(aws, mine, action="approve", **body):  # noqa: F811
    status, result = review(action, mine["submission_id"], {"version": stored(aws, mine)["version"], **body})
    assert status == 200, result
    return result


def publish(aws, **kwargs):  # noqa: F811
    mine = submitted(**kwargs)
    decide(aws, mine)
    return mine


def online(aws) -> dict:  # noqa: F811
    (event,) = aws.Table("events").scan()["Items"]
    return event


def page(event_id, monkeypatch):
    monkeypatch.setattr(events_api, "EVENTS_TABLE", "events")
    result = events_api.handler(
        {"routeKey": "GET /events/{event_id}", "pathParameters": {"event_id": event_id}, "queryStringParameters": None},
        None,
    )
    return json.loads(result["body"])["event"]


def test_edit_goes_live_only_after_review_and_keeps_the_url(aws, ssm):  # noqa: F811
    mine = publish(aws, poster_key=upload_poster())
    before = online(aws)
    key = call("GET /submissions/{submission_id}", **mine)[1]["poster_key"]

    status, body = call(EDIT, draft(key, location="工程五館 E1-102", registration_url=""), **mine)
    assert (status, body["state"]) == (200, "draft")
    found = call("GET /submissions/{submission_id}", **mine)[1]
    assert found["event_id"] == before["event_id"]  # 改到一半仍然連得到活動頁
    call(SUBMIT, **mine)
    assert online(aws) == before

    (item,) = review()[1]["submissions"]
    assert (item["event"]["location"], item["published"]["location"]) == ("工程五館 E1-102", before["location"])
    assert "registration_url" not in item["event"] and "registration_url" in item["published"]
    decide(aws, mine)
    after = online(aws)
    assert after["location"] == "工程五館 E1-102"
    for kept in ("event_id", "info_url", "created_at", "poster_key"):  # created_at 不變，不會又變成新上架
        assert after[kept] == before[kept]


def test_rejected_edit_leaves_the_live_event_alone(aws, sent):  # noqa: F811
    mine = publish(aws)
    before = online(aws)
    call(EDIT, draft(title="廣告"), **mine)
    call(SUBMIT, **mine)
    decide(aws, mine, "reject", reason="不是活動")
    assert online(aws) == before
    assert "線上的活動維持原樣" in sent[-1].body
    # 照原因改好，下次核准後不再顯示舊的退回原因
    call(EDIT, draft(title="正式名稱"), **mine)
    call(SUBMIT, **mine)
    decide(aws, mine)
    assert online(aws)["title"] == "正式名稱"
    assert call("GET /submissions/{submission_id}", **mine)[1]["review_note"] is None


def test_cancelled_event_says_so_and_leaves_the_list(aws, sent, monkeypatch):  # noqa: F811
    mine = publish(aws)
    event_id = online(aws)["event_id"]
    call(EDIT, draft(upload_poster(), title="改到一半"), **mine)  # 還沒審的內容不能跟著取消發布出去
    assert call(CANCEL, **mine) == call(CANCEL, **mine)  # 連點
    assert call(CANCEL, **mine)[0] == 200
    assert online(aws)["status"] == "published"

    (item,) = review()[1]["submissions"]
    assert (item["cancel"], item["event"]["title"], item["poster_url"]) == (True, "AI 時代的職涯選擇", None)
    result = decide(aws, mine)
    assert (result["state"], result["poster_missing"], result["email"]) == ("cancelled", False, "sent")
    assert sent[-1].subject == "活動已取消：AI 時代的職涯選擇"

    shown = page(event_id, monkeypatch)
    assert (shown["registration_state"], shown["title"]) == ("cancelled", "AI 時代的職涯選擇")
    assert "poster_key" not in shown
    # 取消後不能再改、再取消
    for route, body in ((EDIT, draft()), (SUBMIT, None), (CANCEL, None)):
        assert call(route, body, **mine)[0] == 409


def test_cancel_needs_a_published_event_and_does_not_replace_a_pending_edit(aws, ssm):  # noqa: F811
    assert call(CANCEL, **create())[0] == 409
    mine = publish(aws)
    call(EDIT, draft(title="新版"), **mine)
    call(SUBMIT, **mine)
    assert call(CANCEL, **mine)[0] == 409  # 審核中的是修改，不能默默換成取消


def test_rejected_cancellation_can_be_edited_again(aws, ssm):  # noqa: F811
    mine = publish(aws)
    call(CANCEL, **mine)
    decide(aws, mine, "reject", reason="報名的人還沒通知")
    call(EDIT, draft(title="照常舉行"), **mine)
    call(SUBMIT, **mine)
    assert review()[1]["submissions"][0]["cancel"] is False
    decide(aws, mine)
    assert (online(aws)["title"], online(aws)["status"]) == ("照常舉行", "published")


def test_expired_source_poster_keeps_the_published_one(aws, ssm):  # noqa: F811
    """投稿的海報 120 天後會刪，活動可能更晚才辦；沒換海報就沿用線上的。"""
    mine = publish(aws, poster_key=upload_poster())
    key = stored(aws, mine)["poster_key"]
    submission_api._s3().delete_object(Bucket="uploads-bucket", Key=key)
    call(EDIT, draft(key, title="新版"), **mine)
    call(SUBMIT, **mine)
    assert decide(aws, mine)["poster_missing"] is False
    assert online(aws)["poster_key"] and boto3.client("s3").head_object(
        Bucket="ingest-bucket", Key=online(aws)["poster_key"]
    )


def test_submission_is_kept_until_after_the_event(aws, ssm):  # noqa: F811
    far = START + timedelta(days=200)
    mine = publish(aws, start_at=far.isoformat(), end_at=None)
    kept = [stored(aws, mine)["expires_at"]]
    call(EDIT, draft(start_at=far.isoformat(), end_at=None, title="新版"), **mine)
    kept.append(stored(aws, mine)["expires_at"])
    assert all(datetime.fromtimestamp(int(t), far.tzinfo) > far for t in kept)
