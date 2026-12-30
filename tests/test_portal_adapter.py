import json
import logging
from pathlib import Path

import pytest

from shared.adapters.portal import from_portal_crawler
from shared.models import Event, RegistrationMethod, RegistrationStatus

SAMPLES_DIR = Path(__file__).resolve().parent / "fixtures" / "portal"


def _load_sample(filename: str) -> dict:
    with open(SAMPLES_DIR / filename, encoding="utf-8") as f:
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


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"poster_keys": ["posters/aaa.webp", "posters/bbb.png"]}, "posters/aaa.webp"),  # 第一張當封面
        ({"poster_keys": []}, None),  # 沒有海報
    ],
)
def test_poster_key_is_first_poster(fields, expected):
    event = from_portal_crawler({**_load_sample("full_2590.json"), **fields})
    assert event.poster_key == expected
    assert "poster_key" in event.model_fields_set


@pytest.mark.parametrize(
    "fields",
    [
        {"poster_keys": [None, "posters/bbb.png"]},  # 封面這次下載失敗，不拿第二張頂替
        {},  # 舊的爬蟲 JSON 沒有這個欄位
    ],
)
def test_unknown_poster_is_left_unset(fields):
    event = from_portal_crawler({**_load_sample("full_2590.json"), **fields})
    assert event.poster_key is None
    assert "poster_key" not in event.model_fields_set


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
        ("Zoom 會議室", "online"),  # 平台名稱後的「會議室」也是虛擬空間，不能因為「室」判成混合
        ("Teams 會議", "online"),
        # 實體地點加線上
        ("國際會議廳＋線上直播", "hybrid"),
        ("工程五館 E1-101 / Teams 同步", "hybrid"),
        ("大禮堂（同步直播）", "hybrid"),
        ("線上學習中心＋Zoom 同步", "hybrid"),  # 名稱含「線上」的實體地點，加上真的線上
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


# ---------------------------------------------------------------------------
# 自動貼標籤（#21）：portal.py 把標題、活動內容、場次說明交給 shared/tagging.py
# ---------------------------------------------------------------------------
def _with_text(title: str, content: str = "", session_note: str = "", organizer: str | None = None) -> dict:
    data = _load_sample("portal_with_form_2417.json")
    data["title"] = data["session_name"] = title
    data["raw_fields"] = {**data["raw_fields"], "活動內容": content, "場次說明": session_note}
    if organizer is not None:
        data["organizer"] = organizer
    return data


@pytest.mark.parametrize(
    "case, data, present, absent",
    [
        (
            "2663 福利只寫在場次說明",
            _with_text("職涯探索", "職涯中心公版說明。", "前 70 名簽到送餐盒"),
            {"餐點", "職涯"},
            set(),
        ),
        ("2458 福利寫在活動內容", _with_text("社團交流", "當天提供午餐，請準時出席"), {"餐點"}, set()),
        ("否定說法", _with_text("社團交流", "本活動不提供便當"), set(), {"餐點"}),
        (
            "2590 同一筆有肯定也有否定",
            _with_text("職涯輔導講座", "※完整參與者，提供餐卷一份 ※無故缺席者，惟不提供餐券。"),
            {"餐點", "職涯", "講座"},
            set(),
        ),
        ("公版：抽獎等權益", _with_text("講座", "無故缺席將影響抽獎等權益"), {"講座"}, {"抽獎"}),
        ("公版：午餐/午休", _with_text("講座", "11:50-12:50 午餐/午休"), set(), {"餐點"}),
        ("公版：禁止飲食", _with_text("電影欣賞", "場內禁止飲食，請勿攜帶飲料"), {"電影"}, {"餐點"}),
        ("公版：全程免費", _with_text("講座", "全程免費參加"), set(), {"餐點", "贈品"}),
        (
            "內文提到企業參訪，標題沒寫",
            _with_text("設計校園生活", "職涯中心辦理企業參訪、職涯講座"),
            set(),
            {"參訪", "講座", "職涯"},
        ),
        ("系學會", _with_text("期末聚餐", organizer="資訊工程學系系學會"), {"系學會"}, set()),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_portal_infers_tags(case, data, present, absent):
    event = from_portal_crawler(data)
    assert present <= set(event.tags)
    assert not absent & set(event.tags)


def test_portal_keeps_session_description_and_fills_perks():
    data = _with_text("職涯探索", "活動內容", "前 70 名簽到送餐盒")
    event = from_portal_crawler(data)
    assert event.session_description == "前 70 名簽到送餐盒"
    assert event.perks == "前 70 名簽到送餐盒"


def test_portal_perks_redacts_contacts():
    data = _with_text("講座", "", "報名完成者提供便當，請洽 test@example.org")
    event = from_portal_crawler(data)
    assert event.perks is not None and "test@example.org" not in event.perks


def test_portal_perks_redacts_phone_before_truncating():
    """福利句子太長時會截短，電話要在截短前遮蔽，否則只剩半支號碼比對不到。"""
    data = _with_text("講座", "", "完整參與者提供便當" + "一" * 24 + "03-4227151" + "二" * 40)
    event = from_portal_crawler(data)
    assert event.perks is not None and "便當" in event.perks
    assert "03-4" not in event.perks


def test_portal_perks_is_none_without_perk():
    event = from_portal_crawler(_load_sample("portal_with_form_2417.json"))
    assert event.perks is None
    assert "講座" in event.tags


def test_portal_2590_real_sample():
    event = from_portal_crawler(_load_sample("full_2590.json"))
    assert {"餐點", "職涯", "講座", "自我探索與生涯規劃"} <= set(event.tags)
    assert "提供餐卷一份" in event.perks
