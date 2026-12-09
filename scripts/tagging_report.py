"""用真實爬蟲資料比較貼標籤規則改版前後（DB-4，#21）。

用法（爬蟲 JSON 不進 repo，放在 gitignored 的 crawler/output/）：
    python -X utf8 scripts/tagging_report.py crawler/output/portal_activities_2026-12-03.json

輸出 Markdown，可以直接貼進 PR：
- 沒有標籤的比例（排除學習護照）：和 docs/tagging.md 12/3 的 68.2% 同一個定義
- 沒有形式／主題標籤的比例：福利也不算，等於 #70 會呼叫 LLM 補標的場次
- 每個標籤貼到幾筆、改版後新增的福利說明（perks）範例
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.adapters.portal import from_portal_crawler  # noqa: E402
from shared.import_portal import load_items  # noqa: E402
from shared.models import TAG_CATALOG, Category, Event  # noqa: E402

# 改版前 portal.py 的規則：標題含標籤名稱，加上 2 條同義詞
_OLD_KEYWORDS = {"講座": {"演講", "論壇"}, "競賽": {"比賽", "大賽"}}


def old_tags(item: dict, event: Event) -> list[str]:
    title = f"{item.get('title') or ''}；{event.title}"
    tags = [t for t in TAG_CATALOG if t in title]
    tags += [t for t, kws in _OLD_KEYWORDS.items() if any(k in title for k in kws)]
    tags += [h.category for h in event.learning_passport_hours if h.category in TAG_CATALOG]
    return list(dict.fromkeys(tags))


def _no_tag(tags: list[str]) -> bool:
    return not any(TAG_CATALOG[t] != Category.CREDIT_HOURS for t in tags)


def _no_type(tags: list[str]) -> bool:
    return not any(TAG_CATALOG[t] not in (Category.CREDIT_HOURS, Category.FREE_PERKS) for t in tags)


def _pct(n: int, total: int) -> str:
    return f"{n} / {total}（{n / total:.1%}）" if total else "0 / 0"


def build_report(items: list[dict]) -> str:
    rows: list[tuple[dict, Event, list[str], list[str]]] = []
    for item in items:
        try:
            event = from_portal_crawler(item)
        except Exception as exc:  # 和匯入一樣：壞掉的那筆跳過
            print(f"skip pk={item.get('pk')}: {type(exc).__name__}", file=sys.stderr)
            continue
        rows.append((item, event, old_tags(item, event), list(event.tags)))

    total = len(rows)
    activities: dict[str, list[tuple[list[str], list[str]]]] = {}
    for _item, event, before, after in rows:
        activities.setdefault(event.activity_id or event.event_id, []).append((before, after))

    def act_count(check, idx: int) -> int:
        # 活動底下任一場次有標籤就算有
        return sum(all(check(pair[idx]) for pair in pairs) for pairs in activities.values())

    lines = [
        f"資料：{total} 場次／{len(activities)} 個活動",
        "",
        "| 指標 | 改版前 | 改版後 |",
        "| --- | --- | --- |",
        f"| 沒有標籤的場次（排除學習護照） | {_pct(sum(_no_tag(b) for *_, b, _a in rows), total)} "
        f"| {_pct(sum(_no_tag(a) for *_, a in rows), total)} |",
        f"| 沒有標籤的活動（排除學習護照） | {_pct(act_count(_no_tag, 0), len(activities))} "
        f"| {_pct(act_count(_no_tag, 1), len(activities))} |",
        f"| 沒有形式／主題標籤的場次（#70 會送 LLM） | {_pct(sum(_no_type(b) for *_, b, _a in rows), total)} "
        f"| {_pct(sum(_no_type(a) for *_, a in rows), total)} |",
        f"| 有福利說明（perks）的場次 | 0 | {sum(bool(e.perks) for _i, e, *_ in rows)} |",
        "",
        "| 標籤 | 類別 | 改版前 | 改版後 |",
        "| --- | --- | --- | --- |",
    ]
    before_count = Counter(t for *_, b, _a in rows for t in b)
    after_count = Counter(t for *_, a in rows for t in a)
    for tag, category in TAG_CATALOG.items():
        if before_count[tag] or after_count[tag]:
            lines.append(f"| {tag} | {category.value} | {before_count[tag]} | {after_count[tag]} |")

    untyped = [(e, a) for _i, e, _b, a in rows if _no_type(a)]
    if untyped:
        lines += ["", "<details><summary>改版後仍沒有形式／主題標籤的場次</summary>", ""]
        lines += [f"- {e.title}（{'、'.join(a) or '無'}）" for e, a in untyped]
        lines += ["", "</details>"]
    perks = [(e.title, e.perks) for _i, e, *_ in rows if e.perks]
    if perks:
        lines += ["", "<details><summary>福利說明（perks）範例</summary>", ""]
        lines += [f"- {title}：{text}" for title, text in perks[:15]]
        lines += ["", "</details>"]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", help="爬蟲輸出的 JSON")
    args = parser.parse_args()
    print(build_report(load_items(args.path)))


if __name__ == "__main__":
    main()
