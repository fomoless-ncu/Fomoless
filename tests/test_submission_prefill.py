"""投稿預填（backend/submission/prefill.py、poster.py）：依據比對、日期提醒與海報縮圖。不呼叫 LLM。"""

from datetime import date
from io import BytesIO

import poster
import pytest
from PIL import Image
from poster import PosterError, to_jpeg
from prefill import build_prefill, web_url

from llm.host_submission import HostExtraction

TODAY = date(2026, 12, 28)
COPY = """【AI 時代的職涯選擇】工作坊
主辦：資管系學會
講者：王小明（資深工程師）
時間：1/8（五）晚上7:00–9:00
地點：工程五館 E1-101
現場提供餐盒，可認證學習護照「自我探索與生涯規劃」2 小時
報名：https://forms.gle/AbC"""


def extraction(**values) -> HostExtraction:
    blank = dict.fromkeys(HostExtraction.model_fields)
    return HostExtraction.model_validate(blank | {"tags": [], "learning_passport_hours": []} | values)


def from_copy(**overrides) -> HostExtraction:
    return extraction(
        **{
            "title": "AI 時代的職涯選擇",
            "host": "資管系學會",
            "speaker": "王小明（資深工程師）",
            "start_date": "1/8（五）",
            "start_time": "晚上7:00",
            "end_time": "9:00",
            "location": "工程五館 E1-101",
            "perks": "現場提供餐盒",
            "registration_url": "https://forms.gle/AbC",
            "mode": {"value": "onsite", "evidence": "工程五館 E1-101"},
            "tags": [{"tag": "工作坊", "evidence": "工作坊"}, {"tag": "餐點", "evidence": "現場提供餐盒"}],
            "learning_passport_hours": [
                {"category": "自我探索與生涯規劃", "hours": 2, "evidence": "學習護照「自我探索與生涯規劃」2 小時"}
            ],
        }
        | overrides
    )


def prefill(result=None, copy=COPY):
    return build_prefill(copy=copy, redacted_copy=copy, extraction=result, today=TODAY)


def quoted(**values):
    """文案就是這些原文片段，只測換算規則。"""
    return prefill(extraction(**values), copy=" ".join(v for v in values.values() if isinstance(v, str)))


def test_copy_fills_every_field():
    result = prefill(from_copy())
    fields = result["fields"]
    assert fields["start_at"]["value"] == "2027-01-08T19:00:00+08:00"
    assert fields["end_at"]["value"] == "2027-01-08T21:00:00+08:00"
    assert fields["title"] == {"value": "AI 時代的職涯選擇", "evidence": "AI 時代的職涯選擇"}
    assert fields["tags"]["value"] == ["工作坊", "餐點"]
    assert fields["learning_passport_hours"]["value"] == [{"category": "自我探索與生涯規劃", "hours": 2.0}]
    assert fields["description"]["value"] == COPY
    assert result["warnings"] == []


def test_values_not_in_copy_are_dropped():
    result = prefill(
        from_copy(
            host="學務處",
            start_date="1/9",
            location="國鼎圖書資料館",
            registration_url="https://evil.example/x",
            tags=[{"tag": "抽獎", "evidence": "有抽獎"}, {"tag": "不存在", "evidence": "工作坊"}],
            learning_passport_hours=[
                {"category": "自我探索與生涯規劃", "hours": 3, "evidence": "學習護照「自我探索與生涯規劃」2 小時"}
            ],
        )
    )
    assert not {"host", "start_at", "location", "registration_url", "tags", "learning_passport_hours"} & set(
        result["fields"]
    )


@pytest.mark.parametrize(
    ("values", "message", "filled"),
    [
        ({"start_date": "2027/1/8（四）", "start_time": "19:00"}, "不是那個星期", True),
        ({"start_date": "2026/12/1", "start_time": "19:00"}, "已經過了", True),
        ({"start_date": "2027/1/8"}, "請補上開始時間", False),
        ({"start_date": "下週五", "start_time": "19:00"}, "看不出完整日期", False),
    ],
)
def test_suspicious_dates_are_flagged(values, message, filled):
    result = quoted(**values)
    assert ("start_at" in result["fields"]) is filled
    assert any(message in w["message"] for w in result["warnings"])


def test_ongoing_event_is_not_flagged_as_past():
    """展期一個月的書展：已經開始但還沒結束，審查 #88 時用真實活動發現。"""
    result = quoted(start_date="2026 11.3", start_time="8:00", end_date="2027 1.31", end_time="22:00")
    assert result["fields"]["start_at"]["value"] == "2026-11-03T08:00:00+08:00"
    assert result["fields"]["end_at"]["value"] == "2027-01-31T22:00:00+08:00"
    assert result["warnings"] == []


def test_ongoing_event_without_year_keeps_this_year_and_asks():
    result = quoted(start_date="11/3", start_time="8:00", end_date="1/31", end_time="22:00")
    assert result["fields"]["start_at"]["value"] == "2026-11-03T08:00:00+08:00"
    assert result["fields"]["end_at"]["value"] == "2027-01-31T22:00:00+08:00"
    assert [w["field"] for w in result["warnings"]] == ["start_at"]
    assert "沒寫年份" in result["warnings"][0]["message"]


def test_other_session_in_copy_is_flagged():
    result = quoted(start_date="2027/1/8", start_time="19:00", other_session="1/15 19:00")
    assert result["fields"]["start_at"]["value"] == "2027-01-08T19:00:00+08:00"
    assert "不只一個場次（還有「1/15 19:00」）" in result["warnings"][0]["message"]


def test_other_session_must_be_quoted_and_different():
    same = quoted(start_date="2027/1/8", start_time="19:00", other_session="2027/1/8 19:00")
    invented = prefill(from_copy(other_session="1/20 19:00"))
    assert same["warnings"] == invented["warnings"] == []


@pytest.mark.parametrize("label", ["主辦單位：", "主辦: ", "承辦單位 "])
def test_host_label_is_removed(label):
    assert quoted(host=f"{label}資管系學會")["fields"]["host"]["value"] == "資管系學會"


def test_end_before_start_is_left_blank():
    result = quoted(start_date="2027/1/8", start_time="19:00", end_time="下午5:00")
    assert "end_at" not in result["fields"]
    assert result["warnings"][0]["field"] == "end_at"


def test_hours_must_match_the_whole_number():
    evidence = "人文藝術 12 小時"
    for hours, filled in ((2, False), (12, True)):
        entry = {"category": "人文藝術", "hours": hours, "evidence": evidence}
        assert (
            "learning_passport_hours" in prefill(extraction(learning_passport_hours=[entry]), evidence)["fields"]
        ) is filled


def test_failed_extraction_still_keeps_copy_as_description():
    result = prefill()
    assert list(result["fields"]) == ["description"]


def test_contact_info_in_description_is_flagged():
    result = prefill(copy="洽詢 03-4227151")
    assert result["fields"]["description"]["value"] == "洽詢 03-4227151"  # 不偷改主辦方的文字
    assert result["warnings"][0]["field"] == "description"


# ---- 海報 ----
def encode(image: Image.Image, fmt="PNG") -> bytes:
    output = BytesIO()
    image.save(output, fmt)
    return output.getvalue()


def test_poster_becomes_small_jpeg_without_metadata():
    exif = Image.Exif()
    exif[0x010F] = "手機型號"
    output = BytesIO()
    Image.new("RGB", (3000, 1000), "red").save(output, "JPEG", exif=exif)
    result = Image.open(BytesIO(to_jpeg(output.getvalue())))
    assert (result.format, result.size) == ("JPEG", (1024, 341))
    assert not result.getexif()


def test_transparent_poster_gets_white_background():
    result = Image.open(BytesIO(to_jpeg(encode(Image.new("RGBA", (20, 20), (0, 0, 0, 0))))))
    assert result.getpixel((10, 10)) == (255, 255, 255)


def test_bad_poster_files_are_rejected(monkeypatch):
    for data in (b"", b"not an image", encode(Image.new("RGB", (9, 9)), "GIF")):
        with pytest.raises(PosterError, match="讀不到"):
            to_jpeg(data)
    with pytest.raises(PosterError, match="檔案太大"):
        to_jpeg(b"x" * (poster.MAX_POSTER_BYTES + 1))
    monkeypatch.setattr(poster, "MAX_PIXELS", 50)
    with pytest.raises(PosterError, match="尺寸太大"):
        to_jpeg(encode(Image.new("RGB", (10, 10))))


def test_web_url():
    assert web_url(" https://a.tw/x ") == "https://a.tw/x"
    for bad in ("javascript:alert(1)", "https://", "ftp://a.tw", "https://a.tw/a b", "http://[bad"):
        assert web_url(bad) is None


def test_range_copied_as_start_time_fills_the_end():
    fields = quoted(start_date="2027/1/8", start_time="17:00–21:00")["fields"]
    assert fields["start_at"]["value"] == "2027-01-08T17:00:00+08:00"
    assert fields["end_at"]["value"] == "2027-01-08T21:00:00+08:00"


@pytest.mark.parametrize(
    ("evidence", "hours", "kept"),
    [
        ("自我探索與生涯規劃學習時數一小時", 1, True),
        ("自我探索與生涯規劃兩個小時", 2, True),
        ("自我探索與生涯規劃十二小時", 2, False),
        ("自我探索與生涯規劃一個半小時", 1, False),
    ],
)
def test_hours_written_in_chinese(evidence, hours, kept):
    entry = {"category": "自我探索與生涯規劃", "hours": hours, "evidence": evidence}
    result = prefill(extraction(learning_passport_hours=[entry]), copy=evidence)
    assert ("learning_passport_hours" in result["fields"]) == kept


def test_year_comes_from_another_date_in_the_copy():
    copy = "迎新 9/14 19:00，報名到 2026/9/10"
    result = prefill(extraction(start_date="9/14", start_time="19:00"), copy=copy)
    assert result["fields"]["start_at"]["value"] == "2026-09-14T19:00:00+08:00"
    assert "已經過了" in result["warnings"][0]["message"]
