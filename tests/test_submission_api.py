"""投稿 API 與審核（backend/submission/、scripts/review_submissions.py）。用 moto 模擬 AWS，LLM 用假的。"""

import argparse
import base64
import json
from datetime import datetime, timedelta
from io import BytesIO

import boto3
import pytest
import submission_api
from moto import mock_aws
from PIL import Image
from store import SubmissionError, SubmissionStore

import activity_flex
import events_api
import review_submissions
import search
from llm.host_submission import SELECTABLE_TAGS, HostExtraction
from shared.models import TAIPEI, Event
from shared.seed import create_local_table

START = (datetime.now(TAIPEI) + timedelta(days=3)).replace(hour=19, minute=0, second=0, microsecond=0)
FORM = {
    "title": "AI 時代的職涯選擇",
    "host": "資管系學會",
    "start_at": START.isoformat(),
    "end_at": (START + timedelta(hours=2)).isoformat(),
    "location": "工程五館 E1-101",
    "mode": "onsite",
    "tags": ["工作坊"],
    "learning_passport_hours": [{"category": "人文藝術", "hours": 2}],
    "registration_url": "https://forms.gle/AbC",
    "speaker": "",
}
OUTPUTS = {
    "EventsTableName": "events",
    "SubmissionsTableName": "submissions",
    "SubmissionBucketName": "uploads-bucket",
    "IngestBucketName": "ingest-bucket",
    "FrontendUrl": "https://web.example",
}


class FakeExtractor:
    seen: list = []
    fail = False

    def from_copy(self, copy):
        self.seen.append(copy)
        if self.fail:
            raise TimeoutError("機密內容")
        blank = dict.fromkeys(HostExtraction.model_fields)
        return HostExtraction.model_validate(
            blank | {"tags": [], "learning_passport_hours": [], "title": "AI 時代的職涯選擇"}
        )


@pytest.fixture
def aws(monkeypatch):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_REGION": "ap-east-2",
        "AWS_DEFAULT_REGION": "ap-east-2",
        "SUBMISSIONS_TABLE": "submissions",
        "SUBMISSION_BUCKET": "uploads-bucket",
        "SSM_PREFIX": "/fomoless/test",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(FakeExtractor, "seen", [])
    monkeypatch.setattr(FakeExtractor, "fail", False)
    monkeypatch.setattr(submission_api, "create_host_extractor", lambda get_secret: FakeExtractor())
    with mock_aws():
        submission_api._store.cache_clear()
        submission_api._s3.cache_clear()
        dynamodb = boto3.resource("dynamodb")
        dynamodb.create_table(
            TableName="submissions",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "submission_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "submission_id", "KeyType": "HASH"}],
        )
        create_local_table(dynamodb, "events")
        s3 = submission_api._s3()
        for bucket in ("uploads-bucket", "ingest-bucket"):
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "ap-east-2"})
        yield dynamodb
    submission_api._store.cache_clear()
    submission_api._s3.cache_clear()


def call(route, body=None, *, submission_id=None, token=None, ip="203.0.113.1"):
    event = {
        "routeKey": route,
        "body": json.dumps(body) if body is not None else None,
        "pathParameters": {"submission_id": submission_id} if submission_id else None,
        "headers": {"x-edit-token": token} if token else {},
        "requestContext": {"http": {"sourceIp": ip}},
    }
    response = submission_api.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def draft(poster_key=None, **changes):
    return {"event": FORM | changes, "submitter_email": "host@example.com", "poster_key": poster_key}


def create(**kwargs):
    status, body = call("POST /submissions", draft(**kwargs))
    assert status == 201, body
    return {"submission_id": body["submission_id"], "token": body["edit_token"]}


def review(command, submission_id=None, **kwargs):
    store = SubmissionStore(boto3.resource("dynamodb").Table("submissions"))
    if submission_id:
        kwargs.setdefault("version", store.get(submission_id).get("version"))
    args = argparse.Namespace(command=command, submission_id=submission_id, reviewer="gl-pupu", **kwargs)
    review_submissions.run(args, store, submission_api._s3(), OUTPUTS)


def upload_poster(data=None) -> str:
    status, body = call("POST /submissions/poster-url", {"content_type": "image/png"})
    assert status == 200
    if data is None:
        output = BytesIO()
        Image.new("RGB", (50, 50)).save(output, "PNG")
        data = output.getvalue()
    submission_api._s3().put_object(Bucket="uploads-bucket", Key=body["poster_key"], Body=data)
    return body["poster_key"]


def test_whole_flow_from_copy_to_line_card(aws, monkeypatch, capsys):
    monkeypatch.setattr(search, "EVENTS_TABLE", "events")
    monkeypatch.setattr(events_api, "EVENTS_TABLE", "events")
    now = datetime.now(TAIPEI)

    status, body = call("POST /submissions/prefill", {"copy": "【AI 時代的職涯選擇】"})
    assert status == 200
    assert body["fields"]["title"]["value"] == "AI 時代的職涯選擇"

    key = upload_poster()
    mine = create(poster_key=key)
    assert call("PUT /submissions/{submission_id}", draft(key, title="改過的標題"), **mine)[0] == 200
    assert call("POST /submissions/{submission_id}/submit", {}, **mine)[0] == 200
    assert search.find_events_this_week(now) == []  # 還沒審核，學生查不到

    review("list")
    assert "改過的標題" in capsys.readouterr().out
    review("approve", mine["submission_id"])
    assert "host@example.com" in capsys.readouterr().out

    (found,) = search.find_events_this_week(now)
    assert call("GET /submissions/{submission_id}", **mine)[1]["event_id"] == found["event_id"]
    assert found["title"] == "改過的標題"
    assert found["info_url"] == f"https://web.example/events/#event/{found['event_id']}"
    submission_api._s3().head_object(Bucket="ingest-bucket", Key=found["poster_key"])
    assert Event.from_dynamo_item(found).content_hash == Event.from_dynamo_item(found).compute_content_hash()

    message = activity_flex.build_activity_reply([found], "本週活動", frontend_url="https://web.example")[-1]
    card = json.dumps(message.to_dict(), ensure_ascii=False)
    assert f"https://web.example/{found['poster_key']}" in card  # LINE 卡片也要看得到投稿的海報
    assert "改過的標題" in card and found["info_url"] in card
    public = events_api.get_event(found["event_id"])
    assert public["statusCode"] == 200
    assert "host@example.com" not in public["body"]
    assert json.loads(public["body"])["event"]["registration_state"] == "open"  # 詳細頁才會有「去報名」
    assert call("GET /submissions/{submission_id}", **mine)[1]["state"] == "approved"


# ---- 上傳與預填 ----
def test_poster_url_limits_type_and_size(aws):
    status, body = call("POST /submissions/poster-url", {"content_type": "image/png"})
    assert status == 200
    assert body["url"] == "https://uploads-bucket.s3.ap-east-2.amazonaws.com/"
    policy = json.loads(base64.b64decode(body["fields"]["policy"]))
    assert ["content-length-range", 1, 10 * 1024 * 1024] in policy["conditions"]
    assert {"Content-Type": "image/png"} in policy["conditions"]
    for bad in ("image/svg+xml", None, ["image/png"]):
        assert call("POST /submissions/poster-url", {"content_type": bad})[0] == 400


def test_prefill_redacts_contacts_before_llm(aws):
    call("POST /submissions/prefill", {"copy": "洽 03-4227151 a@b.tw"})
    (sent,) = FakeExtractor.seen
    assert "4227151" not in sent and "a@b.tw" not in sent


def test_prefill_survives_llm_failure_without_leaking_to_log(aws, monkeypatch, caplog):
    monkeypatch.setattr(FakeExtractor, "fail", True)
    status, body = call("POST /submissions/prefill", {"copy": "祕密活動文案"})
    assert status == 200
    assert body["fields"]["description"]["value"] == "祕密活動文案"
    assert "讀不到文案" in body["warnings"][0]["message"]
    assert body["ai_failed"] is True
    assert "TimeoutError" in caplog.text
    assert "祕密活動文案" not in caplog.text and "機密內容" not in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"copy": "  "},
        {"copy": "字" * 3001},
        {"copy": 1},
    ],
)
def test_prefill_rejects_bad_input(aws, body):
    status, response = call("POST /submissions/prefill", body)
    assert status == 400
    assert response["error"]["message"]
    assert FakeExtractor.seen == []


@pytest.mark.parametrize("key", ["../secret", "uploads/" + "0" * 32 + ".png", "fake image"])
def test_draft_rejects_bad_poster(aws, key):
    """格式錯誤、沒有上傳過、內容不是圖片。"""
    status, body = call("POST /submissions", draft(upload_poster(b"<html>") if key == "fake image" else key))
    assert (status, body["error"]["code"]) == (400, "invalid_input")


def test_daily_limit(aws, monkeypatch):
    monkeypatch.setitem(submission_api.DAILY_LIMITS, "prefill", 2)
    codes = [call("POST /submissions/prefill", {"copy": "活動"})[0] for _ in range(3)]
    assert codes == [200, 200, 429]
    assert len(FakeExtractor.seen) == 2


# ---- 草稿 ----
@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"title": ""}, "title"),
        ({"title": "長" * 121}, "title"),
        ({"mode": ""}, "mode"),
        ({"start_at": "2027-01-08T19:00:00"}, "start_at"),  # 沒有時區
        ({"start_at": "2020-01-08T19:00:00+08:00", "end_at": None}, "start_at"),
        ({"end_at": (START - timedelta(hours=1)).isoformat()}, "end_at"),
        ({"registration_url": "javascript:alert(1)"}, "registration_url"),
        ({"tags": ["自創標籤"]}, "tags"),
        ({"learning_passport_hours": [{"category": "自創", "hours": 1}]}, "learning_passport_hours"),
        ({"learning_passport_hours": [{"category": "人文藝術", "hours": 0}]}, "learning_passport_hours"),
    ],
)
def test_invalid_draft_reports_field(aws, changes, field):
    status, body = call("POST /submissions", draft(**changes))
    assert status == 400
    assert field in [f["field"] for f in body["error"]["fields"]]


def test_tags_including_passport_category_cannot_exceed_ten(aws):
    status, body = call("POST /submissions", draft(tags=SELECTABLE_TAGS[:10]))
    assert status == 400
    assert body["error"]["fields"][0]["field"] == "tags"
    create(tags=SELECTABLE_TAGS[:9])


def test_ongoing_event_can_be_submitted_until_it_ends(aws):
    now = datetime.now(TAIPEI)
    started = (now - timedelta(days=50)).isoformat()
    create(start_at=started, end_at=(now + timedelta(days=30)).isoformat())
    status, body = call("POST /submissions", draft(start_at=started, end_at=(now - timedelta(days=1)).isoformat()))
    assert status == 400
    assert body["error"]["fields"] == [{"field": "end_at", "message": "已經過了"}]


def test_host_cannot_set_internal_fields(aws):
    for field, value in (("status", "published"), ("contact_email", "me@x.tw"), ("event_id", "x")):
        assert call("POST /submissions", draft(**{field: value}))[0] == 400


def test_draft_stores_registration_method_and_only_token_hash(aws):
    mine = create()
    item = aws.Table("submissions").get_item(Key={"submission_id": mine["submission_id"]})["Item"]
    assert item["event"]["registration_method"] == "external"
    assert item["event"]["status"] == "draft"
    assert "host@example.com" not in json.dumps(item["event"], default=str)
    assert mine["token"] not in json.dumps(item, default=str)
    assert aws.Table("events").scan()["Items"] == []


def test_draft_needs_its_token(aws):
    mine, other = create(), create()
    for token in (None, "wrong", other["token"]):
        for route in ("GET", "PUT"):
            status, _ = call(
                f"{route} /submissions/{{submission_id}}", draft(), submission_id=mine["submission_id"], token=token
            )
            assert status == 404
    status, body = call("GET /submissions/{submission_id}", **mine)
    assert status == 200
    assert body["event"]["title"] == FORM["title"]
    assert "edit_token_hash" not in body


def test_submitted_draft_is_locked_and_submit_is_idempotent(aws):
    mine = create()
    assert call("POST /submissions/{submission_id}/submit", **mine)[0] == 200
    assert call("POST /submissions/{submission_id}/submit", **mine)[0] == 200
    assert call("PUT /submissions/{submission_id}", draft(title="偷改"), **mine)[0] == 409


def test_unexpected_error_hides_details(aws, monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("host@example.com")

    monkeypatch.setattr(submission_api, "prefill", broken)
    status, body = call("POST /submissions/prefill", {"copy": "活動"})
    assert (status, body["error"]["code"]) == (500, "internal_error")
    assert "host@example.com" not in caplog.text


# ---- 審核 ----
def test_only_submitted_can_be_reviewed(aws):
    mine = create()
    with pytest.raises(SubmissionError):
        review("approve", mine["submission_id"])
    with pytest.raises(SubmissionError):
        review("reject", mine["submission_id"], reason="x")
    call("POST /submissions/{submission_id}/submit", **mine)
    review("reject", mine["submission_id"], reason="時間不完整")
    with pytest.raises(SubmissionError):
        review("approve", mine["submission_id"])
    assert aws.Table("events").scan()["Items"] == []
    assert call("GET /submissions/{submission_id}", **mine)[1]["review_note"] == "時間不完整"


def test_rejected_submission_can_be_fixed_and_resubmitted(aws, capsys):
    key = upload_poster()
    mine = create(poster_key=key)
    call("POST /submissions/{submission_id}/submit", {}, **mine)
    review("reject", mine["submission_id"], reason="地點不完整")
    rejected = call("GET /submissions/{submission_id}", **mine)[1]
    assert (rejected["state"], rejected["review_note"]) == ("rejected", "地點不完整")
    # 沒有修改就不能直接重送
    assert call("POST /submissions/{submission_id}/submit", {}, **mine)[0] == 409

    status, body = call(
        "PUT /submissions/{submission_id}", draft(rejected["poster_key"], location="工程五館 E1-102"), **mine
    )
    assert (status, body["state"], body["poster_key"]) == (200, "draft", rejected["poster_key"])
    assert call("POST /submissions/{submission_id}/submit", {}, **mine)[0] == 200

    capsys.readouterr()
    review("list")
    assert "重新送審" in capsys.readouterr().out
    review("show", mine["submission_id"])
    shown = capsys.readouterr().out
    assert "地點不完整" in shown and "工程五館 E1-102" in shown
    review("approve", mine["submission_id"])
    (event,) = aws.Table("events").scan()["Items"]
    assert event["location"] == "工程五館 E1-102" and event["poster_key"]


def test_reviewer_cannot_approve_a_version_they_have_not_seen(aws):
    """看完之後，別人退回、主辦方改過重送：舊的版本不能拿來核准新的內容。"""
    mine = create()
    call("POST /submissions/{submission_id}/submit", {}, **mine)
    store = SubmissionStore(aws.Table("submissions"))
    seen = store.get(mine["submission_id"])
    review("reject", mine["submission_id"], reason="地點不完整")
    call("PUT /submissions/{submission_id}", draft(title="換掉的內容"), **mine)
    call("POST /submissions/{submission_id}/submit", {}, **mine)

    with pytest.raises(SubmissionError):
        review("approve", mine["submission_id"], version=seen["version"])
    with pytest.raises(SubmissionError):  # 讀完到寫入之間才被換掉，由資料庫條件擋下
        store.approve(
            seen, "events", datetime.now(TAIPEI), frontend_url="https://web.example", poster_key=None, reviewer="a"
        )
    assert aws.Table("events").scan()["Items"] == []


def test_concurrent_approval_publishes_once(aws):
    mine = create()
    call("POST /submissions/{submission_id}/submit", **mine)
    store = SubmissionStore(aws.Table("submissions"))
    item = store.get(mine["submission_id"])  # 兩位審核者同時讀到待審核
    now = datetime.now(TAIPEI)
    store.approve(item, "events", now, frontend_url="https://web.example", poster_key=None, reviewer="a")
    with pytest.raises(SubmissionError):
        store.approve(item, "events", now, frontend_url="https://web.example", poster_key=None, reviewer="a")
    (event,) = aws.Table("events").scan()["Items"]
    assert event["info_url"] == f"https://web.example/events/#event/{event['event_id']}"


def test_client_limit_does_not_use_up_everyone_else(aws, monkeypatch):
    monkeypatch.setattr(submission_api, "CLIENT_DAILY_LIMIT", 1)
    assert [call("POST /submissions/prefill", {"copy": "活動"})[0] for _ in range(2)] == [200, 429]
    assert call("POST /submissions/prefill", {"copy": "活動"}, ip="203.0.113.2")[0] == 200
    assert "203.0.113" not in json.dumps(aws.Table("submissions").scan()["Items"], default=str)


def test_poster_cannot_be_swapped_after_saving(aws):
    uploaded = upload_poster()
    mine = create(poster_key=uploaded)
    kept = call("GET /submissions/{submission_id}", **mine)[1]["poster_key"]
    before = submission_api._s3().get_object(Bucket="uploads-bucket", Key=kept)["Body"].read()
    submission_api._s3().put_object(Bucket="uploads-bucket", Key=uploaded, Body=b"swapped")
    assert kept.startswith("posters/")
    assert submission_api._s3().get_object(Bucket="uploads-bucket", Key=kept)["Body"].read() == before

    # 更新草稿時沿用自己的海報，但不能指定別人的
    assert call("PUT /submissions/{submission_id}", draft(kept), **mine)[1]["poster_key"] == kept
    assert call("PUT /submissions/{submission_id}", draft("posters/" + "0" * 32 + ".jpg"), **mine)[0] == 400
    assert call("PUT /submissions/{submission_id}", draft(None), **mine)[1]["poster_key"] is None


def test_saved_poster_can_be_viewed_replaced_and_removed(aws):
    mine = create(poster_key=upload_poster())
    first = call("GET /submissions/{submission_id}", **mine)[1]
    assert first["poster_key"] in first["poster_url"] and "X-Amz-Expires=600" in first["poster_url"]

    status, body = call("PUT /submissions/{submission_id}", draft(upload_poster()), **mine)
    assert status == 200 and body["poster_key"] not in (None, first["poster_key"])

    assert call("PUT /submissions/{submission_id}", draft(None), **mine)[1]["poster_key"] is None
    assert call("GET /submissions/{submission_id}", **mine)[1]["poster_url"] is None


def test_updating_poster_repeatedly_is_limited(aws, monkeypatch):
    uploaded, mine = upload_poster(), create()
    monkeypatch.setattr(submission_api, "CLIENT_DAILY_LIMIT", 2)
    codes = [call("PUT /submissions/{submission_id}", draft(uploaded), **mine)[0] for _ in range(3)]
    assert codes == [200, 200, 429]
    kept = submission_api._s3().list_objects_v2(Bucket="uploads-bucket", Prefix="posters/")
    assert kept["KeyCount"] == 2
    # 沒換海報的更新不受影響
    current = call("GET /submissions/{submission_id}", **mine)[1]["poster_key"]
    assert call("PUT /submissions/{submission_id}", draft(current), **mine)[0] == 200


def test_review_output_escapes_terminal_control_codes(aws, capsys):
    mine = create(title="正常\x1b[2K\u202e標題", description="第一行\n狀態　　approved")
    call("POST /submissions/{submission_id}/submit", **mine)
    review("list")
    review("show", mine["submission_id"])
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\u202e" not in out
    assert "\n    狀態　　approved" in out


def test_show_and_expired_poster(aws, capsys):
    mine = create(poster_key=upload_poster())
    call("POST /submissions/{submission_id}/submit", **mine)
    kept = SubmissionStore(aws.Table("submissions")).get(mine["submission_id"])["poster_key"]
    submission_api._s3().delete_object(Bucket="uploads-bucket", Key=kept)
    review("show", mine["submission_id"])
    assert "host@example.com" in capsys.readouterr().out
    review("approve", mine["submission_id"])
    assert "海報已過期" in capsys.readouterr().out
