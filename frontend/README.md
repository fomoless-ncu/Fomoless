# frontend/

學生端 LIFF 頁面（在 LINE 裡開啟）。

## 框架

目前用**純 HTML／CSS／JavaScript**，不需要 Node 或建置工具：

- LIFF SDK 本身就是一支 `<script>`，不需要框架也能用
- 頁面少（訂閱標籤、活動詳情、找活動），先不用 React／Vue
- 打包後就是靜態檔案，可以直接放 S3＋CloudFront（跟後端同一套 AWS）
- 組員不用裝 Node 也能改、能看

之後頁面變多、要共用元件時，再改用 Vite（可以直接沿用現在的 HTML/JS）。

## 頁面

| 資料夾 | 頁面 | issue | 狀態 |
| --- | --- | --- | --- |
| `subscription/` | 我的標籤（訂閱標籤） | #23 FE-1 | 假資料，存在瀏覽器 localStorage；右上角可切換深色／淺色（預設跟手機系統） |
| `host-submission/` | 主辦方投稿表單（貼文案／傳海報 → AI 預填 → 檢查 → 存草稿） | #49 LB-7 | 假資料，AI 預填是寫死的範例，不連 API；電腦寬版、手機直立 |

## 本機預覽

直接用瀏覽器打開 `frontend/subscription/index.html`、`frontend/host-submission/index.html` 就可以（雙擊檔案）。

## 部署（S3＋CloudFront）

合併到 `develop` 後，CI 會在 `sam deploy` 之後自動把 `frontend/` 同步到 S3（`.md` 不上傳），並清 CloudFront 快取，**不用手動上傳**。

- 網址：部署輸出 `FrontendUrl`（dev、prod 各一個），每個資料夾就是一頁，例如 `https://xxxx.cloudfront.net/subscription/`
- LIFF 的 Endpoint URL 填 `FrontendUrl` 加上頁面路徑
- 每個環境的設定由 CI 產生在網站根目錄 `/config.js`，頁面用 `<script src="/config.js"></script>` 載入後讀：

  ```js
  const { apiBase, liffId, stage } = window.FOMOLESS_CONFIG;
  ```

  `liffId` 來自 GitHub → Settings → Environments → `development`／`production` 的變數 `LIFF_ID`（不是密碼，可以公開）
- 本機預覽沒有 `/config.js`，程式要準備預設值（例如沒有 `FOMOLESS_CONFIG` 就讀假資料）

## 標籤清單

`subscription/tags.js` 的分區照 #26 定案和 `shared/models.py` 的 `TAG_CATALOG`。
改標籤時兩邊都要改，`tests/test_frontend_tags.py` 會檢查兩邊一致。

訂閱存的值：

- 一般標籤存名稱，例如 `餐點`、`AI／科技`
- 兩區都有的活動形式（講座、工作坊、競賽）要連區塊一起存，例如 `職涯成長:講座`、`娛樂與其他:講座`
- 只在一區出現的活動形式（說明會、參訪、展演、成果發表、電影）直接存名稱，例如 `說明會`（後端比對規則見 #27）

## 活動 API（唯讀）

網址在部署輸出 `EventsApiUrl`（dev、prod 各一個），活動資料公開，不用登入。只回傳已發布的場次。

| 端點 | 說明 |
| --- | --- |
| `GET /events` | 活動列表，依開始時間排序。列表不含 `description` |
| `GET /events/{event_id}` | 單一場次詳情；找不到或未發布回 404 |

`GET /events` 參數（都可省略）：

| 參數 | 值 | 預設 |
| --- | --- | --- |
| `period` | `this_week`（接下來 7 天）、`next_week`（下週一到週日）、`upcoming`（接下來 30 天） | `this_week` |
| `tags` | 逗號分隔，值同 `tags.js`，例如 `餐點,職涯成長:講座`；不在 `TAG_CATALOG` 的會被略過。`職涯成長:講座` 這種連區塊的值目前只比對 `講座`（區塊規則見 #27） | 不限 |
| `tag_match` | `any`（符合任一個）、`all`（全部符合） | `any` |
| `open` | `1`：只要現在可以報名的 | 不限 |
| `new` | `1`：只要 7 天內新上架的 | 不限 |

```js
const res = await fetch(`${API_BASE}/events?period=upcoming&tags=${encodeURIComponent("餐點,講座")}&open=1`);
const { count, events } = await res.json();   // 錯誤時是 { error: { code, message } }
```

每個場次都有後端算好的 `registration_state`，**前端直接拿來顯示，不要自己用人數判斷**（規則和 LINE 卡片一致）：

| 值 | 意思 | 建議顯示 |
| --- | --- | --- |
| `open` | 現在可以報名 | 去報名（`registration_method` 是 `none` 時顯示「免報名」） |
| `waitlist` | 額滿，但還能候補 | 可候補 |
| `full` | 額滿，沒有候補 | 已額滿 |
| `not_started` | 還沒開放報名 | 尚未開放 |
| `closed` | 報名已截止 | 已截止 |
| `unknown` | 資料不足 | 不顯示標記 |

原始數字（`capacity`、`registered_count`、`waitlist_capacity`、`waitlist_count`）照樣保留，可以顯示「32/50 人」。

`waitlist` 時要同時讓學生知道「已額滿」和「可以候補」，例如：

```
[可候補]  正取 50/50 人・候補 3/10 人      按鈕：去候補（registration_url）
```

- 人數有值才顯示：正取用 `registered_count`/`capacity`，候補用 `waitlist_count`/`waitlist_capacity`
- 按鈕：`open` 顯示「去報名」、`waitlist` 顯示「去候補」；`full`、`closed`、`not_started` 不顯示報名按鈕

查詢規則和 LINE Bot 的「本週活動」共用 `backend/webhook/search.py`，兩邊結果一致。
