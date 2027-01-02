# LINE rich menu（選單）

聊天室下方的選單，分三個分頁。設定都在 `scripts/setup_rich_menu.py` 的 `TABS`，圖片在 `scripts/rich_menu/`。

| 分頁 | 按鈕 | 按下去 |
| --- | --- | --- |
| 找活動（預設） | 本週活動 | 送出「本週活動」，回活動卡片 |
| | 瀏覽全部活動 | 打開 `/events/` |
| | 活動行事曆 | 打開 `/events/#cal` |
| | 試試這樣問 | 送出「試試這樣問」，回提示問句 |
| | 企業博覽會地圖 | `/career-fair/`（預留頁） |
| 辦活動 | 刊登活動 | `/submit/`，會轉到投稿頁 `/host-submission/` |
| | 刊登教學 | `/host-guide/`（預留頁） |
| 幫助與回饋 | 常見問題 | `/faq/`（預留頁） |
| | 回報問題／建議 | `/feedback/`（預留頁） |
| | 新手教學 | `/guide/`（預留頁） |

- 每個分頁是一個 rich menu＋一張圖，用 LINE 的 `richmenuswitch` 動作互相切換，切換不需要後端處理。
- 打開鍵盤時選單會收起來，所以每則回覆下方另外附快速回覆（`backend/webhook/app.py` 的 `QUICK_REPLY_TEXTS`）。
- 會送出文字的按鈕都要對應固定問句或固定回覆，不經過 AI；`tests/test_lambda_local.py` 會檢查。

## 套用到官方帳號

這一步會直接改變所有好友看到的選單，所以部署時不會自動執行，要有人手動按。先等程式合併、部署完，預留頁和「試試這樣問」才有作用。

1. 打開 GitHub 的 [Actions → Rich menu](https://github.com/fomoless-ncu/Fomoless/actions/workflows/rich-menu.yml)，按 **Run workflow**
2. 分支選 `develop`（更新 dev）或 `main`（更新 prod），再按綠色的 **Run workflow**。只想檢查格式時，勾選「只檢查格式，不更新選單」
3. 跑完後用手機重新打開聊天室，三個分頁和每個按鈕都按一次（電腦版 LINE 看不到選單）

也可以在自己的電腦執行，要先登入有權限讀 `/fomoless/{stage}/line-channel-access-token` 的 AWS 帳號；加 `--check` 只檢查格式：

```bash
python scripts/setup_rich_menu.py dev <FrontendUrl> --check
python scripts/setup_rich_menu.py dev <FrontendUrl>
```

`FrontendUrl` 是部署輸出，CI 的部署 log 也會印出來。可以重複執行，舊選單會在新選單生效後刪除；腳本只會取代名稱是 `fomoless-tab-*` 的三個選單，不動其他選單。

中途失敗就再跑一次。如果是切換到一半失敗，重跑前新舊分頁會暫時混用，但每個按鈕都還能按。

## 看點擊次數

`python scripts/rich_menu_stats.py prod --days 28` 會列出每個分頁、每個按鈕的點擊次數和人數。只看得到目前這一版選單；點擊的人少於 20 人時，LINE 不提供數字。

## 換圖

三張圖都從 `scripts/rich_menu/source.html` 匯出，不要直接改 PNG。改完原稿後，用 Chrome 匯出（電腦要先裝 Noto Sans TC 字體，`<repo>` 換成 repo 的絕對路徑，每個分頁各跑一次）：

```bash
chrome --headless=new --hide-scrollbars --force-device-scale-factor=1 --window-size=2500,1686 \
  --screenshot=<repo>/scripts/rich_menu/find.png "file:///<repo>/scripts/rich_menu/source.html#find"
```

規格：

- 每個分頁一張，共三張：`find.png`、`host.png`、`help.png`
- 2500×1686 px、PNG、每張 1 MB 以內
- 上方 286 px 是分頁列，平均分三格；三張圖的位置要一樣，只差亮哪一個
- 按鈕位置：找活動上排 2 格、下排 3 格（每排高 700 px）；辦活動左右 2 格；幫助與回饋左右 3 格

換掉檔案、測試通過後，再套用一次。要改按鈕的數量或排法時，`TABS` 要一起改；改按鈕文字時，`source.html` 也要改。

## 預留頁做好之後

直接換掉 `frontend/<頁面>/index.html`，不用重新套用選單。

## 配色

選單和活動卡片（`backend/webhook/activity_flex.py`）用同一組顏色，改的時候兩邊一起改。活動網頁目前還是黑白灰，沒有套用。

| 用途 | 顏色 |
| --- | --- |
| 深藍：主按鈕、目前分頁、日期 | `#1B2D4F` |
| 米白：選單底、日期封面、標籤底 | `#EBE0CC` |
| 暖白：卡片底、選單按鈕底 | `#FFFDF9` |
| 框線（只有選單） | `#DCCEB5` |
| 文字／次要文字 | `#1B2438`／`#696A70` |

- 綠色 `#3E6A36` 只用在「開放報名」。
- 標籤一律米白底，前面的小圓點沿用活動網頁五大區的顏色。
- 活動沒有海報，或海報是 LINE 不支援的 WebP 時，用米白底的日期封面。
- LINE 規定卡片圖片最大 1024×1024 px、10 MB；爬蟲目前沒有縮圖，超過時可能顯示不出來，會看到米白底色。
