# 爬蟲 JSON 自動匯入：Lambda、DLQ 與告警

###### tags: `FomoLess` `S3` `Lambda` `CloudWatch`

爬蟲把 JSON 上傳到 S3 的 `portal/` 後，會自動完成轉換、規則與 LLM 補標，再寫進 DynamoDB，不必再手動跑 `import_portal`。執行時間取決於需要補標的活動數量。上傳端的設定見 [crawler-upload.md](crawler-upload.md)。

```
組員電腦（爬蟲）──PutObject portal/*.json──▶ S3 fomoless-{stage}-ingest-<帳號ID>
                                              │ ObjectCreated（只限 portal/*.json）
                                              ▼
                              Lambda fomoless-{stage}-ingest（backend/ingest/app.py）
                                from_portal_crawler() → 遮蔽個資 → upsert_events()
                                              │                         │ 重試 2 次仍失敗
                                              ▼                         ▼
                                 DynamoDB fomoless-{stage}-events   SQS fomoless-{stage}-ingest-dlq
                                                                        │
                                              CloudWatch 告警 ──▶ SNS fomoless-{stage}-alarms ──▶ Email
```

## 處理規則

<!--
維護註解：此表同時描述資料轉換、可回退的補標失敗，以及會觸發整批重試的儲存／檔案失敗。
修改行為時需對照 backend/ingest/app.py 與 shared/import_portal.py。
LLM 失敗不等於整份 S3 檔案失敗；不要把補標的安全回退描述成一定會進 DLQ。
-->

| 狀況 | 結果 |
| --- | --- |
| 單筆轉換失敗（缺欄位、格式錯誤） | 記 warning（只記第幾筆和 pk），跳過，其他筆照常寫入 |
| 同一個 `event_id` 出現多次 | 以後出現的為準 |
| 活動已存在、內容沒變且已有補標快取 | 不呼叫 LLM、不寫入（比對補標前的 `llm_tagging_hash`） |
| 舊資料只有規則結果、尚無補標快取 | 補跑一次並儲存快取；即使 LLM 沒新增標籤也會記錄 |
| LLM 失敗、逾時或補標時間預算不足 | 僅使用規則標籤，其他活動繼續匯入；不快取失敗，下次匯入可重試 |
| 活動已存在、內容有變 | 更新，保留原本的 `created_at` |
| 整份檔案失敗：讀不到、JSON 壞掉、DynamoDB 錯誤、**每一筆都轉換失敗** | Lambda 丟出例外 → 自動重試 2 次 → 送進 DLQ → 寄告警信 |
| `posters/` 或其他路徑、非 `.json` | 不會觸發 |

「每一筆都轉換失敗」多半代表爬蟲輸出格式改了，所以當作整份失敗，讓告警通知。

log 每份檔案印一行，例如：

```
匯入完成 portal/2026-12-01.json：共 120 筆，成功 118、跳過 2；新增 5、更新 3、沒變 110
```

log 不記活動內文（原始 JSON 還沒遮蔽個資）。

## 告警

| 告警 | 條件 | 建立在 | 收到信時要做什麼 |
| --- | --- | --- | --- |
| `fomoless-{stage}-ingest-failed` | DLQ 有訊息 | dev、prod | 見下方「處理 DLQ」 |
| `fomoless-{stage}-ingest-stale` | 連續 **60 小時**沒有任何上傳 | 有設定 `CrawlerUploaders` 的環境（目前只有 dev） | 找負責爬蟲的組員確認排程（爬蟲每兩天跑一次，多留 12 小時緩衝） |

- 兩個告警恢復正常時也會寄一封 OK 信。
- prod 目前沒有爬蟲上傳，建了 stale 告警會一直響，所以 prod 不建；之後在 `samconfig.toml` 替 prod 加上 `CrawlerUploaders`，就會自動建立。
- 剛部署、還沒有任何上傳時，60 小時後 stale 告警就會響，這是正常的。

### 訂閱告警信（每個環境做一次）

repo 是公開的，**信箱不寫進 `template.yaml` 或 `samconfig.toml`**，部署後用 CLI 手動訂閱。訂閱建在 topic 上，之後重新部署不會被刪掉。

```sh
# 用有 fomoless 帳號權限的 profile；dev、prod 各做一次
aws sns subscribe --region ap-east-2 \
  --topic-arn arn:aws:sns:ap-east-2:<帳號ID>:fomoless-dev-alarms \
  --protocol email \
  --notification-endpoint <你的信箱>
```

收件匣會收到 AWS Notification - Subscription Confirmation，按 **Confirm subscription** 才會生效。確認訂閱：

```sh
aws sns list-subscriptions-by-topic --region ap-east-2 \
  --topic-arn arn:aws:sns:ap-east-2:<帳號ID>:fomoless-dev-alarms
```

## 處理 DLQ

1. 看是哪個檔案、什麼錯誤（訊息只有 bucket、檔名和錯誤訊息，不含檔案內容）：

   ```sh
   aws sqs receive-message --region ap-east-2 --max-number-of-messages 10 \
     --queue-url https://sqs.ap-east-2.amazonaws.com/<帳號ID>/fomoless-dev-ingest-dlq
   ```

2. 查完整錯誤：

   ```sh
   aws logs tail /aws/lambda/fomoless-dev-ingest --region ap-east-2 --since 1d
   ```

3. 修好之後重新觸發：原始 JSON 在 S3 保留 30 天，原地複製一次就會產生新的上傳事件：

   ```sh
   aws s3 cp s3://fomoless-dev-ingest-<帳號ID>/portal/<檔名>.json \
             s3://fomoless-dev-ingest-<帳號ID>/portal/<檔名>.json --metadata-directive REPLACE
   ```

4. 清空 DLQ。**沒清的話告警會一直停在 ALARM，下次失敗不會再寄信**：

   ```sh
   aws sqs purge-queue --region ap-east-2 \
     --queue-url https://sqs.ap-east-2.amazonaws.com/<帳號ID>/fomoless-dev-ingest-dlq
   ```

## 端到端測試

1. 爬蟲上傳一份 JSON 到 `portal/`（或用上面的原地複製重新觸發）。
2. `aws logs tail /aws/lambda/fomoless-dev-ingest --region ap-east-2 --follow` 應該看到「匯入完成」那一行；需要 LLM 補標時可能等待數分鐘。
3. 在 LINE 問「本週活動」，查得到剛匯入的活動（`status` 是 `published`）。

## 測試活動：日期往後推

學期末沒有接下來的活動時，可以把 dev 已結束的活動複製一份、日期往後推，讓 LINE 查詢和活動頁有資料可測。標題會加「【測試】」，原本的活動不會被改到，也不接受 prod 資料表。

```sh
python scripts/shift_events.py --table fomoless-dev-events --dry-run   # 先看筆數和日期
python scripts/shift_events.py --table fomoless-dev-events             # 11/17 起的活動往後推 43 天
python scripts/shift_events.py --table fomoless-dev-events --delete    # 測完刪掉
```

重跑只會覆寫這次選到的活動，不會清掉之前建立、現在已不符合條件的副本。更換條件或要重新同步時，先執行 `--delete` 再重跑。

## 打包

<!--
維護註解：部署必須同時具備三部分：SharedPythonLayer 的協調程式、
ActivityTaggingLayer 的供應商介面，以及 ingest requirements 安裝的第三方 SDK。
新增 import 時要檢查兩支白名單建置腳本，並保留 tests/test_ingest.py 的隔離載入驗證。
-->

`backend/ingest/requirements.txt` 安裝 pydantic、Azure OpenAI 與 Gemini SDK。`shared/` 透過 `SharedPythonLayer` 提供：`sam build` 時 `shared/Makefile` 呼叫 `shared/build_layer.py`，只複製 `LAYER_MODULES` 白名單裡的模組。

`ActivityTaggingLayer` 由 `backend/webhook/Makefile` 呼叫 `build_tagging_layer.py`，將既有的 LLM 介面、factory 與兩家供應商的補標模組，複製成 `python/llm/`（和 webhook 內部一樣用 `llm.*` 匯入）。只掛載在 ingest，不包含 LINE webhook、推播或設定檔。新增依賴時需同步更新白名單；`tests/test_ingest.py` 用隔離程序驗證兩個 Layer 及 ingest 能獨立載入。

補標環境變數、SSM 與快取欄位見 [tagging.md 第二階段](tagging.md#7-第二階段匯入流程)。
