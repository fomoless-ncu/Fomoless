# 主辦方投稿（#49）

主辦方貼上文案，AI 先填好表單，主辦方確認後送審，團隊核准後學生才查得到。

```
投稿頁 → AI 預填 → 主辦方確認 → 存草稿 → 送審 → 團隊核准 → 活動表 → LINE、活動頁
```

AI 只負責預填，不會存檔或發布。

投稿頁是 `/host-submission/`；LINE 選單「刊登活動」連的 `/submit/` 會轉過去。

## 只讀文案，不讀海報

2026/12/29 決定拿掉海報辨識和 QR code：海報版面差異大、讀圖要多等十幾秒，而且主辦方發活動時本來就有文案。海報改成選填，只當活動圖片，存草稿時才上傳。

文案交給雲端模型（dev 是 Azure OpenAI）擷取成固定格式的欄位。金鑰只放在 Parameter Store，瀏覽器不會直接呼叫模型。

## 預填規則

| 項目 | 規則 |
| --- | --- |
| 依據 | 模型只抄原文片段。文案裡找不到的片段會丟掉 |
| 日期、時間 | 由程式換算：民國年、沒寫年份取最近的未來日期、檢查星期幾。看不懂就留空 |
| 標籤 | 只能從 `TAG_CATALOG` 選，最多 5 個 |
| 學習護照時數 | 依據裡要同時有類別和數字 |
| 活動說明 | 直接用文案原文 |
| 有提醒的欄位 | 例如星期對不上、活動說明含電話。要主辦方親自確認，「全部確認」不包含這些欄位 |

AI 讀取失敗時（`ai_failed` 是 `true`），主辦方可以再試一次或自己填，文案仍會放進活動說明。

進行中的活動（例如展期三個月的書展）可以投稿：有結束時間就看結束時間過了沒，沒有才看開始時間。

## API

網址同部署輸出 `EventsApiUrl`。錯誤格式是 `{ error: { code, message, fields? } }`。

| 端點 | 內容 | 回傳 |
| --- | --- | --- |
| `POST /submissions/poster-url` | `{ content_type }` | `poster_key`、`url`、`fields`：用 `multipart/form-data` 直接傳到 S3，5 分鐘內有效，上限 10 MB |
| `POST /submissions/prefill` | `{ copy }`，最多 3000 字 | `fields`、`warnings`、`ai_failed` |
| `POST /submissions` | `{ event, submitter_email, poster_key? }` | `submission_id`、`edit_token`、`poster_key` |
| `GET /submissions/{submission_id}` | 標頭 `X-Edit-Token` | 草稿與審核狀態；`poster_url` 是已存海報的網址，10 分鐘內有效；核准後多一個 `event_id`，可以連到活動頁 |
| `PUT /submissions/{submission_id}` | 同建立草稿，加上標頭；草稿和被退回的投稿可以改，改完回到草稿 | 更新後的狀態 |
| `POST /submissions/{submission_id}/submit` | 標頭 `X-Edit-Token` | 送審；重複呼叫沒關係 |

`fields` 的每一欄是 `{ value, evidence }`，`evidence` 是文案裡的原文；沒讀到的欄位不會出現。`warnings` 的每一筆是 `{ field, message }`，不屬於單一欄位時 `field` 是 `null`。

## 審核

用自己的 AWS 帳號執行：

```bash
python scripts/review_submissions.py list
python scripts/review_submissions.py show <submission_id>
python scripts/review_submissions.py approve <submission_id> --version <版本>
python scripts/review_submissions.py reject <submission_id> --version <版本> --reason "時間不完整"
```

被退回的投稿，主辦方可以修改後重新送審，海報沿用。`list` 會標「重新送審」，`show` 會印出上次的退回原因。`--version` 用 `show` 印出的版本，避免核准到沒看過的內容。

預設是 dev，正式環境加 `--stage prod`。目前沒有新投稿提醒，要自己執行 `list`；審核結果也要自己寄信，指令會印出投稿者的 email。

## 資料與安全

- 投稿 API 不用登入，所以沒有活動表的權限。草稿放在另一張表 `fomoless-{stage}-submissions`，核准時才寫進活動表。
- `submitter_email` 不會進活動表，和公開的 `Event.contact_email` 是兩回事。
- 修改權杖存在主辦方的瀏覽器，資料表只存雜湊，弄丟了沒辦法補發。存草稿後會給一條專屬連結（`/host-submission/#draft=編號.權杖`），換裝置時用它打開；拿到連結的人都能修改，所以權杖放在 `#` 後面，不會送到伺服器的存取紀錄，打開後也會從網址列拿掉。
- 送審前可以預覽：活動頁是用 iframe 載入真的 `/events/#preview`；LINE 卡片是仿製的示意圖，字數和標籤上限由 `tests/test_submission_preview.py` 檢查和 `activity_flex.py` 一致。
- 投稿頁會列出這個瀏覽器投過的活動（最多 20 個）和目前狀態，可以自己移除，30 天沒打開就忘掉。打開沒看過的專屬連結會先詢問，避免有人傳自己的投稿連結騙主辦方填資料。
- 還沒存的內容暫存在主辦方的瀏覽器，存草稿、重新投稿或 7 天後清掉；選好還沒存的海報不會暫存。
- 草稿 30 天沒更新就刪除，審核完 90 天後刪除。
- 存草稿時會重新編碼海報，審核後不能再換圖，也去掉拍攝地點等資訊。長邊縮到 1024 px，LINE 卡片才能顯示。
- 文案送進模型前會遮蔽電話和 email。海報不會送給模型。
- 每天的預填、上傳、建立草稿、儲存海報各最多 200 次，同一個 IP 各最多 40 次。

## 還沒定案

- 由誰審核，要不要做審核網頁
- 主辦方身分驗證（目前靠審核把關）
- 新投稿提醒、自動寄審核結果
- 用真實文案評估預填準確率
