"""審核網頁的 API（#115）。用 moto 模擬 AWS，LINE 登入用假的。"""

import json

import pytest
import review_api
import submission_api
from store import SubmissionStore
from test_submission_api import aws, call, create, draft, upload_poster  # noqa: F401

import shared.line_login as line_login
from shared.line_login import LoginRequired

PUPU, STRANGER = "U" + "a" * 32, "U" + "b" * 32


@pytest.fixture
def ssm(aws, monkeypatch):  # noqa: F811
    for name, value in {
        "EVENTS_TABLE": "events",
        "INGEST_BUCKET": "ingest-bucket",
        "FRONTEND_URL": "https://web.example",
        "LINE_LOGIN_CHANNEL_ID": "123",
    }.items():
        monkeypatch.setenv(name, value)

    def verify(token, channel_id):
        if token not in (PUPU, STRANGER):
            raise LoginRequired
        return token

    monkeypatch.setattr(line_login, "verify_id_token", verify)
    review_api._store.cache_clear()
    review_api._s3.cache_clear()
    client = review_api.boto3.client("ssm")
    set_reviewers(client, f"{PUPU} 噗噗\n")
    yield client
    review_api._store.cache_clear()
    review_api._s3.cache_clear()


def set_reviewers(client, value):
    client.put_parameter(Name="/fomoless/test/reviewers", Value=value, Type="SecureString", Overwrite=True)


def review(route="GET", submission_id=None, body=None, token=PUPU):
    path = f"/review/submissions/{{submission_id}}/{route}" if submission_id else "/review/submissions"
    result = review_api.handler(
        {
            "routeKey": f"{'POST' if submission_id else 'GET'} {path}",
            "headers": {"authorization": f"Bearer {token}"} if token else {},
            "pathParameters": {"submission_id": submission_id},
            "body": json.dumps(body),
        },
        None,
    )
    return result["statusCode"], json.loads(result["body"])


def submitted(**kwargs) -> dict:
    mine = create(**kwargs)
    call("POST /submissions/{submission_id}/submit", **mine)
    return mine


def stored(aws, mine):  # noqa: F811
    return SubmissionStore(aws.Table("submissions")).get(mine["submission_id"])


def test_only_people_on_the_list_can_review(aws, ssm):  # noqa: F811
    mine = submitted()
    body = {"version": stored(aws, mine)["version"], "reason": "x"}
    for token, status in ((None, 401), ("expired", 401), (STRANGER, 403)):
        assert review(token=token)[0] == status
        assert review("approve", mine["submission_id"], body, token)[0] == status
        assert review("reject", mine["submission_id"], body, token)[0] == status
    assert stored(aws, mine)["state"] == "submitted"

    set_reviewers(ssm, f"{STRANGER} 新人")  # 換掉名單馬上生效
    assert review()[0] == 403 and review(token=STRANGER)[0] == 200
    set_reviewers(ssm, PUPU)  # 沒寫名字就記不了是誰審的
    assert review()[0] == 403
    ssm.delete_parameter(Name="/fomoless/test/reviewers")
    assert review()[0] == 403


def test_list_shows_everything_and_approve_publishes(aws, ssm):  # noqa: F811
    create()  # 還沒送審的不列
    mine = submitted(poster_key=upload_poster())
    status, body = review()
    assert (status, body["reviewer"]) == (200, "噗噗")
    (item,) = body["submissions"]
    assert item["submitter_email"] == "host@example.com"
    assert item["event"]["title"] == "AI 時代的職涯選擇" and item["event"]["learning_passport_hours"]
    assert "posters/" in item["poster_url"]
    assert "edit_token_hash" not in json.dumps(body)

    status, result = review("approve", item["submission_id"], {"version": item["version"]})
    (event,) = aws.Table("events").scan()["Items"]
    assert (status, result["poster_missing"]) == (200, False)
    assert result["info_url"] == event["info_url"] == f"https://web.example/events/#event/{event['event_id']}"
    assert (event["status"], stored(aws, mine)["reviewed_by"]) == ("published", "噗噗")
    assert review("approve", item["submission_id"], {"version": item["version"]})[0] == 409
    assert review()[1]["submissions"] == []


def test_reject_needs_a_reason_and_the_version_they_saw(aws, ssm):  # noqa: F811
    mine = submitted()
    seen = {"version": stored(aws, mine)["version"]}
    for body in (seen, seen | {"reason": " "}, seen | {"reason": "x" * 501}, {"reason": "x"}, []):
        assert review("reject", mine["submission_id"], body)[0] == 400
    assert review("reject", mine["submission_id"], seen | {"reason": "地點不完整"})[0] == 200
    item = stored(aws, mine)
    assert (item["state"], item["review_note"], item["reviewed_by"]) == ("rejected", "地點不完整", "噗噗")

    call("PUT /submissions/{submission_id}", draft(title="新版"), **mine)
    call("POST /submissions/{submission_id}/submit", {}, **mine)
    assert review("reject", mine["submission_id"], seen | {"reason": "x"})[1]["error"]["code"] == "stale_version"


def test_reject_does_not_hit_a_version_resubmitted_in_between(aws, ssm):  # noqa: F811
    """讀完到寫入之間才被換掉，由資料庫條件擋下。"""
    mine = submitted()
    seen = stored(aws, mine)
    store = SubmissionStore(aws.Table("submissions"))
    now = submission_api.now_taipei()
    store.reject(seen, "x", now, reviewer="噗噗")
    call("PUT /submissions/{submission_id}", draft(title="新版"), **mine)
    call("POST /submissions/{submission_id}/submit", {}, **mine)
    with pytest.raises(submission_api.SubmissionError):
        store.reject(seen, "x", now, reviewer="噗噗")
    assert stored(aws, mine)["state"] == "submitted"


def test_expired_poster_is_reported(aws, ssm):  # noqa: F811
    mine = submitted(poster_key=upload_poster())
    item = stored(aws, mine)
    submission_api._s3().delete_object(Bucket="uploads-bucket", Key=item["poster_key"])
    assert review("approve", mine["submission_id"], {"version": item["version"]})[1]["poster_missing"]


def test_unexpected_error_hides_details(aws, ssm, monkeypatch, caplog):  # noqa: F811
    def broken():
        raise RuntimeError(f"機密 {PUPU}")

    monkeypatch.setattr(review_api, "_store", type("X", (), {"__call__": lambda s: broken(), "cache_clear": id})())
    assert review()[0] == 500
    assert "機密" not in caplog.text and PUPU not in caplog.text
    monkeypatch.undo()
