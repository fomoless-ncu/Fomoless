# LINE rich menu（選單）

聊天室下方的選單，分三個分頁。設定都在 `scripts/setup_rich_menu.py` 的 `TABS`，圖片在 `scripts/rich_menu/`。

| 分頁 | 按鈕 | 按下去 |
| --- | --- | --- |
| 找活動（預設） | 本週活動 | 送出「本週活動」，回活動卡片 |
| | 瀏覽全部活動 | 打開 `/events/` |
| | 活動行事曆 | 打開 `/events/#cal` |
| | 試試這樣問 | 送出「試試這樣問」，回提示問句 |
| | 企業博覽會地圖 | `/career-fair/`（預留頁） |
| 辦活動 | 刊登活動 | `/submit/`（預留頁，等主辦方投稿頁上線） |
| | 刊登教學 | `/host-guide/`（預留頁） |
| 幫助與回饋 | 常見問題 | `/faq/`（預留頁） |
| | 回報問題／建議 | `/feedback/`（預留頁） |
| | 新手教學 | `/guide/`（預留頁） |

- 每個分頁是一個 rich menu＋一張圖，用 LINE 的 `richmenuswitch` 動作互相切換，切換不需要後端處理。
- 打開鍵盤時選單會收起來，所以每則回覆下方另外附快速回覆（`backend/webhook/app.py` 的 `QUICK_REPLY_TEXTS`）。
- 會送出文字的按鈕都要對應固定問句或固定回覆，不經過 AI；`tests/test_lambda_local.py` 會檢查。

## 套用到官方帳號

這一步會直接改變所有好友看到的選單，CI 不會自動執行。要等程式合併、部署完，預留頁和「試試這樣問」才有作用。

1. 登入有權限讀 `/fomoless/{stage}/line-channel-access-token` 的 AWS 帳號
2. 先檢查格式，不會改動官方帳號：`python scripts/setup_rich_menu.py dev <FrontendUrl> --check`
3. 正式套用：`python scripts/setup_rich_menu.py dev <FrontendUrl>`
4. 用手機重新打開聊天室，三個分頁和每個按鈕都按一次（電腦版 LINE 看不到選單）

`FrontendUrl` 是部署輸出，CI 的部署 log 也會印出來。可以重複執行，舊選單會在新選單生效後刪除；腳本只會取代名稱是 `fomoless-tab-*` 的三個選單，不動其他選單。

中途失敗就再跑一次。如果是切換到一半失敗，重跑前新舊分頁會暫時混用，但每個按鈕都還能按。

## 換圖

目前是暫用圖。視覺稿的規格：

- 每個分頁一張，共三張：`find.png`、`host.png`、`help.png`
- 2500×1686 px、PNG、每張 1 MB 以內
- 上方 286 px 是分頁列，平均分三格；三張圖的位置要一樣，只差亮哪一個
- 按鈕位置：找活動上排 2 格、下排 3 格（每排高 700 px）；辦活動左右 2 格；幫助與回饋左右 3 格

換掉檔案、測試通過後，再套用一次。要改按鈕的數量或排法時，`TABS` 要一起改。

## 預留頁做好之後

直接換掉 `frontend/<頁面>/index.html`，不用重新套用選單。
