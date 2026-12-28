"""投稿預填（backend/submission/prefill.py、poster.py）：依據比對、衝突、海報與 QR code。不呼叫 LLM。"""

from datetime import date
from io import BytesIO

import poster
import pytest
import zxingcpp
from PIL import Image
from poster import PosterError, read_poster, web_url
from prefill import build_prefill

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


def prefill(copy_result=None, poster_result=None, *, copy=COPY, qr_urls=()):
    return build_prefill(
        copy=copy,
        redacted_copy=copy,
        from_copy=copy_result,
        from_poster=poster_result,
        qr_urls=list(qr_urls),
        today=TODAY,
    )


def test_copy_only_fills_every_field_with_source():
    result = prefill(from_copy())
    fields = result["fields"]
    assert fields["start_at"]["value"] == "2027-01-08T19:00:00+08:00"
    assert fields["end_at"]["value"] == "2027-01-08T21:00:00+08:00"
    assert fields["title"] == {"value": "AI 時代的職涯選擇", "src": "文案", "evidence": "AI 時代的職涯選擇"}
    assert fields["tags"]["value"] == ["工作坊", "餐點"]
    assert fields["learning_passport_hours"]["value"] == [{"category": "自我探索與生涯規劃", "hours": 2.0}]
    assert fields["description"]["value"] == COPY
    assert result["missing_fields"] == result["conflicts"] == result["warnings"] == []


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
    assert result["missing_fields"] == ["host", "start_at"]


def test_different_sources_are_listed_copy_first():
    result = prefill(from_copy(), extraction(title="ＡＩ時代的職涯選擇", start_date="2027/1/7", start_time="19:00"))
    assert result["conflicts"] == ["start_at"]
    assert [(c["value"][:10], c["src"]) for c in result["fields"]["start_at"]["conflict"]] == [
        ("2027-01-08", "文案"),
        ("2027-01-07", "海報"),
    ]
    assert result["fields"]["title"]["src"] == "文案、海報"  # 全形半形不同不算衝突


def test_qr_code_beats_url_read_by_model():
    result = prefill(
        None, extraction(registration_url="https://forms.gle/Abc"), copy="", qr_urls=["https://forms.gle/AbC"]
    )
    assert result["fields"]["registration_url"]["value"] == "https://forms.gle/AbC"
    assert result["fields"]["registration_url"]["src"] == "QR code"


def test_url_paths_are_case_sensitive_and_multiple_qr_codes_conflict():
    result = prefill(from_copy(), qr_urls=["https://forms.gle/abc", "https://forms.gle/AbC/"])
    assert [c["src"] for c in result["fields"]["registration_url"]["conflict"]] == ["文案、QR code", "QR code"]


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
    result = prefill(None, extraction(**values), copy="")
    assert ("start_at" in result["fields"]) is filled
    assert any(message in w["message"] for w in result["warnings"])


def test_end_before_start_is_left_blank():
    result = prefill(None, extraction(start_date="2027/1/8", start_time="19:00", end_time="下午5:00"), copy="")
    assert "end_at" not in result["fields"]
    assert result["warnings"][0]["field"] == "end_at"


def test_hours_must_match_the_whole_number():
    evidence = "人文藝術 12 小時"
    for hours, filled in ((2, False), (12, True)):
        entry = {"category": "人文藝術", "hours": hours, "evidence": evidence}
        assert (
            "learning_passport_hours" in prefill(None, extraction(learning_passport_hours=[entry]))["fields"]
        ) is filled


def test_failed_extraction_still_keeps_copy_as_description():
    result = prefill()
    assert list(result["fields"]) == ["description"]
    assert result["missing_fields"] == ["title", "host", "start_at", "mode"]


def test_contact_info_in_description_is_flagged():
    result = prefill(copy="洽詢 03-4227151")
    assert result["fields"]["description"]["value"] == "洽詢 03-4227151"  # 不偷改主辦方的文字
    assert result["warnings"][0]["field"] == "description"


# ---- 海報 ----
def encode(image: Image.Image, fmt="PNG") -> bytes:
    output = BytesIO()
    image.save(output, fmt)
    return output.getvalue()


def poster_with_qr(*texts: str) -> bytes:
    canvas = Image.new("RGB", (1200, 700), "white")
    for i, text in enumerate(texts):
        code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode)
        canvas.paste(Image.fromarray(code.to_image(scale=8)).convert("RGB"), (40 + i * 550, 60))
    return encode(canvas)


def test_read_poster_decodes_qr_urls_only():
    result = read_poster(poster_with_qr("https://forms.gle/AbC", "WIFI:S:ncu;;"))
    assert result.qr_urls == ["https://forms.gle/AbC"]
    assert result.jpeg.startswith(b"\xff\xd8")


def test_read_poster_shrinks_large_image():
    result = read_poster(encode(Image.new("RGBA", (5000, 1000), "red")))
    assert max(Image.open(BytesIO(result.jpeg)).size) == poster.MAX_SIDE


def test_read_poster_rejects_bad_files(monkeypatch):
    for data in (b"", b"not an image", encode(Image.new("RGB", (9, 9)), "GIF")):
        with pytest.raises(PosterError, match="讀不到"):
            read_poster(data)
    with pytest.raises(PosterError, match="檔案太大"):
        read_poster(b"x" * (poster.MAX_POSTER_BYTES + 1))
    monkeypatch.setattr(poster, "MAX_PIXELS", 50)
    with pytest.raises(PosterError, match="尺寸太大"):
        read_poster(encode(Image.new("RGB", (10, 10))))


def test_qr_failure_does_not_block_poster(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(poster.zxingcpp, "read_barcodes", broken)
    assert read_poster(encode(Image.new("RGB", (10, 10)))).qr_urls == []


def test_web_url():
    assert web_url(" https://a.tw/x ") == "https://a.tw/x"
    for bad in ("javascript:alert(1)", "https://", "ftp://a.tw", "https://a.tw/a b", "http://[bad"):
        assert web_url(bad) is None
