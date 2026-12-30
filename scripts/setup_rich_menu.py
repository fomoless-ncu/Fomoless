"""建立 LINE 官方帳號的 rich menu（三個分頁）並設為所有人的預設選單。

LINE 沒有真的「分頁」：每個分頁是一個 rich menu＋一張圖，上方分頁列用 richmenuswitch 動作切到另一個選單的別名。
可以重複執行：先建好新選單、把別名和預設選單都指過去，最後才刪掉這支腳本以前建的舊選單。
建立選單或上傳圖片失敗時，學生看到的還是舊選單；切換到一半失敗時，新舊分頁會暫時混用，但按鈕都還能按。
兩種情況都是修好後再跑一次就會恢復成同一版。

換圖：換掉 scripts/rich_menu/ 的 PNG（2500×1686、1 MB 以內）再執行一次。
改按鈕文字或連結：改下面的 TABS；按鈕位置有動的話圖片也要一起換。

用法（AWS 要先登入，會從 Parameter Store 讀 LINE 的 channel access token）：
    python scripts/setup_rich_menu.py dev https://xxxx.cloudfront.net
第二個參數是部署輸出的 FrontendUrl。加 --check 只請 LINE 檢查選單格式，不會改動官方帳號。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import boto3
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    CreateRichMenuAliasRequest,
    MessageAction,
    MessagingApi,
    MessagingApiBlob,
    RichMenuArea,
    RichMenuBounds,
    RichMenuRequest,
    RichMenuSize,
    RichMenuSwitchAction,
    UpdateRichMenuAliasRequest,
    URIAction,
)

IMAGE_DIR = Path(__file__).parent / "rich_menu"
WIDTH, HEIGHT = 2500, 1686
TAB_BAR_HEIGHT = 286
CHAT_BAR_TEXT = "打開選單"


@dataclass(frozen=True)
class Button:
    """一個按鈕：target 是 / 開頭就打開網頁的那個路徑，否則替學生送出這段文字。"""

    label: str
    target: str


@dataclass(frozen=True)
class Tab:
    """一個分頁。key 是圖片檔名；rows 是由上到下每一排的按鈕，同一排平均分寬。"""

    key: str
    label: str
    rows: tuple[tuple[Button, ...], ...]

    @property
    def alias(self) -> str:
        """LINE 上的選單名稱與別名；只有這三個名稱的選單會被這支腳本取代，不動別人建的。"""
        return f"fomoless-tab-{self.key}"


# 第一個分頁是預設選單。還沒做好的功能先連到「即將推出」頁，之後只要換掉 frontend/ 底下那一頁的內容。
TABS = (
    Tab(
        "find",
        "找活動",
        (
            (Button("本週活動", "本週活動"), Button("瀏覽全部活動", "/events/")),
            (
                Button("活動行事曆", "/events/#cal"),
                Button("試試這樣問", "試試這樣問"),
                Button("企業博覽會地圖", "/career-fair/"),
            ),
        ),
    ),
    Tab("host", "辦活動", ((Button("刊登活動", "/submit/"), Button("刊登教學", "/host-guide/")),)),
    Tab(
        "help",
        "幫助與回饋",
        ((Button("常見問題", "/faq/"), Button("回報問題／建議", "/feedback/"), Button("新手教學", "/guide/")),),
    ),
)


def _row_areas(top: int, height: int, actions: list) -> list[RichMenuArea]:
    """把一排平均分給每個動作；用邊界相減，除不盡時也不會留縫或重疊。"""
    edges = [WIDTH * i // len(actions) for i in range(len(actions) + 1)]
    return [
        RichMenuArea(bounds=RichMenuBounds(x=left, y=top, width=right - left, height=height), action=action)
        for left, right, action in zip(edges, edges[1:], actions, strict=False)
    ]


def _button_action(button: Button, frontend_url: str) -> MessageAction | URIAction:
    if button.target.startswith("/"):
        return URIAction(label=button.label, uri=frontend_url + button.target)
    return MessageAction(label=button.label, text=button.target)


def build_menu(tab: Tab, frontend_url: str) -> RichMenuRequest:
    """組出一個分頁的選單：上方是分頁列，下方是按鈕。"""
    switches = [
        RichMenuSwitchAction(label=other.label, rich_menu_alias_id=other.alias, data=f"tab={other.key}")
        for other in TABS
    ]
    areas = _row_areas(0, TAB_BAR_HEIGHT, switches)
    row_height = (HEIGHT - TAB_BAR_HEIGHT) // len(tab.rows)
    for index, row in enumerate(tab.rows):
        actions = [_button_action(button, frontend_url) for button in row]
        areas += _row_areas(TAB_BAR_HEIGHT + index * row_height, row_height, actions)
    return RichMenuRequest(
        size=RichMenuSize(width=WIDTH, height=HEIGHT),
        selected=True,  # 進聊天室時自動展開
        name=tab.alias,
        chat_bar_text=CHAT_BAR_TEXT,
        areas=areas,
    )


def apply(api: MessagingApi, blob: MessagingApiBlob, frontend_url: str) -> None:
    """建立新選單並切換過去，最後刪掉舊的。"""
    names = {tab.alias for tab in TABS}
    old_ids = [menu.rich_menu_id for menu in api.get_rich_menu_list().richmenus if menu.name in names]
    aliases = {alias.rich_menu_alias_id for alias in api.get_rich_menu_alias_list().aliases}

    new_ids = {}
    for tab in TABS:
        menu_id = api.create_rich_menu(build_menu(tab, frontend_url)).rich_menu_id
        image = (IMAGE_DIR / f"{tab.key}.png").read_bytes()
        blob.set_rich_menu_image(menu_id, body=image, _headers={"Content-Type": "image/png"})
        new_ids[tab.alias] = menu_id
        print(f"已建立「{tab.label}」：{menu_id}")

    for alias, menu_id in new_ids.items():
        if alias in aliases:
            api.update_rich_menu_alias(alias, UpdateRichMenuAliasRequest(rich_menu_id=menu_id))
        else:
            api.create_rich_menu_alias(CreateRichMenuAliasRequest(rich_menu_alias_id=alias, rich_menu_id=menu_id))
    api.set_default_rich_menu(new_ids[TABS[0].alias])

    for menu_id in old_ids:
        api.delete_rich_menu(menu_id)
    print(f"完成：預設分頁是「{TABS[0].label}」，刪除 {len(old_ids)} 個舊選單。重新打開聊天室就會看到。")


def main() -> None:
    parser = argparse.ArgumentParser(description="建立 LINE rich menu 並設為預設選單")
    parser.add_argument("stage", choices=["dev", "prod"])
    parser.add_argument("frontend_url", help="部署輸出的 FrontendUrl，例如 https://xxxx.cloudfront.net")
    parser.add_argument("--check", action="store_true", help="只檢查選單格式，不改動官方帳號")
    args = parser.parse_args()
    frontend_url = args.frontend_url.rstrip("/")
    if not frontend_url.startswith("https://"):
        parser.error("frontend_url 要用 https:// 開頭")

    # 不用 webhook 的 get_secret()：它會優先讀環境變數，指定 prod 時可能誤用本機的 dev 金鑰
    name = f"/fomoless/{args.stage}/line-channel-access-token"
    token = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    with ApiClient(Configuration(access_token=token)) as client:
        api = MessagingApi(client)
        for tab in TABS:
            api.validate_rich_menu_object(build_menu(tab, frontend_url))
        print("選單格式檢查通過")
        if not args.check:
            apply(api, MessagingApiBlob(client), frontend_url)


if __name__ == "__main__":
    main()
