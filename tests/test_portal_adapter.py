import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.adapters.portal import from_portal_crawler
from shared.models import Event, RegistrationMethod, RegistrationStatus

SAMPLES_DIR = Path(__file__).resolve().parent / "fixtures" / "portal"


def _load_sample(filename: str) -> dict:
    with open(SAMPLES_DIR / filename, "r", encoding="utf-8") as f:
        return json.load(f)


# 1. 2621（學習護照）：learning_passport_hours 是人文藝術 3h，tags 包含「人文藝術」
def test_learning_passport_2621():
    data = _load_sample("learning_passport_2621.json")
    event = from_portal_crawler(data)

    assert len(event.learning_passport_hours) == 1
    assert event.learning_passport_hours[0].category == "人文藝術"
    assert event.learning_passport_hours[0].hours == 3.0
    assert "人文藝術" in event.tags


# 2. 2590（已額滿）：registration_status == full，is_full 是 True
def test_full_2590():
    data = _load_sample("full_2590.json")
    event = from_portal_crawler(data)

    assert event.registration_status == RegistrationStatus.FULL
    assert event.is_full is True
    assert event.capacity == 50
    assert event.registered_count == 50


# 3. 2417：registration_method 與 registration_url 正確
def test_registration_portal_with_form_2417():
    data = _load_sample("portal_with_form_2417.json")
    event = from_portal_crawler(data)

    assert event.registration_method == RegistrationMethod.PORTAL
    assert event.registration_url is None


# 4. 同一筆轉兩次，event_id 一樣（重複匯入不會重複）
def test_idempotent_event_id():
    data = _load_sample("full_2590.json")
    event1 = from_portal_crawler(data)
    event2 = from_portal_crawler(data)

    assert event1.event_id == event2.event_id


# 5. 中文報名狀態對照全部正確（用 @pytest.mark.parametrize）
@pytest.mark.parametrize(
    "raw_status, expected_status",
    [
        ("開放報名", RegistrationStatus.OPEN),
        ("報名中", RegistrationStatus.OPEN),
        ("已額滿", RegistrationStatus.FULL),
        ("已截止", RegistrationStatus.CLOSED),
        ("尚未開始", RegistrationStatus.NOT_STARTED),
        ("未開放報名", RegistrationStatus.NOT_STARTED),
    ],
)
def test_registration_status_mapping(raw_status: str, expected_status: RegistrationStatus):
    data = _load_sample("full_2590.json")
    data["registration_status"] = raw_status
    event = from_portal_crawler(data)

    assert event.registration_status == expected_status


# 6. to_dynamo_item() → from_dynamo_item() 來回一致
@pytest.mark.parametrize(
    "filename",
    [
        "full_2590.json",
        "learning_passport_2621.json",
        "portal_with_form_2417.json",
    ],
)
def test_dynamo_item_roundtrip(filename: str):
    data = _load_sample(filename)
    event = from_portal_crawler(data)

    dynamo_item = event.to_dynamo_item()
    restored_event = Event.from_dynamo_item(dynamo_item)

    assert event == restored_event


# 7. 標題規則：場次名稱沒包含活動名稱時，title 是「活動名稱｜場次名稱」
def test_title_combines_activity_and_session_when_not_contained():
    data = _load_sample("full_2590.json")

    # 情境 A：場次名稱未包含在活動名稱中 -> 活動名稱｜場次名稱
    data_a = data.copy()
    data_a["title"] = "AI 系列講座"
    data_a["session_name"] = "第一場：入門介紹"
    event_a = from_portal_crawler(data_a)
    assert event_a.title == "AI 系列講座｜第一場：入門介紹"

    # 情境 B：場次名稱已包含在活動名稱中（或兩者相同） -> 不重複拼接
    data_b = data.copy()
    data_b["title"] = "AI 系列講座"
    data_b["session_name"] = "AI 系列講座（第一場：入門介紹）"
    event_b = from_portal_crawler(data_b)
    assert event_b.title == "AI 系列講座（第一場：入門介紹）"


# 8. pk 缺少時拋出 KeyError，避免靜默覆蓋
def test_missing_pk_raises_key_error():
    data = _load_sample("full_2590.json")
    del data["pk"]

    with pytest.raises(KeyError):
        from_portal_crawler(data)


# 9. session_name 為 None、空字串或不存在時，使用活動名稱 title
@pytest.mark.parametrize("session_name_value", [None, ""])
def test_session_name_none_or_empty_falls_back_to_title(session_name_value):
    data = _load_sample("full_2590.json")
    data["title"] = "主活動名稱"
    data["session_name"] = session_name_value

    event = from_portal_crawler(data)
    assert event.title == "主活動名稱"


def test_session_name_missing_falls_back_to_title():
    data = _load_sample("full_2590.json")
    data["title"] = "主活動名稱"
    data.pop("session_name", None)

    event = from_portal_crawler(data)
    assert event.title == "主活動名稱"


# 10. registered_count 為 None 或不存在時，不應拋錯且不應誤填為 0
def test_registered_count_none_does_not_raise_and_preserves_capacity():
    data = _load_sample("full_2590.json")
    data["registered_count"] = None
    data["capacity"] = 50

    event = from_portal_crawler(data)
    assert event.registered_count is None
    assert event.capacity == 50


def test_registered_count_missing_is_none():
    data = _load_sample("full_2590.json")
    data.pop("registered_count", None)

    event = from_portal_crawler(data)
    assert event.registered_count is None


# 11. audience 與 raw_fields 為 None 時不拋出 AttributeError
def test_audience_and_raw_fields_none_handled_gracefully():
    data = _load_sample("full_2590.json")
    data["audience"] = None
    data["raw_fields"] = None

    event = from_portal_crawler(data)
    assert event.audience == ""
    assert event.description is None



# 12. 時數逐項容錯：不合理的那一項丟掉，活動照常建立
# 只有學習護照時數會記 warning；軟實力、時數標籤用不到，安靜丟掉
def test_invalid_soft_skill_hours_dropped_silently(caplog):
    data = _load_sample("full_2590.json")
    data["soft_skill_hours"] = [{"category": "終身學習", "hours": 612}]
    data["hour_tags"] = [{"category": "美術", "hours": 422.5}]

    with caplog.at_level(logging.WARNING, logger="shared.adapters.portal"):
        event = from_portal_crawler(data)

    assert event.soft_skill_hours == []
    assert event.hour_tags == []
    assert "hour entry" not in caplog.text.lower()


def test_soft_skill_hours_longer_than_event_kept(caplog):
    data = _load_sample("full_2590.json")
    data["start_at"] = "2026-12-04T10:00:00+08:00"
    data["end_at"] = "2026-12-04T11:00:00+08:00"
    data["soft_skill_hours"] = [{"category": "批判思考", "hours": 3}]
    data["hour_tags"] = [{"category": "美術", "hours": 3}]

    with caplog.at_level(logging.WARNING, logger="shared.adapters.portal"):
        event = from_portal_crawler(data)

    assert [h.hours for h in event.soft_skill_hours] == [3]
    assert [h.hours for h in event.hour_tags] == [3]
    assert "exceed" not in caplog.text


def test_learning_passport_hours_longer_than_event_dropped_with_warning(caplog):
    data = _load_sample("learning_passport_2621.json")
    data["start_at"] = "2026-12-04T10:00:00+08:00"
    data["end_at"] = "2026-12-04T11:00:00+08:00"
    data["learning_passport_hours"] = [{"category": "人文藝術", "hours": 3}]

    with caplog.at_level(logging.WARNING, logger="shared.adapters.portal"):
        event = from_portal_crawler(data)

    assert event.learning_passport_hours == []
    assert "exceed event duration" in caplog.text


def test_unknown_learning_passport_category_dropped_with_warning(caplog):
    data = _load_sample("learning_passport_2621.json")
    data["learning_passport_hours"] = [{"category": "不存在的類別", "hours": 1}]

    with caplog.at_level(logging.WARNING, logger="shared.adapters.portal"):
        event = from_portal_crawler(data)

    assert event.learning_passport_hours == []
    assert "invalid category" in caplog.text


def test_off_campus_service_hours_kept():
    """Portal 的「校外服務」時數要保留並自動帶入標籤（#25：原本寫成「校外服務學習」被丟掉）。"""
    data = _load_sample("learning_passport_2621.json")
    data["learning_passport_hours"] = [{"category": "校外服務", "hours": 1}]

    event = from_portal_crawler(data)

    assert [h.category for h in event.learning_passport_hours] == ["校外服務"]
    assert "校外服務" in event.tags


# 13. end_at 為 None 或不存在時照常轉換，時數不檢查上限
@pytest.mark.parametrize("missing", ["none", "absent"])
def test_end_at_empty_still_converts(missing):
    data = _load_sample("full_2590.json")
    if missing == "none":
        data["end_at"] = None
    else:
        data.pop("end_at")

    event = from_portal_crawler(data)
    assert event.end_at is None
    assert event.soft_skill_hours  # 範例裡的軟實力時數仍保留


# 14. organizer 為空時用預設值「未提供」並記 warning
@pytest.mark.parametrize("organizer", [None, "", "   "])
def test_empty_organizer_uses_default_host(organizer, caplog):
    data = _load_sample("full_2590.json")
    data["organizer"] = organizer

    with caplog.at_level(logging.WARNING, logger="shared.adapters.portal"):
        event = from_portal_crawler(data)

    assert event.host == "未提供"
    assert "organizer" in caplog.text


def test_missing_organizer_uses_default_host():
    data = _load_sample("full_2590.json")
    data.pop("organizer")

    assert from_portal_crawler(data).host == "未提供"


# 15. 清單欄位為 None 時當成空清單
def test_list_fields_none_become_empty():
    data = _load_sample("full_2590.json")
    for key in ("sdgs_tag", "soft_skill_hours", "hour_tags", "learning_passport_hours"):
        data[key] = None

    event = from_portal_crawler(data)
    assert event.sdgs_tags == []
    assert event.soft_skill_hours == []
    assert event.hour_tags == []


# #41 依地點欄判斷實體／線上／混合
@pytest.mark.parametrize(
    "location, expected",
    [
        # 只有線上（11/26 真實資料出現過的寫法）
        ("線上 Webex", "online"),
        ("Google Meet", "online"),
        ("Microsoft Teams", "online"),
        ("線上授課", "online"),
        ("YouTube 直播", "online"),
        ("Zoom 線上會議室", "online"),  # 「會議室」是虛擬空間，不算實體地點
        ("Zoom 會議室", "online"),      # 平台名稱後的「會議室」也是虛擬空間，不能因為「室」判成混合
        ("Teams 會議", "online"),
        # 實體地點加線上
        ("國際會議廳＋線上直播", "hybrid"),
        ("工程五館 E1-101 / Teams 同步", "hybrid"),
        ("大禮堂（同步直播）", "hybrid"),
        ("線上學習中心＋Zoom 同步", "hybrid"),   # 名稱含「線上」的實體地點，加上真的線上
        ("工程五館 E1-101（Zoom 會議室同步）", "hybrid"),
        # 實體
        ("文學一館A-107文學院學士班巢映電影空間", "onsite"),
        ("線上學習中心", "onsite"),  # 名稱含「線上」的實體地點
        ("", "onsite"),
        (None, "onsite"),
    ],
)
def test_infer_mode_from_location(location, expected):
    from shared.adapters.portal import infer_mode

    assert infer_mode(location).value == expected


def test_portal_event_mode_follows_location():
    data = _load_sample("learning_passport_2621.json")
    assert from_portal_crawler(data).mode.value == "onsite"

    data["location"] = "線上 Webex"
    assert from_portal_crawler(data).mode.value == "online"
