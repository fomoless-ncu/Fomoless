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
| `subscription/` | 我的標籤（訂閱標籤） | #23 FE-1 | 用 LINE 登入後存進帳號（#136）；本機預覽或沒登入時存在瀏覽器 localStorage；右上角可切換深色／淺色（預設跟手機系統） |
| `events/` | 找活動、搜尋、行事曆、活動詳細頁（照 Figma 學生端） | — | 部署後讀活動 API；本機讀假資料 |
| `review/` | 團隊審核投稿：要用 LINE 登入，而且在審核名單裡 | #115 LB-15 | 部署後呼叫審核 API；本機沒有登入，不能審核 |
| `host-submission/` | 主辦方投稿表單（貼文案 → AI 預填 → 檢查 → 存草稿 → 送出審核；海報選填，只當活動圖片） | #49 LB-7 | 部署後呼叫投稿 API（[docs/host-submission.md](../docs/host-submission.md)）；本機用假資料，不會送出；電腦寬版、手機直立 |
| `submit/` | 轉到 `host-submission/`；LINE rich menu「刊登活動」連的是這個網址 | #49 LB-7 | — |
| `host-guide/`、`career-fair/`、`faq/`、`feedback/`、`guide/` | 「即將推出」預留頁，給 LINE rich menu 的按鈕連（見 `docs/rich-menu.md`） | — | 功能做好後直接換掉 `index.html`，網址不變 |

### `events/` 活動頁

- 一個頁面、用網址 `#` 後面切換：`#list` 找活動、`#search` 搜尋、`#cal` 行事曆、`#event/{event_id}` 活動詳細頁。LINE 卡片要連到某場活動時用 `…/events/#event/{event_id}`
- `#preview` 只給投稿頁的 iframe 用：還沒發布的活動由投稿頁用 `postMessage` 傳進來，用同一個 `viewEvent()` 顯示
- 資料全部在 `app.js` 最上面「資料」那一段拿：有 `/config.js` 就呼叫 `GET /events?period=upcoming` 和 `GET /events/{event_id}`，沒有就讀 `sample-events.js`
- API 一筆是一個場次，頁面把**同一天、同一活動**（`source`＋`activity_id`）的場次合併成一筆，數量也算合併後的；詳細頁的「當天時段」可以切換場次。不同天的場次不合併
- 行事曆至少可以翻到下個月，但只有接下來 30 天的資料
- `sample-events.js` 是自動產生的假資料（格式跟 API 一樣，含 `registration_state`），不要手動改。改了 `shared/sample_events.json` 後跑 `python scripts/build_frontend_sample.py`，`tests/test_frontend_events.py` 會檢查有沒有同步
- 標籤「有顏色＝已訂閱」：讀 `subscription/` 存在瀏覽器的訂閱（同一個網域共用 localStorage），標籤分區共用 `subscription/tags.js`
- 「加入 Google 日曆」的網址規則跟 LINE 卡片一樣（`backend/webhook/activity_flex.py` 的 `google_calendar_url`）
- 模擬日期：按左下角的「測試」選日期（只有 dev 會出現，手機的 LIFF 不能改網址時用），或在網址加 `?now=2026-09-30`（例如 `https://liff.line.me/{liffId}?now=2026-09-30`），頁面和 API 都會把那天當作今天。只有 dev 有效，prod 和不存在的日期會忽略。只換「現在時間」，報名狀態和人數仍是爬蟲最後一次抓到的資料，所以模擬過去的日期時，有些活動還是會顯示「已截止」或「已額滿」

## 本機預覽

直接用瀏覽器打開 `frontend/subscription/index.html`、`frontend/events/index.html` 或 `frontend/host-submission/index.html` 就可以（雙擊檔案）。

## 部署（S3＋CloudFront）

合併到 `develop` 後，CI 會在 `sam deploy` 之後自動把 `frontend/` 同步到 S3（`.md` 不上傳），並清 CloudFront 快取，**不用手動上傳**。

- 網址：部署輸出 `FrontendUrl`（dev、prod 各一個），每個資料夾就是一頁，例如 `https://xxxx.cloudfront.net/subscription/`
- LIFF 的 Endpoint URL 填 `FrontendUrl` 的根目錄，例如 `https://xxxx.cloudfront.net/`。只填某一頁的話，其他頁不能用 LINE 登入
- LIFF 的 Scopes 要勾 `openid`、`profile`，而且 LINE Login 和 Messaging API 兩個 channel 要在同一個 Provider，兩邊的 userId 才會一樣
- 打開 `https://liff.line.me/{liffId}` 會先到根目錄的 `index.html`，再轉到活動頁；要指定頁面就用 `https://liff.line.me/{liffId}/subscription/`
- 需要登入的頁面載入 `/config.js` 和 `line.js`，用法寫在 `line.js` 開頭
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
| `period` | `this_week`（接下來 7 天）、`next_week`（下週一到週日）、`upcoming`（接下來 30 天）；都包含期間內還在進行的活動，排在最後 | `this_week` |
| `tags` | 逗號分隔，值同 `tags.js`，例如 `餐點,職涯成長:講座`；不在 `TAG_CATALOG` 的會被略過。`職涯成長:講座` 這種連區塊的值目前只比對 `講座`（區塊規則見 #27） | 不限 |
| `tag_match` | `any`（符合任一個）、`all`（全部符合） | `any` |
| `open` | `1`：只要現在可以報名的 | 不限 |
| `new` | `1`：只要 7 天內新上架的 | 不限 |
| `now` | **只有 dev 有效**：`2026-09-30` 把「現在時間」當成那天 00:00（台灣時間），期末也能模擬學期中；`GET /events/{event_id}` 也接受。prod 會忽略 | 真實時間 |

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
| `cancelled` | 活動已取消，只有 `GET /events/{event_id}` 會出現，列表不會列 | 已取消，不顯示報名和日曆按鈕 |

海報用 `poster_key`（例如 `posters/0123456789abcdef.webp`），圖片網址是網頁自己的網域加上 `/poster_key`，由同一個 CloudFront 提供；沒有海報時沒有這個欄位。`image_urls` 是 Portal 的網址，要登入 iNCU 才看得到，不要拿來顯示。本機開發沒有 `/posters/`，所以看不到海報。

原始數字（`capacity`、`registered_count`、`waitlist_capacity`、`waitlist_count`）照樣保留，可以顯示「32/50 人」。

`waitlist` 時要同時讓學生知道「已額滿」和「可以候補」，例如：

```
[可候補]  正取 50/50 人・候補 3/10 人      按鈕：去候補（registration_url）
```

- 人數有值才顯示：正取用 `registered_count`/`capacity`，候補用 `waitlist_count`/`waitlist_capacity`
- 按鈕：`open` 顯示「去報名」、`waitlist` 顯示「去候補」；`full`、`closed`、`not_started` 不顯示報名按鈕

查詢規則和 LINE Bot 的「本週活動」共用 `backend/webhook/search.py`，兩邊結果一致。
