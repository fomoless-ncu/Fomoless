"""frontend/events/ 的假資料要跟活動 API 的回傳格式一致，而且要跟 shared/sample_events.json 同步。"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend" / "webhook"), str(ROOT / "scripts")]

import build_frontend_sample  # noqa: E402
import events_api  # noqa: E402

from shared import models  # noqa: E402

STATES = {"open", "waitlist", "full", "not_started", "closed", "unknown"}


def load_sample():
    text = build_frontend_sample.TARGET.read_text(encoding="utf-8")
    return json.loads(text.split("window.FOMO_SAMPLE =", 1)[1].strip().rstrip(";"))


def test_sample_is_up_to_date():
    # 改了 shared/sample_events.json 或 events_api.py 要重跑 python scripts/build_frontend_sample.py
    assert build_frontend_sample.TARGET.read_text(encoding="utf-8") == build_frontend_sample.build()


def test_sample_has_every_shared_event():
    shared = json.loads(build_frontend_sample.SOURCE.read_text(encoding="utf-8"))
    assert {e["event_id"] for e in load_sample()["events"]} == {e["event_id"] for e in shared}


def test_sample_matches_api_shape():
    allowed = set(events_api.PUBLIC_FIELDS) | {"registration_state"}
    for event in load_sample()["events"]:
        assert set(event) <= allowed, f"{event['event_id']} 有 API 不會回傳的欄位"
        assert event["registration_state"] in STATES
        assert all(t in models.TAG_CATALOG for t in event.get("tags", []))


def test_sample_shows_different_states():
    # 假資料的「現在時間」要選得讓頁面看得到不同的報名狀態
    states = {e["registration_state"] for e in load_sample()["events"]}
    assert {"open", "closed", "full", "waitlist"} <= states
