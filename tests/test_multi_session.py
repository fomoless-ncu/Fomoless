"""一份投稿多個場次（#118）：核准後各存一筆，共用 activity_id。"""

from datetime import timedelta

import pytest
import submission_api
from test_edit_published import CANCEL, EDIT, SUBMIT, decide
from test_review_api import aws, review, ssm, stored  # noqa: F401
from test_submission_api import START, call, draft

import activity_flex
from shared.models import now_taipei

GET, CREATE = "GET /submissions/{submission_id}", "POST /submissions"


def session(days, **changes):
    start = START + timedelta(days=days)
    return {"start_at": start.isoformat(), "end_at": (start + timedelta(hours=2)).isoformat()} | changes


def create(*sessions, **changes):
    status, body = call(CREATE, draft(**changes) | {"sessions": list(sessions)})
    assert status == 201, body
    return {"submission_id": body["submission_id"], "token": body["edit_token"]}


def publish(aws, *sessions):  # noqa: F811
    mine = create(*sessions)
    call(SUBMIT, **mine)
    decide(aws, mine)
    return mine


def online(aws):  # noqa: F811
    return sorted(aws.Table("events").scan()["Items"], key=lambda e: e["start_at"])


def test_each_session_is_stored_separately_and_shown_together(aws, ssm):  # noqa: F811
    mine = create(session(1), session(2, location="國鼎圖書館", end_at=None))
    call(SUBMIT, **mine)
    (item,) = review()[1]["submissions"]
    assert [s["location"] for s in item["event"]["sessions"]] == ["工程五館 E1-101", "國鼎圖書館"]
    decide(aws, mine)

    events = online(aws)
    assert len({e["event_id"] for e in events}) == len({e["info_url"] for e in events}) == 3
    assert [e["location"] for e in events] == ["工程五館 E1-101", "工程五館 E1-101", "國鼎圖書館"]
    assert "end_at" not in events[2]
    assert {e["title"] for e in events} == {"AI 時代的職涯選擇"} and all(e["learning_passport_hours"] for e in events)
    assert len(activity_flex.group_sessions(events)) == 1  # LINE 合併成一張卡片


def test_editing_keeps_urls_adds_new_and_cancels_removed(aws, ssm):  # noqa: F811
    mine = publish(aws, session(1), session(2))
    first, moved, removed = online(aws)
    sessions = call(GET, **mine)[1]["sessions"]
    assert sessions[0]["location"] is None  # 跟第一場一樣，改第一場時會一起改

    changed = [sessions[0] | session(5), session(6)]
    assert call(EDIT, draft(location="新地點") | {"sessions": changed}, **mine)[0] == 200
    call(SUBMIT, **mine)
    decide(aws, mine)
    after = {e["event_id"]: e for e in online(aws)}
    assert len(after) == 4
    assert after[first["event_id"]]["location"] == after[moved["event_id"]]["location"] == "新地點"
    assert after[moved["event_id"]]["start_at"] == session(5)["start_at"]
    assert after[moved["event_id"]]["created_at"] == moved["created_at"]
    assert (after[removed["event_id"]]["status"], after[removed["event_id"]]["location"]) == (
        "cancelled",
        "工程五館 E1-101",
    )

    call(CANCEL, **mine)
    decide(aws, mine)
    assert {e["status"] for e in online(aws)} == {"cancelled"}


def test_finished_session_does_not_block_editing_or_get_cancelled(aws, ssm, monkeypatch):  # noqa: F811
    mine = publish(aws, session(5))
    finished = online(aws)[0]["event_id"]
    later = now_taipei() + timedelta(days=5)
    monkeypatch.setattr(submission_api, "now_taipei", lambda: later)
    monkeypatch.setattr("review_api.now_taipei", lambda: later)
    sessions = call(GET, **mine)[1]["sessions"]
    assert call(EDIT, draft(title="新名稱") | {"sessions": sessions}, **mine)[0] == 200
    status, body = call(EDIT, draft() | {"sessions": [*sessions, session(0)]}, **mine)  # 新加的不能是過去的
    assert (status, body["error"]["fields"]) == (400, [{"field": "sessions", "message": "第 3 場已經過了"}])

    call(CANCEL, **mine)
    decide(aws, mine)
    assert {e["event_id"]: e["status"] for e in online(aws)}[finished] == "published"


def test_cannot_take_over_someone_elses_event(aws, ssm):  # noqa: F811
    publish(aws)
    victim = online(aws)[0]
    mine = create(session(1, event_id=victim["event_id"]))
    call(EDIT, draft() | {"sessions": [session(1, event_id=victim["event_id"])]}, **mine)
    own = stored(aws, mine)["sessions"][0]["event_id"]
    assert own != victim["event_id"]
    # 同一個編號用兩次，第二個當新場次
    twice = [session(1, event_id=own), session(2, event_id=own)]
    call(EDIT, draft() | {"sessions": twice}, **mine)
    ids = [s["event_id"] for s in stored(aws, mine)["sessions"]]
    assert ids[0] == own and ids[1] != own


@pytest.mark.parametrize(
    "sessions,message",
    [
        ([{"start_at": ""}], "第 2 場開始時間格式不正確"),
        ([session(1), session(1, end_at=START.isoformat())], "第 3 場結束時間不能早於開始時間"),
        ([session(1, location="x" * 121)], "第 2 場地點最多 120 字"),
        ([session(-30)], "第 2 場已經過了"),
        ([session(1)] * 20, "加上第一場最多 20 場"),
    ],
)
def test_bad_session_says_which_one(aws, sessions, message):  # noqa: F811
    status, body = call(CREATE, draft() | {"sessions": sessions})
    assert (status, body["error"]["fields"]) == (400, [{"field": "sessions", "message": message}])


@pytest.mark.parametrize("sessions", ["x", ["x"], {"a": 1}])
def test_malformed_sessions_are_rejected(aws, sessions):  # noqa: F811
    assert call(CREATE, draft() | {"sessions": sessions})[0] == 400


def test_full_length_submission_fits_in_one_item(aws, ssm):  # noqa: F811
    mine = create(*(session(i + 1) for i in range(19)), description="說" * 3000)
    call(SUBMIT, **mine)
    decide(aws, mine)
    assert len(online(aws)) == 20
