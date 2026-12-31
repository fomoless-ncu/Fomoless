"""投稿頁的 LINE 卡片預覽是仿製的，字數和標籤上限要和真的卡片一樣。"""

import re
from pathlib import Path

import pytest

import activity_flex

PAGE = Path(__file__).resolve().parents[1] / "frontend" / "host-submission" / "index.html"


@pytest.mark.parametrize("name", ["MAX_TITLE_CHARS", "MAX_FIELD_CHARS", "MAX_TAGS_SHOWN", "MAX_COVER_CHARS"])
def test_preview_limits_match_line_card(name):
    found = re.search(rf"{name}: (\d+)", PAGE.read_text(encoding="utf-8"))
    assert found and int(found[1]) == getattr(activity_flex, name)
