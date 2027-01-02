# Jev 輸入路由（#19 LB-3）

學生訊息在送去 LLM 解析之前，先判斷**意圖**。不是在查活動的訊息直接回固定文字，不花 LLM 時間和費用，也不查資料庫。名詞定義見根目錄的 `GLOSSARY.md`。

## 流程

```
學生訊息
  → 固定查詢（「本週活動」等 Demo 問句）── 符合 → 直接查詢
  → 載入動畫：一對一聊天，而且不是規則就能回的打招呼／問用法 → 顯示「…」直到回覆送出
  → Jev 輸入路由
      1. 規則：整句是打招呼／問用法，或句子裡有明顯的活動字詞 → 直接決定，不連網路
      2. Jev：規則判斷不出來時，呼叫 TypeSafe Jev 做 Choice 分類
      3. 退回：沒設定 Jev、失敗、逾時（1.5 秒）、信心值 < 0.6 → 當成活動查詢
  ├─ greeting       → 歡迎詞（WELCOME_TEXT）
  ├─ help           → 使用說明（HELP_TEXT）
  ├─ unrelated      → 婉拒並提示可以問什麼（UNRELATED_TEXT）
  └─ activity_query → LLM 解析 → 活動搜尋 → Flex Message（原本的流程）
```

設計原則：

- **便宜的先做**：規則不花錢、不連網路；Jev 只回機率、不生成文字，比 LLM 快很多也便宜很多（官方宣稱 70～500 ms、每百萬 input token US$0.042）；LLM 只留給真正的活動查詢。
- **判斷不了就當活動查詢**：路由不會讓學生收不到回覆，最壞的情況只是多跑一次原本的流程。
- **打招呼加查詢以查詢為準**：「你好，這週有講座嗎？」走活動查詢；只有整句都是打招呼或問用法才回固定文字。
- **載入動畫不能拖慢回覆**：呼叫 LINE 最多等 1 秒、不重試，失敗只記錯誤類型，照常回覆。LINE 只支援一對一聊天，群組不顯示。
- **log 不記原文**：只記意圖和判斷來源（`rule`／`jev`／`fallback`）。送給 Jev 的訊息先遮蔽聯絡方式。

## 主要檔案

| 檔案 | 內容 |
| --- | --- |
| `backend/webhook/llm/jev_router.py` | 規則、`route_message()`、`IntentClassifier` 介面、`JevIntentClassifier` |
| `backend/webhook/llm/factory.py` | `create_intent_classifier()`：依設定建立分類器 |
| `backend/webhook/app.py` | `respond_to_text()` 接上路由；三種固定回覆 |
| `tests/test_jev_router.py` | 規則、退回、Jev 請求格式（不連網路） |
| `tests/fixtures/jev_intents.json` | 標好答案的例句，單元測試與離線評估共用 |
| `scripts/jev_eval.py` | 離線評估：實際呼叫 Jev，量準確率、延遲、費用 |

## 設定

| 部署參數（template.yaml） | 環境變數 | 預設 | 說明 |
| --- | --- | --- | --- |
| `IntentClassifier` | `INTENT_CLASSIFIER` | 部署 `jev`／本機 `rules` | `rules` 只用規則；`jev` 規則判斷不出來時問 Jev |
| `JevEndpoint` | `JEV_ENDPOINT` | `https://api.typesafe.ai/v1/systemone` | Jev 端點 |
| `JevModel` | `JEV_MODEL` | `jev-latest` | 模型名稱 |
| — | `JEV_MIN_CONFIDENCE` | `0.6` | 信心值門檻 |
| — | `JEV_TIMEOUT_SECONDS` | `1.5` | 逾時秒數，不重試 |

金鑰存在 Parameter Store，跟 LINE、Azure 金鑰同一個位置；本機用環境變數 `JEV_API_KEY`：

```bash
aws ssm put-parameter --name /fomoless/dev/jev-api-key --type SecureString --value "貼上金鑰"
```

**還沒有金鑰時部署是安全的**：jev 模式讀不到金鑰會記一筆 warning，自動退回只用規則。

### 換成 OpenRouter

TypeSafe 官方 API 目前是 early access。也可以用 OpenRouter 的 Jev（請求格式相同），金鑰一樣放在 `jev-api-key`。
注意：模型名稱在 [OpenRouter 模型頁](https://openrouter.ai/typesafe) 查得到，但 `/api/alpha/decisions` 這個端點只出現在
[OpenRouter 的部落格](https://openrouter.ai/blog/insights/what-is-jev/)，API 文件沒有寫，而且是 alpha 版，可能變動。
切換後先用 `scripts/jev_eval.py` 跑一次確認能用：

```bash
sam deploy --config-env dev --parameter-overrides \
  Stage=dev JevEndpoint=https://openrouter.ai/api/alpha/decisions JevModel='~typesafe/jev-latest'
```

（`--parameter-overrides` 會覆蓋 `samconfig.toml` 的同名設定，記得連 `Stage` 等原本的參數一起帶上。）

## 怎麼測試

1. **單元測試**（不連網路）：`pytest tests/test_jev_router.py tests/test_lambda_local.py`
2. **離線評估**（拿到金鑰後）：`JEV_API_KEY=... python scripts/jev_eval.py`
   印出「只用 Jev」和「完整路由」的準確率、混淆矩陣、答錯的句子、延遲 p50／p95 與每次費用。**這一步要確認 Jev 讀得懂繁體中文**，官方文件沒有寫支援哪些語言。
3. **本機 Lambda**：`python events/make_event.py "你好" > events/text_message.json`，再 `sam local invoke LineWebhookFunction -e events/text_message.json`，依序換成「怎麼用」「幫我寫作業」「這週有講座嗎」。
4. **dev 驗收**：用 LINE 測試帳號傳同一組訊息，在 CloudWatch 搜尋 `Jev route`，確認：
   - 打招呼、問用法、無關請求不會出現 `Activity parsing` 或 Azure 呼叫
   - 活動查詢的結果跟之前一樣
   - 打招呼的回覆在 1 秒內

## 目前限制

- **Jev 是否讀得懂繁體中文還沒驗證**，等第 2 步的評估結果。準確率不夠的話，`INTENT_CLASSIFIER` 改回 `rules` 即可，不用改程式。
- TypeSafe 主機在美國；從 ap-east-2 呼叫的延遲要實測。
- 送給 Jev 前用 `redact_contacts()` 遮蔽信箱、電話、分機（同 LLM 解析，不遮稱謂，避免改變查詢語意）。
- 規則清單要靠真實訊息持續補充：dev 的 log 只有意圖、沒有原文，可以從「規則 vs Jev」的比例判斷規則是否夠用。
