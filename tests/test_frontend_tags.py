"""frontend/subscription/tags.js 的標籤要跟 shared/models.py 的 TAG_CATALOG 一致（#23 FE-1）。"""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

from shared import models  # noqa: E402

TAGS_JS = ROOT / "frontend" / "subscription" / "tags.js"

# 前端區塊 key → 這個區塊裡「非活動形式」標籤的後端類別
SECTION_CATEGORY = {
    "credit_hours": "credit_hours",
    "free_perks": "free_perks",
    "career": "career",
    "entertainment_other": "entertainment_other",
    "club": "club",
}


def load_sections():
    text = TAGS_JS.read_text(encoding="utf-8")
    body = text.split("window.FOMO_TAG_SECTIONS =", 1)[1].strip().rstrip(";")
    return json.loads(body)


def catalog_v1_merged():
    return {c.value for c in models.Category} >= {"format", "club"}


def test_tags_js_is_valid():
    sections = load_sections()
    assert [s["key"] for s in sections] == list(SECTION_CATEGORY)
    for s in sections:
        for g in s["groups"]:
            assert g["tags"], f"{s['name']} {g['name']} 沒有標籤"
            assert len(g["tags"]) == len(set(g["tags"]))


def test_shared_formats():
    """兩區都有的活動形式才加區塊前綴（#36 組長說明），目前是講座、工作坊、競賽。"""
    sections = load_sections()
    count = {}
    for s in sections:
        for g in s["groups"]:
            if g.get("format"):
                for tag in g["tags"]:
                    count[tag] = count.get(tag, 0) + 1
    assert {t for t, n in count.items() if n > 1} == {"講座", "工作坊", "競賽"}


@pytest.mark.skipif(not catalog_v1_merged(), reason="等 PR #30（標籤清單 v1）合併進 develop")
def test_tags_match_catalog():
    sections = load_sections()
    seen = set()
    for s in sections:
        for g in s["groups"]:
            for tag in g["tags"]:
                assert tag in models.TAG_CATALOG, f"{tag} 不在 TAG_CATALOG"
                cat = models.TAG_CATALOG[tag].value
                assert cat == ("format" if g.get("format") else SECTION_CATEGORY[s["key"]]), tag
                seen.add(tag)
    assert seen == set(models.TAG_CATALOG), f"前端少了：{set(models.TAG_CATALOG) - seen}"


@pytest.mark.skipif(not catalog_v1_merged(), reason="等 PR #30（標籤清單 v1）合併進 develop")
def test_subscription_keys_match_backend():
    """頁面會存的每一個值，後端都要接受；反過來也一樣。"""
    count = [t for s in load_sections() for g in s["groups"] if g.get("format") for t in g["tags"]]
    keys = {
        f"{s['name']}:{t}" if g.get("format") and count.count(t) > 1 else t
        for s in load_sections()
        for g in s["groups"]
        for t in g["tags"]
    }
    assert keys == models.VALID_SUBSCRIPTION_KEYS


def test_learning_passport_groups_match():
    sections = load_sections()
    credit = next(s for s in sections if s["key"] == "credit_hours")
    front = [t for g in credit["groups"] for t in g["tags"]]
    back = [t for tags in models.LEARNING_PASSPORT_GROUPS.values() for t in tags]
    assert sorted(front) == sorted(back)
