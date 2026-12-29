"""rich menu 腳本的測試：用假的 LINE 伺服器替身，不連網路。"""

import json
import re
import struct
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from linebot.v3.messaging import ApiClient, Configuration, MessagingApi, MessagingApiBlob, URIAction
from linebot.v3.messaging.exceptions import ApiException

import setup_rich_menu as rich_menu

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
FRONTEND_URL = "https://example.cloudfront.net"


class FakeLine:
    """記住選單、圖片、別名與預設選單的假 LINE；沿用真的 SDK 組出請求。"""

    def __init__(self):
        self.menus, self.images, self.aliases = {}, {}, {}
        self.default = None
        self.created = 0
        self.fail_image_upload = False
        self.fail_alias = None

    def request(self, method, url, body=None, **_):
        path = urlsplit(url).path.removeprefix("/v2/bot")
        status, data = self.respond(method, path, body)
        return SimpleNamespace(
            status=status, reason="", data=json.dumps(data).encode(), headers={"Content-Type": "application/json"}
        )

    def respond(self, method, path, body):
        if (method, path) == ("GET", "/richmenu/list"):
            return 200, {"richmenus": [{**menu, "richMenuId": id_} for id_, menu in self.menus.items()]}
        if (method, path) == ("GET", "/richmenu/alias/list"):
            return 200, {"aliases": [{"richMenuAliasId": a, "richMenuId": m} for a, m in self.aliases.items()]}
        if (method, path) == ("POST", "/richmenu"):
            self.created += 1
            self.menus[f"richmenu-{self.created}"] = json.loads(body)
            return 200, {"richMenuId": f"richmenu-{self.created}"}
        if (method, path) == ("POST", "/richmenu/alias"):
            request = json.loads(body)
            if request["richMenuAliasId"] in self.aliases:
                return 400, {"message": "conflict"}
            self.aliases[request["richMenuAliasId"]] = request["richMenuId"]
            return 200, {}
        if match := re.fullmatch(r"/richmenu/alias/([^/]+)", path):
            if match[1] == self.fail_alias:
                return 500, {"message": "error"}
            self.aliases[match[1]] = json.loads(body)["richMenuId"]
            return 200, {}
        if match := re.fullmatch(r"/richmenu/([^/]+)/content", path):
            if self.fail_image_upload:
                return 500, {"message": "error"}
            self.images[match[1]] = body
            return 200, {}
        if match := re.fullmatch(r"/user/all/richmenu/([^/]+)", path):
            self.default = match[1]
            return 200, {}
        if method == "DELETE" and (match := re.fullmatch(r"/richmenu/([^/]+)", path)):
            del self.menus[match[1]]
            return 200, {}
        raise AssertionError(f"沒有預期的請求：{method} {path}")


@pytest.fixture
def line():
    return FakeLine()


def run_apply(line):
    client = ApiClient(Configuration(access_token="test-token"))
    client.rest_client.pool_manager = line
    rich_menu.apply(MessagingApi(client), MessagingApiBlob(client), FRONTEND_URL)


def test_apply_twice_leaves_one_working_set_of_tabs(line):
    """重跑後只留一組選單，分頁列指向的選單都存在，別人建的選單不受影響。"""
    line.menus["others"] = {
        "size": {"width": 2500, "height": 843},
        "selected": False,
        "name": "fomoless-campaign",
        "chatBarText": "x",
        "areas": [],
    }
    line.aliases["help"] = "others"
    run_apply(line)
    run_apply(line)

    assert "others" in line.menus and line.aliases["help"] == "others"
    assert len(line.menus) == 1 + len(rich_menu.TABS)
    assert line.default == line.aliases["fomoless-tab-find"]
    for tab in rich_menu.TABS:
        menu_id = line.aliases[tab.alias]
        assert line.menus[menu_id]["name"] == tab.alias
        assert line.images[menu_id] == (rich_menu.IMAGE_DIR / f"{tab.key}.png").read_bytes()
        switches = [a["action"] for a in line.menus[menu_id]["areas"] if a["action"]["type"] == "richmenuswitch"]
        assert [s["richMenuAliasId"] for s in switches] == [
            "fomoless-tab-find",
            "fomoless-tab-host",
            "fomoless-tab-help",
        ]


def test_failed_run_keeps_old_menu_and_rerun_recovers(line):
    run_apply(line)
    old_default, old_aliases = line.default, dict(line.aliases)
    line.fail_image_upload = True
    with pytest.raises(ApiException):
        run_apply(line)
    assert (line.default, line.aliases) == (old_default, old_aliases)
    assert old_default in line.menus

    line.fail_image_upload = False
    run_apply(line)
    assert len(line.menus) == len(rich_menu.TABS)


def test_failure_while_switching_keeps_every_tab_usable_and_rerun_recovers(line):
    """切換到一半失敗：別名和預設選單仍指向存在的選單，再跑一次就回到同一版。"""
    run_apply(line)
    line.fail_alias = "fomoless-tab-host"
    with pytest.raises(ApiException):
        run_apply(line)
    assert {line.default, *line.aliases.values()} <= line.menus.keys()

    line.fail_alias = None
    run_apply(line)
    assert set(line.aliases.values()) == line.menus.keys()
    assert line.default == line.aliases["fomoless-tab-find"]


@pytest.mark.parametrize("tab", rich_menu.TABS, ids=lambda tab: tab.key)
def test_buttons_cover_the_image_without_overlap(tab):
    """整張圖每個位置都剛好屬於一個按鈕。"""
    boxes = [area.bounds for area in rich_menu.build_menu(tab, FRONTEND_URL).areas]
    assert sum(b.width * b.height for b in boxes) == rich_menu.WIDTH * rich_menu.HEIGHT
    assert all(b.x + b.width <= rich_menu.WIDTH and b.y + b.height <= rich_menu.HEIGHT for b in boxes)
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            apart_x = a.x + a.width <= b.x or b.x + b.width <= a.x
            apart_y = a.y + a.height <= b.y or b.y + b.height <= a.y
            assert apart_x or apart_y


@pytest.mark.parametrize("tab", rich_menu.TABS, ids=lambda tab: tab.key)
def test_image_meets_line_limits(tab):
    """換圖時擋下尺寸不對或超過 1 MB 的檔案。"""
    data = (rich_menu.IMAGE_DIR / f"{tab.key}.png").read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", data[16:24]) == (rich_menu.WIDTH, rich_menu.HEIGHT)
    assert len(data) <= 1024 * 1024


def test_web_buttons_open_existing_pages():
    actions = [area.action for tab in rich_menu.TABS for area in rich_menu.build_menu(tab, FRONTEND_URL).areas]
    paths = [urlsplit(action.uri).path for action in actions if isinstance(action, URIAction)]
    assert len(paths) == 8
    for path in paths:
        assert (FRONTEND / path.strip("/") / "index.html").is_file(), path
