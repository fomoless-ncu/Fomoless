from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from shared.models import (
    CATEGORY_LABELS,
    LEARNING_PASSPORT_CATEGORIES,
    LEARNING_PASSPORT_GROUPS,
    TAG_CATALOG,
    Category,
    Event,
    PosterExtraction,
    RegistrationMethod,
    RegistrationStatus,
    Source,
    Status,
    load_sample_events,
    make_event_id,
)


def base(**overrides):
    data = dict(
        event_id="manual-test",
        title="測試活動",
        host="測試單位",
        start_at="2026-11-06T19:00:00+08:00",
        tags=["講座"],
        source=Source.MANUAL,
    )
    data.update(overrides)
    return data


def test_sample_events_are_valid():
    events = load_sample_events()
    assert len(events) >= 10
    assert len({e.event_id for e in events}) == len(events)
    assert {c for e in events for c in e.categories} == set(Category)  # 涵蓋所有後端類別


def test_naive_datetime_rejected():
    with pytest.raises(ValidationError, match="時區"):
        Event(**base(start_at=datetime(2026, 11, 6, 19, 0)))


def test_utc_converted_to_taipei_and_month():
    # 2026-11-30 17:00 UTC = 2026-12-01 01:00 台灣時間 → 屬於 12 月
    e = Event(**base(start_at=datetime(2026, 11, 30, 17, 0, tzinfo=UTC)))
    assert e.start_at.isoformat() == "2026-12-01T01:00:00+08:00"
    assert e.month == "2026-12"


def test_unknown_tag_rejected():
    with pytest.raises(ValidationError, match="未知標籤"):
        Event(**base(tags=["免費晚餐"]))


def test_passport_category_becomes_tag():
    e = Event(**base(tags=[], learning_passport_hours=[{"category": "人文藝術", "hours": 3}]))
    assert e.tags == ["人文藝術"]
    assert Category.CREDIT_HOURS in e.categories


def test_tag_catalog_v1_counts():
    """訂閱標籤 v1（#26）：33 個標籤、6 個後端類別，改清單時要一起更新這裡。"""
    counts = {c: sum(1 for v in TAG_CATALOG.values() if v == c) for c in Category}
    assert counts == {
        Category.CREDIT_HOURS: 9,
        Category.FREE_PERKS: 4,
        Category.CAREER: 4,
        Category.ENTERTAINMENT_OTHER: 2,
        Category.FORMAT: 8,
        Category.CLUB: 6,
    }
    assert set(CATEGORY_LABELS) == set(Category)


@pytest.mark.parametrize("old", ["免費便當", "免費點心", "職涯講座", "企業參訪", "展覽", "校外服務學習"])
def test_removed_tags_rejected(old):
    """v1 刪掉或改名的標籤不能再使用。"""
    with pytest.raises(ValidationError, match="未知標籤"):
        Event(**base(tags=[old]))


def test_passport_groups_cover_all_categories_once():
    """學習護照 4 大類底下的細類，要剛好涵蓋 LEARNING_PASSPORT_CATEGORIES，不重複、不遺漏。"""
    children = [c for cs in LEARNING_PASSPORT_GROUPS.values() for c in cs]
    assert sorted(children) == sorted(LEARNING_PASSPORT_CATEGORIES)
    assert len(children) == len(set(children))
    # 大類只是顯示用的標題，不是標籤（「人文藝術」「國際視野」剛好和細類同名）
    assert "生活知能" not in TAG_CATALOG and "服務學習" not in TAG_CATALOG


def test_end_before_start_rejected():
    with pytest.raises(ValidationError, match="end_at"):
        Event(**base(end_at="2026-11-06T18:00:00+08:00"))


def test_registered_over_capacity_rejected():
    with pytest.raises(ValidationError, match="capacity"):
        Event(**base(capacity=10, registered_count=11))


def test_is_full():
    assert Event(**base(capacity=120, registered_count=120)).is_full
    assert not Event(**base(capacity=120, registered_count=3)).is_full
    assert not Event(**base()).is_full


def test_external_registration_needs_url():
    with pytest.raises(ValidationError, match="registration_url"):
        Event(**base(registration_method=RegistrationMethod.EXTERNAL))


def test_unknown_field_rejected():
    with pytest.raises(ValidationError):
        Event(**base(date="11/6"))


def test_dynamo_roundtrip():
    e = Event(
        **base(
            learning_passport_hours=[{"category": "院週會", "hours": 2}],
            soft_skill_hours=[{"category": "批判思考", "hours": 0.66}],
            capacity=120,
            registered_count=7,
            status=Status.PUBLISHED,
        )
    )
    item = e.to_dynamo_item()
    assert item["month"] == "2026-11"
    assert item["soft_skill_hours"][0]["hours"] == Decimal("0.66")
    assert "end_at" not in item  # 空值不寫入
    assert Event.from_dynamo_item(item) == e


def test_make_event_id_is_stable():
    a = make_event_id(Source.NCU_API, "S20261016001-1")
    assert a == make_event_id(Source.NCU_API, "S20261016001-1")
    assert a != make_event_id(Source.NCU_API, "S20261016001-2")
    assert a.startswith("ncu_api-")


def test_poster_schema_exports():
    schema = PosterExtraction.model_json_schema()
    assert "start_at" in schema["properties"]
    assert "learning_passport_hours" in schema["properties"]


def test_new_optional_fields_defaults():
    e = Event(**base())
    assert e.session_id is None
    assert e.activity_title is None
    assert e.image_urls == []
    assert e.registration_status is None
    assert e.sdgs_tags == []
    assert e.hour_tags == []
    assert e.views is None
    assert e.scraped_at is None
    assert e.waitlist_capacity is None
    assert e.waitlist_count is None


def test_empty_tags_allowed():
    # 爬蟲資料常推不出標籤，標籤可為空
    e = Event(**base(tags=[]))
    assert e.tags == []


def test_new_optional_fields_populated_and_dynamo_roundtrip():
    e = Event(
        **base(
            session_id="115A03001",
            activity_title="前瞻系列講座",
            image_urls=["https://example.com/poster.jpg"],
            registration_status=RegistrationStatus.OPEN,
            sdgs_tags=["SDG 4 優質教育"],
            hour_tags=[{"category": "自我探索與生涯規劃", "hours": 2.0}],
            views=150,
            scraped_at="2026-11-12T10:00:00+08:00",
        )
    )
    assert e.session_id == "115A03001"
    assert e.activity_title == "前瞻系列講座"
    assert str(e.image_urls[0]) == "https://example.com/poster.jpg"
    assert e.registration_status == RegistrationStatus.OPEN
    assert e.sdgs_tags == ["SDG 4 優質教育"]
    assert e.hour_tags[0].hours == 2.0
    assert e.views == 150
    assert e.scraped_at.isoformat() == "2026-11-12T10:00:00+08:00"

    item = e.to_dynamo_item()
    assert item["session_id"] == "115A03001"
    assert item["views"] == 150
    assert Event.from_dynamo_item(item) == e


def test_registration_status_values():
    for status in ("open", "closed", "full", "not_started"):
        e = Event(**base(registration_status=status))
        assert e.registration_status == status

    with pytest.raises(ValidationError):
        Event(**base(registration_status="invalid_status"))


def test_content_hash_excludes_volatile_fields():
    e1 = Event(
        **base(
            created_at="2026-11-01T10:00:00+08:00",
            updated_at="2026-11-01T10:00:00+08:00",
            scraped_at="2026-11-01T10:00:00+08:00",
            views=10,
        )
    )
    assert e1.content_hash is None

    e2 = Event(
        **base(
            created_at="2026-11-02T12:00:00+08:00",
            updated_at="2026-11-02T12:00:00+08:00",
            scraped_at="2026-11-02T12:00:00+08:00",
            views=999,
            content_hash="stale-hash",
        )
    )
    assert e1.compute_content_hash() == e2.compute_content_hash()

    e3 = Event(**base(title="改過標題"))
    assert e1.compute_content_hash() != e3.compute_content_hash()


def test_content_hash_changes_when_tag_category_changes(monkeypatch):
    # test if 2 events w/ same tags but different categories would have different hashes
    monkeypatch.setitem(TAG_CATALOG, "測試", Category.FORMAT)
    e1 = Event(**base(tags=["測試"]))
    categories_1 = e1.categories
    hash_1 = e1.compute_content_hash()

    monkeypatch.setitem(TAG_CATALOG, "測試", Category.CAREER)
    e2 = Event(**base(tags=["測試"]))
    categories_2 = e2.categories
    hash_2 = e2.compute_content_hash()

    assert e1.tags == e2.tags
    assert categories_1 != categories_2
    assert hash_1 != hash_2
