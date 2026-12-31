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
| `POST /submissions` | `{ event, sessions?, submitter_email, poster_key? }` | `submission_id`、`edit_token`、`poster_key`、`sessions` |
| `GET /submissions/{submission_id}` | 標頭 `X-Edit-Token` | 草稿與審核狀態；`poster_url` 是已存海報的網址，10 分鐘內有效；發布過的多一個 `event_id`，可以連到活動頁；`cancel` 是 `true` 代表正在申請取消 |
| `PUT /submissions/{submission_id}` | 同建立草稿，加上標頭；草稿、被退回和已發布的投稿可以改，改完回到草稿 | 更新後的狀態 |
| `POST /submissions/{submission_id}/submit` | 標頭 `X-Edit-Token` | 送審；重複呼叫沒關係 |
| `POST /submissions/{submission_id}/cancel` | 標頭 `X-Edit-Token` | 申請取消已發布的活動；重複呼叫沒關係 |

`fields` 的每一欄是 `{ value, evidence }`，`evidence` 是文案裡的原文；沒讀到的欄位不會出現。`warnings` 的每一筆是 `{ field, message }`，不屬於單一欄位時 `field` 是 `null`。

## 審核

打開 `/review/`（例如 `https://liff.line.me/{liffId}/review/`），用 LINE 登入後可以看到待審核的投稿、海報，核准或退回並填原因。手機也能用，不需要 AWS 帳號。

誰能審核由名單決定，放在 Parameter Store 的 `/fomoless/{stage}/reviewers`（SecureString），一行一個人：

```text
U1234567890abcdef1234567890abcdef 噗噗
Uabcdef1234567890abcdef1234567890 Gabe
```

- 前面是 LINE userId，後面是名字，審核紀錄（`reviewed_by`）會記這個名字。
- 不知道自己的 userId：先打開審核頁登入，畫面會顯示一串代碼，交給有 AWS 權限的人加進名單。
- 改名單馬上生效，不用重新部署。沒有設定名單時，誰都不能審核。

被退回的投稿，主辦方可以修改後重新送審，海報沿用，審核頁會顯示上次的退回原因。看完之後主辦方又重新送審，會請你重看一次，避免核准到沒看過的內容。

### 多個場次

一份投稿可以有好幾場，最多 20 場。`event` 是第一場，`sessions` 是其他場次，每一場只有 `event_id`、`start_at`、`end_at`、`location`，其他欄位都跟第一場一樣；沒填地點也跟第一場一樣。

- 核准後各存一筆活動，共用 `activity_id`，LINE 和活動頁會合併顯示。
- `event_id` 由後端產生，更新時要帶回來，改時間後網址才不會變。
- 發布後拿掉的場次，核准後會標示已取消；已經辦完的場次不會。

### 修改和取消已發布的活動

主辦方打開投稿頁，按「修改內容」或「申請取消這個活動」，一樣要送審：

- **修改**：核准後更新原本的活動，網址不變，也不會又算成新上架。審核頁會列出改了哪些欄位和原本的內容。
- **取消**：核准後活動從列表消失，LINE 也查不到；從舊連結打開會看到「已取消」。取消後不能復原。
- 核准前和退回後，學生看到的都是原本的內容。
- 審核中不能再改，也不能改成申請取消，要等審核結果。

### 通知

- **新投稿**：會通知 SNS 主題（部署輸出 `ReviewTopicArn`）的訂閱者。每個審核者在 AWS Console → SNS → 這個主題 → Create subscription → Email 加一次，再點確認信。
- **審核結果**：從審核網頁核准或退回後，自動寄信給主辦方，附活動頁連結或退回原因。退回信不放活動標題，垃圾投稿可以勾選不寄信：投稿者填的 email 沒有驗證過，可能是別人的。寄信失敗不影響審核結果，審核頁會請你自己寄。用指令審核的不會自動寄。
- **開啟寄信**：先在 SES（`ap-east-2`）驗證寄件的 email 或網域，並申請離開 sandbox（不然只能寄給驗證過的信箱），再把 `SubmissionEmailSender=<寄件者>` 加進 `samconfig.toml` 的 `parameter_overrides`。沒設定就不寄。

網頁打不開時，可以用自己的 AWS 帳號執行（預設 dev，正式環境加 `--stage prod`）：

```bash
python scripts/review_submissions.py list
python scripts/review_submissions.py show <submission_id>
python scripts/review_submissions.py approve <submission_id> --version <版本>
python scripts/review_submissions.py reject <submission_id> --version <版本> --reason "時間不完整"
```

## 資料與安全

- 投稿 API 不用登入，所以沒有活動表的權限。草稿放在另一張表 `fomoless-{stage}-submissions`，核准時才寫進活動表。能發布活動的是另一個函式（審核 API），要登入而且在名單裡。
- `submitter_email` 不會進活動表，和公開的 `Event.contact_email` 是兩回事。
- 修改權杖存在主辦方的瀏覽器，資料表只存雜湊，弄丟了沒辦法補發。存草稿後會給一條專屬連結（`/host-submission/#draft=編號.權杖`），換裝置時用它打開；拿到連結的人都能修改，所以權杖放在 `#` 後面，不會送到伺服器的存取紀錄，打開後也會從網址列拿掉。
- 送審前可以預覽：活動頁是用 iframe 載入真的 `/events/#preview`；LINE 卡片是仿製的示意圖，字數和標籤上限由 `tests/test_submission_preview.py` 檢查和 `activity_flex.py` 一致。
- 投稿頁會列出這個瀏覽器投過的活動（最多 20 個）和目前狀態，可以自己移除，30 天沒打開就忘掉。打開沒看過的專屬連結會先詢問，避免有人傳自己的投稿連結騙主辦方填資料。
- 還沒存的內容暫存在主辦方的瀏覽器，存草稿、重新投稿或 7 天後清掉；選好還沒存的海報不會暫存。
- 草稿 30 天沒更新就刪除，審核完 90 天後刪除；已發布的從活動結束開始算，活動前才都能修改。
- 存草稿時會重新編碼海報，審核後不能再換圖，也去掉拍攝地點等資訊。長邊縮到 1024 px，LINE 卡片才能顯示。
- 文案送進模型前會遮蔽電話和 email。海報不會送給模型。
- 每天的預填、上傳、建立草稿、儲存海報各最多 200 次，同一個 IP 各最多 40 次。

## 已決定

- **由誰審核**：審核名單裡的團隊成員，用審核網頁。
- **主辦方身分驗證**：不做，主辦方不用登入，由審核把關。登入會讓只辦一次活動的社團多一道門檻，而且 LINE 帳號也證明不了他代表哪個單位。

## 還沒定案

- 用真實文案評估預填準確率
