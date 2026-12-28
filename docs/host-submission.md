# 主辦方投稿（#49）

主辦方貼文案或上傳海報，AI 先填好表單，主辦方確認後送審，團隊核准後學生才查得到。

```
投稿頁 → AI 預填 → 主辦方確認 → 存草稿 → 送審 → 團隊核准 → 活動表 → LINE、活動頁
```

AI 只負責預填，不會存檔或發布。

## 海報怎麼讀

Lambda 不自己做 OCR。投稿 API 把海報縮圖後交給雲端模型（dev 是 Azure OpenAI），模型直接讀圖並回傳固定格式的欄位。
金鑰只放在 Parameter Store，瀏覽器不會直接呼叫 Azure。

QR code 不交給 LLM，由 `zxing-cpp` 在 Lambda 裡解碼，因為 LLM 會猜錯網址。

第二階段可以先用 Azure AI Document Intelligence 取得海報文字，再比對模型的依據。現在海報沒有文字可以比對，只能靠主辦方確認。

## 預填規則

| 項目 | 規則 |
| --- | --- |
| 依據 | 模型只抄原文片段。文案裡找不到的片段會丟掉 |
| 日期、時間 | 由程式換算：民國年、沒寫年份取最近的未來日期、檢查星期幾。看不懂就留空 |
| 文案和海報相同 | 合併，標示兩個來源 |
| 文案和海報不同 | 並列，預設選文案，主辦方要親自確認；「全部確認」不包含這些欄位 |
| 標籤 | 只能從 `TAG_CATALOG` 選，兩邊取聯集 |
| 學習護照時數 | 依據裡要同時有類別和數字 |
| 活動說明 | 直接用文案原文 |

其中一個來源失敗時，仍用另一個來源預填。兩個都失敗時，主辦方可以自己填。

## API

網址同部署輸出 `EventsApiUrl`。錯誤格式是 `{ error: { code, message, fields? } }`。

| 端點 | 內容 | 回傳 |
| --- | --- | --- |
| `POST /submissions/poster-url` | `{ content_type }` | `poster_key`、`url`、`fields`：用 `multipart/form-data` 直接傳到 S3，5 分鐘內有效，上限 10 MB |
| `POST /submissions/prefill` | `{ copy?, poster_key? }`，至少一個 | `fields`、`missing_fields`、`conflicts`、`warnings` |
| `POST /submissions` | `{ event, submitter_email, poster_key? }` | `submission_id`、`edit_token`、`poster_key` |
| `GET /submissions/{submission_id}` | 標頭 `X-Edit-Token` | 草稿與審核狀態 |
| `PUT /submissions/{submission_id}` | 同建立草稿，加上標頭 | 更新後的狀態 |
| `POST /submissions/{submission_id}/submit` | 標頭 `X-Edit-Token` | 送審；重複呼叫沒關係 |

`fields` 的每一欄是 `{ value, src, evidence }`，或來源不一致時的 `{ conflict: [{ value, src, evidence }] }`。

## 審核

用自己的 AWS 帳號執行：

```bash
python scripts/review_submissions.py list
python scripts/review_submissions.py show <submission_id>
python scripts/review_submissions.py approve <submission_id>
python scripts/review_submissions.py reject <submission_id> --reason "時間不完整"
```

預設是 dev，正式環境加 `--stage prod`。目前沒有新投稿提醒，要自己執行 `list`；審核結果也要自己寄信，指令會印出投稿者的 email。

## 資料與安全

- 投稿 API 不用登入，所以沒有活動表的權限。草稿放在另一張表 `fomoless-{stage}-submissions`，核准時才寫進活動表。
- `submitter_email` 不會進活動表，和公開的 `Event.contact_email` 是兩回事。
- 修改權杖存在主辦方的瀏覽器，資料表只存雜湊。清掉瀏覽器資料就不能再改，要重新投稿。
- 草稿 30 天沒更新就刪除，審核完 90 天後刪除。
- 存草稿時會重新編碼海報，審核後不能再換圖，也去掉拍攝地點等資訊。
- 文案送進模型前會遮蔽電話和 email。海報圖片無法先遮蔽，會原樣送出。
- 每天的預填、上傳、建立草稿、儲存海報各最多 200 次，同一個 IP 各最多 40 次。

## 還沒定案

- 由誰審核，要不要做審核網頁
- 主辦方身分驗證（目前靠審核把關）
- 新投稿提醒、自動寄審核結果
- 活動頁顯示海報：爬蟲和投稿的海報都已存在 S3，但還沒有公開網址
- 用 Portal 海報評估預填準確率
