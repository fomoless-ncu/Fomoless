# iNCU 活動報名爬蟲

> ⚠️ 暫時措施：計中活動 API 上線後移除。
> cookie 是個人登入身分，不放雲端；爬蟲只在組員自己的電腦排程執行，輸出 JSON 再上傳 S3，後續驗證、寫入資料庫、推播由後端 Lambda 處理。

用自己瀏覽器已登入的 session，從「活動列表」＋「活動詳細資料」抓活動，
欄位依「FomoLess 活動 API 欄位需求（草案）」一、二節的表格（攤平成一層）。

## 準備 cookie（只放自己電腦，不要 commit、不要分享）
瀏覽器登入 → 活動報名頁 → F12 → Network → 點 `activity` 那筆 → Request Headers 的 Cookie 值，
存成同資料夾的 `ncu_cookies.txt`（一行）。

## 跑
```
py -m pip install requests beautifulsoup4
py portal_activity_crawler.py crawl              # (用這個)所有還沒結束的活動 → output/portal_activities_日期.json
py portal_activity_crawler.py crawl -n 5         # 測試：只抓 5 則
py portal_activity_crawler.py samples output/portal_activities_日期.json   # 挑 3 筆範例 → samples/
```

在程式裡用：
```python
from portal_activity_crawler import crawl
activities = crawl()   # list[dict]，所有還沒結束的活動
```

## 輸出欄位
**每個場次一筆**：一個活動有 N 場就輸出 N 筆，活動共用的欄位（名稱、承辦單位、海報…）每筆都會帶；已經結束的場次會濾掉。

| 欄位 | 來源 |
|---|---|
| activity_id, title, organizer, audience, url | 內頁上方 dl |
| session_id, session_name | 場次分頁（例：115A02237），pk = `portal.activity#活動編號#場次編號` |
| contact_email | 固定 null（不存承辦人姓名、個人信箱；raw_fields 也不放） |
| raw_fields | 內頁畫面上顯示的所有「標籤→文字」原樣保留，活動內容在 `raw_fields["活動內容"]` |
| scraped_at | 這筆資料爬下來的時間（UTC） |
| image_url（list） | 列表卡片＋輪播＋內頁內容裡的圖 |
| status | 內頁場次按鈕（已截止…），沒有就用列表卡片標籤 |
| views | 列表卡片「瀏覽次數」 |
| sdgs_tag | 列表卡片「SDGs標籤」 |
| speaker, location, start_at/end_at, registration_start/end, capacity, waitlist_capacity, hour_tags, learning_passport_hours/condition, soft_skill_hours | 內頁場次區塊 |
| registered_count, waitlist_count | 內頁「報名人數：0 / 80」「備取人數：0 / 0」 |
| registration_method/url | 場次有 Portal 報名按鈕（含已截止、額滿）→ `portal`，url 為 null；沒有按鈕但有 Google 表單等連結 → `external`，附 url（先找場次說明，沒有才用活動內容）；兩種都沒有 → `none` |
| register_button | 場次報名按鈕上的原文（例：報名、已截止、取消報名），看不到按鈕就是 null。按鈕依帳號身分顯示（例：限通訊系的活動，其他系學生看不到），所以 `registration_method` 為 `none` 時可以用它追原因 |
| registration_status | 由 status 轉成：開放報名／已截止／已額滿／尚未開始 |
| updated_at, location_code | 網頁上沒有，固定 null |

## 每2天執行
- **每2天上傳請跑完整的 `crawl`**（輸出所有還沒結束的場次），報名人數、額滿狀態、新增場次才會更新；資料庫組用「最後一次被爬到的時間」判斷下架
- `--new-only` 只在測試時使用，會跳過抓過的活動，不要用在每天上傳（`--upload` 不能和 `-n`、`--new-only` 一起用）
- cookie 會過期，過期時程式會停下來提示重新複製，不會產生 JSON、也不會上傳；一筆都沒抓到時也不會輸出空檔案

### cookie 狀態檔：`output/cookie_status.txt`
每次 `crawl` 都會覆寫這個檔案，第一行是：

| 第一行 | 意思 | 要做什麼 |
|---|---|---|
| `沒過期` | 成功登入、抓到列表 | 不用動 |
| `過期` | 被導到登入頁，或找不到 `ncu_cookies.txt` | 重新複製 cookie |
| `無法確認` | 連不上學校網站（斷網、DNS、憑證錯誤） | 等網路恢復再跑一次 |

## 上傳到 S3

跑完完整 `crawl` 後，把 JSON 上傳到 `s3://fomoless-dev-ingest-<帳號ID>/portal/<YYYY-MM-DD>T<HHMM>.json`（爬取開始時間，台灣時間），
PU-5 的 Lambda 會自動寫進 DynamoDB。bucket、權限說明見 [`docs/crawler-upload.md`](../docs/crawler-upload.md)。

### 1. 第一次設定（每台電腦做一次）
```
py -m pip install -r requirements.txt
aws configure --profile fomoless-crawler
```
依序填 Pupu 私下給的 Access Key ID、Secret Access Key，region 填 `ap-east-2`，output 填 `json`。
金鑰會存在 `~/.aws/credentials`（Windows 是 `C:\Users\<你>\.aws\credentials`），**不要放進程式碼、README 或 repo**。

如果之前已經用別的名字設定過 profile，不用重設，用 `--aws-profile 那個名字` 或環境變數 `FOMOLESS_AWS_PROFILE` 指定即可。

### 2. 手動跑一次
```
py -X utf8 portal_activity_crawler.py crawl --upload --bucket fomoless-dev-ingest-<帳號ID>
```
bucket 也可以用環境變數 `FOMOLESS_INGEST_BUCKET` 傳入。

| 參數 | 預設 | 說明 |
|---|---|---|
| `--upload` | 關 | 完整 crawl 後上傳 |
| `--bucket` | 環境變數 `FOMOLESS_INGEST_BUCKET` | 目標 bucket |
| `--aws-profile` | `fomoless-crawler`（或環境變數 `FOMOLESS_AWS_PROFILE`） | `~/.aws/credentials` 裡的 profile |
| `--region` | `ap-east-2` | |
| `--upload-log` | `upload.log` | 上傳結果記錄檔 |

- 上傳失敗會重試 3 次（間隔 5、10、20 秒），最後仍失敗就寫進 `upload.log`，程式以非 0 結束
- 成功時 `upload.log` 會有一行 `上傳成功 ... → s3://.../portal/....json`
- 上傳帳號只能寫入、不能讀取，所以本機看不到 S3 上的檔案；要確認 Lambda 有沒有接到，請 Pupu 看 `aws logs tail /aws/lambda/fomoless-dev-ingest`

### 3. 設定排程

**Windows 工作排程器**（以登入的使用者身分執行，才讀得到 `~/.aws/credentials`）：
```
schtasks /create /tn FomoLessPortal /sc daily /st 08:00 /f /tr "cmd /c cd /d C:\project\Fomoless\crawler && py -X utf8 portal_activity_crawler.py crawl --upload --bucket fomoless-dev-ingest-<帳號ID> >> crawl.log 2>&1"
schtasks /run /tn FomoLessPortal          # 立刻跑一次測試
schtasks /query /tn FomoLessPortal /v /fo list   # 看「上次執行結果」，0 是成功
```
已經有 `FomoLessPortal` 而且在 GUI 勾過「錯過排程後盡快執行」等設定的話，改用 `schtasks /change /tn FomoLessPortal /tr "..."` 只換指令，設定會保留。

**macOS / Linux（cron）**：`crontab -e` 加一行
```
0 8 * * * cd /path/to/Fomoless/crawler && python3 portal_activity_crawler.py crawl --upload --bucket fomoless-dev-ingest-<帳號ID> >> crawl.log 2>&1
```
macOS 也可以用 `launchd`（`~/Library/LaunchAgents/*.plist` 的 `StartCalendarInterval`）；cron 需要在「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」允許 `cron`。

### 跑完要看哪裡
| 檔案 | 內容 |
|---|---|
| `output/cookie_status.txt` | cookie 有沒有過期 |
| `upload.log` | 上傳成功／失敗、重試紀錄 |
| `crawl.log` | 排程的完整輸出（爬了哪些活動、錯誤訊息） |

以上檔案都在 `.gitignore`，不會被 commit。
