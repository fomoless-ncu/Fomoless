"""rich menu 點擊統計（scripts/rich_menu_stats.py）：用官方文件的回應格式，不連網路。"""

import json
from datetime import date
from types import SimpleNamespace

import pytest
from linebot.v3.insight import ApiClient, Configuration, Insight
from linebot.v3.insight.exceptions import ApiException
from linebot.v3.messaging import RichMenuResponse

from rich_menu_stats import period, report
from setup_rich_menu import TABS, build_menu


@pytest.fixture
def menu() -> RichMenuResponse:
    built = build_menu(TABS[0], "https://site.example").to_dict()
    return RichMenuResponse.from_dict({**built, "richMenuId": "richmenu-1"})


def ask(menu, status: int, data: dict) -> list[str]:
    client = ApiClient(Configuration(access_token="test"))
    reply = SimpleNamespace(
        status=status, reason="", data=json.dumps(data).encode(), headers={"Content-Type": "application/json"}
    )
    client.rest_client.pool_manager = SimpleNamespace(request=lambda *_, **__: reply)
    return report(menu, Insight(client), "20261203", "20261230")


def test_buttons_are_listed_by_clicks(menu):
    def click(label, count, users):
        area = next(a for a in menu.areas if a.action.label == label)
        return {"bounds": area.bounds.to_dict(), "metrics": {"count": count, "uniqueUsers": users}}

    lines = ask(
        menu,
        200,
        {
            "richMenuId": "richmenu-1",
            "impression": {"metrics": {"count": 900, "uniqueUsers": 120}},
            "clicks": [click("活動行事曆", 15, 12), click("本週活動", 74, 55)],
        },
    )
    assert lines == ["  看到選單：900 次、120 人", "  本週活動：74 次、55 人", "  活動行事曆：15 次、12 人"]


def test_too_few_users_is_explained(menu):
    [line] = ask(menu, 200, {"richMenuId": "richmenu-1"})
    assert "少於 20 人" in line


def test_new_menu_without_statistics_is_explained(menu):
    [line] = ask(menu, 404, {"message": "Not found"})
    assert "還沒有統計" in line


def test_other_errors_are_not_hidden(menu):
    with pytest.raises(ApiException):
        ask(menu, 401, {"message": "Authentication failed"})


def test_period_ends_yesterday():
    assert period(7, date(2027, 1, 3)) == ("20261227", "20270102")
