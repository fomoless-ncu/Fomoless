"""列出 rich menu 每個分頁、每個按鈕的點擊次數與人數（#135）。

用法（AWS 要先登入，會從 Parameter Store 讀 LINE 的 channel access token）：
    python scripts/rich_menu_stats.py prod                 # 最近 28 天
    python scripts/rich_menu_stats.py prod --days 7

- 只看得到目前這一版選單：重新套用選單後，舊版的數字要用舊選單的 ID 才查得到
- 點擊的人少於 20 人時，LINE 不提供數字（保護隱私）；人數多的期間才看得到
- 統計通常隔天才算完，所以算到昨天；LINE 限制每小時 60 次，一次執行會用掉 3 次
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone

import boto3
from linebot.v3.insight import ApiClient as InsightClient
from linebot.v3.insight import Configuration as InsightConfiguration
from linebot.v3.insight import Insight
from linebot.v3.insight.exceptions import ApiException
from linebot.v3.messaging import ApiClient, Configuration, MessagingApi, RichMenuResponse

from setup_rich_menu import TABS

LINE_TIMEZONE = timezone(timedelta(hours=9))  # LINE 用日本時間切日期
MAX_DAYS = 396


def period(days: int, today: date) -> tuple[str, str]:
    """到昨天為止的 days 天，格式是 LINE 要的 yyyyMMdd。"""
    return f"{today - timedelta(days=days):%Y%m%d}", f"{today - timedelta(days=1):%Y%m%d}"


def report(menu: RichMenuResponse, insight: Insight, start: str, end: str) -> list[str]:
    """一個分頁的統計，按鈕依點擊次數由多到少。"""
    try:
        stats = insight.get_rich_menu_insight_summary(menu.rich_menu_id, start, end)
    except ApiException as error:
        if error.status == 404:
            return ["  還沒有統計（剛建立的選單要隔天才有）"]
        raise
    if stats.impression is None:
        return ["  點擊的人少於 20 人，LINE 不提供數字；可以把 --days 加大再試"]
    views = stats.impression.metrics
    lines = [f"  看到選單：{views.count} 次、{views.unique_users} 人"]
    labels = {(a.bounds.x, a.bounds.y): a.action.label for a in menu.areas}
    for click in sorted(stats.clicks or [], key=lambda c: -c.metrics.count):
        label = labels.get((click.bounds.x, click.bounds.y), "（未知按鈕）")
        lines.append(f"  {label}：{click.metrics.count} 次、{click.metrics.unique_users} 人")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description="列出 rich menu 每個按鈕的點擊次數")
    parser.add_argument("stage", choices=["dev", "prod"])
    parser.add_argument("--days", type=int, default=28, help=f"統計到昨天為止的幾天，最多 {MAX_DAYS}")
    args = parser.parse_args()
    if not 1 <= args.days <= MAX_DAYS:
        parser.error(f"--days 要在 1 到 {MAX_DAYS} 之間")

    name = f"/fomoless/{args.stage}/line-channel-access-token"
    token = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    start, end = period(args.days, datetime.now(LINE_TIMEZONE).date())
    with (
        ApiClient(Configuration(access_token=token)) as messaging,
        InsightClient(InsightConfiguration(access_token=token)) as insight,
    ):
        menus = {menu.name: menu for menu in MessagingApi(messaging).get_rich_menu_list().richmenus}
        print(f"{start}–{end}（日本時間）")
        for tab in TABS:
            print(f"「{tab.label}」分頁")
            menu = menus.get(tab.alias)
            print("\n".join(report(menu, Insight(insight), start, end) if menu else ["  這個帳號還沒有套用選單"]))


if __name__ == "__main__":
    main()
