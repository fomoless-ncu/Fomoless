# 活動自動貼標籤：關鍵字規則＋LLM 補標

本文件記錄 FomoLess「先關鍵字規則、後 LLM 補標」的規則設計、第一階段離線實驗成果（Azure OpenAI `gpt-5-mini`，2026-12-03 Portal 資料）、人工標註一致率、常見誤判案例、每週成本估算與第二階段匯入流程。

---

## 1. 處理流程與規則

```text
爬蟲 JSON → from_portal_crawler()（規則標籤 + 學習護照時數）
         → 已有非學習護照類型標籤？
             ├─ 是 → 結束（不呼叫 LLM）
             └─ 否 → redact_pii() → ActivityTagger.tag() → merge_and_validate_tags() → 最終 tags
```

| 規則           | 做法                                                                                                 | 目的                                    |
| -------------- | ---------------------------------------------------------------------------------------------------- | --------------------------------------- |
| 只增不刪       | LLM 只能新增標籤，保留所有規則與結構化欄位結果                                                       | 確保規則結果穩定、可預測                |
| 嚴格白名單     | 僅限 `TAG_CATALOG`（PR #30 v1），不在清單內直接丟棄                                                | 避免自創標籤導致訂閱配對失效            |
| 排除學習護照   | `Category.CREDIT_HOURS`（9 類）只由 `learning_passport_hours` 帶入，不開放 LLM 補貼              | 避免總介紹提時數但單場無時數時誤導學生  |
| 原文依據防幻覺 | 每個 LLM 標籤須附 `evidence`，正規化空白後必須存在於活動原文（≥2 實質字元、非遮蔽標記），否則丟棄 | 防止模型憑空捏造福利或活動類型          |
| 總數上限       | 規則＋LLM 合計最多 10 個標籤                                                                         | 對齊 `Event.tags` 模型上限            |
| 個資遮蔽與隔離 | 送入前經 `shared/privacy.py` `redact_pii()` 遮蔽聯絡資訊，並以 JSON 傳遞活動資料                 | 避免外洩個資與提示詞注入                |
| 供應商抽象     | 沿用 `backend/webhook/llm/` 的 Azure／Gemini 介面（`ActivityTagger`），實驗優先用 Azure OpenAI   | 方便切換供應商並對齊 Microsoft 競賽環境 |

---

## 2. 第一階段離線實驗結果

- **資料集**：2026-12-03 Portal 爬蟲資料，共 **44 筆場次**（31 個不重複活動；其中 8 筆為中大短程接駁車預約）。
- **模型與觸發條件**：Azure OpenAI `gpt-5-mini`（`reasoning_effort="low"`、`max_output_tokens=4096`、`store=False`），僅對規則未貼到非學習護照類型標籤的 **30 筆場次** 呼叫 LLM。

### 沒有類型標籤的比例：只用規則 vs 規則＋LLM

> 「類型標籤」指 `TAG_CATALOG` 排除學習護照（`Category.CREDIT_HOURS`）後的 24 個標籤。

| 方法 | 規則 | 場次（全部 44 筆） | 場次（排除 8 筆接駁車，36 筆） | 不重複活動（31 筆） |
| --- | --- | --- | --- | --- |
| 舊版規則（#74 前 `portal.py`） | 只比標題＋2 條同義詞；排除學習護照 | 30 / 44（**68.2%**） | 22 / 36（**61.1%**） | 18 / 31（**58.1%**） |
| #74 新規則（同上列標準＊） | 完整標題＋內文福利；排除學習護照（與上列同標準比較） | 19 / 44（**43.2%**） | 11 / 36（**30.6%**） | 8 / 31（**25.8%**） |
| #74 新規則（第二階段實際送 LLM＊） | 同上，再排除福利（只有學習護照或福利仍送 LLM） | 20 / 44（**45.5%**） | 12 / 36（**33.3%**） | 9 / 31（**29.0%**） |
| **舊版規則 ＋ LLM（Azure `gpt-5-mini`）** | 舊規則補不到再交 LLM 讀內文；排除學習護照 | **8 / 44（18.2%）** | **0 / 36（0.0%）** | **1 / 31（3.2%）** |

> ＊ 以 PR #74（`feature/portal-tag-inference`）的 `shared/tagging.py` 實測同一份 2026-12-03 資料（另抓出 5 筆 `Event.perks` 福利說明）；第 2、3 列相差的 1 筆為「急救社期末社大」（規則僅貼福利 `贈品`）。第 3 節人工標註一致率仍維持第一階段歷史紀錄，未重算。

- **覆蓋率**：加上 LLM 後，無類型標籤場次由 68.2% 降至 **18.2%（-50.0 個百分點）**；排除 8 筆接駁車預約後，實際校園活動 **100%（36/36）** 皆取得類型標籤。
- **穩定度與防幻覺**：30 次呼叫 **30/30 成功**、補上 **44 個有效標籤**、**0 個幻覺被過濾**；8 筆接駁車預約全數回傳空清單。
- **參數調校紀錄**：初版採預設 reasoning 與 `max_output_tokens=2048` 時，第 3 筆（`2784`）因推理耗盡配額導致 JSON 截斷（平均輸出 961.8 tokens／耗時 10.8s）；改為 `reasoning_effort="low"`＋`4096` 後達 30/30 成功、平均輸出降至 **387.8 tokens（-60%）**、延遲減半至 **5.5s**。

### 代表性補標案例

| 活動 ID          | 標題                                | 規則標籤                     | LLM 補充標籤                     | 原文依據（節錄）                                          |
| ---------------- | ----------------------------------- | ---------------------------- | -------------------------------- | --------------------------------------------------------- |
| `2747`         | 資訊電機學院院週會                  | 院週會                       | `講座`、`職涯`、`AI／科技` | 「講者：賴力弘」、「業界在找什麼樣的人」、「AI 浪潮下…」 |
| `2718`         | 教務處與學務處聯合新書發表會        | 人文藝術                     | `成果發表`、`餐點`、`贈品` | 「聯合新書發表會」、「活動備有簡餐」、「可獲得…繪本」    |
| `2783`         | 今晚不開會：與校長的校園夜話        | 自我探索與生涯規劃、國際視野 | `講座`                         | 「特別邀請蕭述三校長與同學們相見。」                      |
| `2377`         | 3D 列印暨 AI 繪圖系列課程：浮雕框畫 | （無）                       | `工作坊`、`AI／科技`         | 「親手帶回獨一無二的專屬成品」、「AI繪圖與3D列印技術」    |
| `2757`（8 場） | 預約 115 年 12 月中大短程接駁車     | （無）                       | （空清單）                       | 非活動類型，未硬貼標籤                                    |

---

## 3. 人工標註一致率（Precision／Recall）

從 2026-12-03 實驗結果抽出 **28 筆不重複活動** 完成人工標準答案複核（10 筆已有規則標籤、18 筆由 LLM 補標），排除學習護照後以 `eval` 計算一致率：

| 評估對象                                            | 筆數         | Micro Precision  | Micro Recall    | Micro F1        | Exact Match     | TP / FP / FN         |
| --------------------------------------------------- | ------------ | ---------------- | --------------- | --------------- | --------------- | -------------------- |
| 只用現行規則（`rule_tags`）                       | 28           | **100.0%** | **22.0%** | **36.1%** | 17.9%           | 11 / 0 / 39          |
| **規則＋LLM（`final_tags`，全體）**         | **28** | **89.1%**  | **82.0%** | **85.4%** | **53.6%** | **41 / 5 / 9** |
| **僅 LLM 補標（`llm_tags`，實際呼叫 LLM）** | **18** | **85.7%**  | **93.8%** | **89.6%** | **61.1%** | **30 / 5 / 2** |

- 加上 LLM 後，全體 Micro Recall 由 **22.0% → 82.0%（+60.0 個百分點）**，F1 由 **36.1% → 85.4%**；LLM 實際補標的 18 筆達 **85.7% Precision／93.8% Recall（F1 89.6%）**。
- 全體 9 個漏標（FN）中有 **7 個** 出自「規則已貼單一形式標籤而未進 LLM」的場次（漏掉內文中的 `餐點`、`AI／科技`、`國際交流`、`職涯`），真正由 LLM 漏標僅 **2 個**（`2749` 拾善團 `服務性`、`2784` `身心健康`）。

---

## 4. 常見誤判與改善方向

| 誤判類型             | 實測案例                                                                   | 原因與後續改善方向                                                                                                   |
| -------------------- | -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| 公版內文混入其他場次 | `2504` 個展參觀多貼 `講座`；`2551` 書展多貼 `電影`                 | `活動內容` 含同系列其他場次宣傳；#21 標題規則上線後會先命中 `展演`，提示詞亦可強調以 `場次名稱／場次說明` 為主 |
| 語意過度延伸         | `2637` 能源分享多貼 `志工服務`；`2638` 客語 AI 講座多貼 `國際交流` | 看到「公益行動」「全球視野」就聯想；在提示詞收緊兩標籤的觸發條件                                                     |
| 主副形式界線不一致   | `2047` 107 影享會兩場皆有映後分享，一場多貼 `講座`、另一場沒貼         | 在提示詞明訂「電影放映＋映後座談」只標 `電影`                                                                      |
| 社團性質漏標         | `2749` 拾善團漏貼 `服務性`                                             | 僅靠文案難以辨識所有社團屬性；第二階段可改用課外組「社團名稱 → 6 大性質」規則查表                                   |

> **防呆驗證通過**：`2047`「場內禁止飲食」未誤貼 `餐點`、`2161` 翻糖甜點課程未誤貼 `餐點`、`2757` 8 筆接駁車預約全部回傳空清單。

---

## 5. 每週成本估算（約 60 個活動）

依 Azure OpenAI `gpt-5-mini` Standard 公開定價（Input \$0.25／1M tokens、Output \$2.00／1M tokens，匯率 1 USD = 32 TWD）與本次 30 筆實測平均用量（**1,990.8 input／387.8 output tokens**）：

- **單次呼叫成本**：`(1990.8 × 0.25 + 387.8 × 2.00) / 1,000,000 ≈ US$0.001273`（約 NT\$0.04）

| 情境（每週 60 個活動） | 呼叫比例 | 每週呼叫次數 | 每週成本（USD） | 每週成本（TWD） | 每月成本（4 週） |
| --- | --- | --- | --- | --- | --- |
| 舊版規則 ＋ LLM（第一階段實測） | 68.2% | 約 40.9 次 | **\$0.0521** | **約 NT\$1.67** | 約 NT\$6.7 |
| **#74 新規則 ＋ 第二階段 LLM（全場次 44 筆＊）** | **45.5%** | **約 27.3 次** | **\$0.0347** | **約 NT\$1.11** | **約 NT\$4.4** |
| #74 新規則 ＋ 第二階段 LLM（排除接駁車 36 筆＊） | 33.3% | 約 20.0 次 | **\$0.0255** | **約 NT\$0.81** | 約 NT\$3.3 |
| 最壞情況：全量呼叫 LLM | 100.0% | 60.0 次 | **\$0.0764** | **約 NT\$2.44** | 約 NT\$9.8 |

> ＊ 以 PR #74（`feature/portal-tag-inference`）實測 2026-12-03 資料並套用第二階段 `needs_llm_tagging()` 計算（全場次 20 / 44＝45.5%，排除 8 筆接駁車為 12 / 36＝33.3%）；單次 token 用量沿用第一階段 30 筆實測平均值。

---

## 6. 第一階段檔案與重現指令

| 檔案                                                          | 用途                                                                             |
| ------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `backend/webhook/llm/activity_tagging.py`                   | 輸入／輸出 Schema、個資遮蔽、提示詞、`ActivityTagger` 與後驗證規則             |
| `backend/webhook/llm/azure_client.py`、`gemini_client.py` | 共用的 Azure OpenAI（Responses API）與 Gemini `LLMClient`（含 token 用量統計） |
| `backend/webhook/llm/factory.py`                            | `create_activity_tagger()` 工廠函式                                            |
| `scripts/llm_tagging_experiment.py`                         | 離線實驗 CLI（`run` 輸出 CSV、`sample` 抽樣、`eval` 算 Precision／Recall） |
| `tests/test_activity_tagging.py`                            | 21 項離線單元測試（攔截網路連線，含 Lambda 隔離匯入驗證）                        |

```powershell
# 單元測試
python -X utf8 -m pytest tests/test_activity_tagging.py -v

# 1. 跑 Azure OpenAI 離線實驗（原始 JSON 與 CSV 放於 gitignored 的 crawler/output/）
python -X utf8 scripts/llm_tagging_experiment.py run crawler/output/portal_activities_2026-12-03.json `
  --provider azure --output crawler/output/llm_tagging_results_2026-12-03.csv

# 2. 抽樣產出人工標註表
python -X utf8 scripts/llm_tagging_experiment.py sample crawler/output/llm_tagging_results_2026-12-03.csv `
  --source-json crawler/output/portal_activities_2026-12-03.json `
  --output crawler/output/manual_annotation_30_2026-12-03.csv --size 30 --max-per-activity 1

# 3. 計算人工標註一致率
python -X utf8 scripts/llm_tagging_experiment.py eval crawler/output/manual_annotation_30_2026-12-03.csv
```

---

## 7. 第二階段：匯入流程

<!--
維護註解：本節描述目前匯入程式；前面第一階段的樣本、模型與指標屬於歷史實驗紀錄。
若調整 needs_llm_tagging() 的類型定義，必須註明與歷史 has_type_tag() 的差異，
不可只修改呼叫條件就宣稱原有 precision／recall 或呼叫比例已反映新規則。
-->

### 流程與驗證

S3 `portal/*.json` → `from_portal_crawler()` 規則標籤 → 遮蔽活動內容與場次說明的個資 → `upsert_events(..., tag_suggester=...)` → DynamoDB。補標只在匯入 Lambda 執行，LINE 查詢不會等待補標。

`shared/llm_tagging.py` 提供 `suggest_tags(event, existing_tags) -> list[tuple[str, str]]`。只對沒有活動類型的場次呼叫既有 `ActivityTagger`：`FORMAT`、`CAREER`、`ENTERTAINMENT_OTHER`、`CLUB` 任一標籤都代表已有類型；只有福利或學習護照時數仍會補標。這比第一階段實驗的 `has_type_tag()` 更精確，後者把所有非時數標籤都計入；前面第 2～3 節的第一階段 LLM 補標結果與人工標註一致率仍維持歷史紀錄，未重算。

- 規則標籤完整保留；LLM 只能補上 `TAG_CATALOG` 內的標籤，不得推測學習護照時數。
- 每個新增標籤都要附上 `description`、`session_description` 或 `perks` 中的原文片段。只出現在標題、單位或講者的依據不接受。空白正規化後會對應回原文，儲存的依據一定是來源欄位的子字串。
- 既有與新增標籤合計最多 10 個，重複、未知、無依據的建議會丟棄；無法解析或超出輸出 schema 的回應回退規則結果。
- 成功結果（包含空清單）與補標前的內容 hash 一起存入同一筆活動；跨 Lambda invocation、同一檔案重送都會沿用結果，不呼叫 LLM、不寫入。`created_at` 仍保留原值。既有規則資料會在第一次匯入時補跑。
- 內容改變就重新計算，舊 LLM 結果不會混入新內容。時間戳、抓取時間及瀏覽數不影響 hash。
- LLM／SSM 失敗或逾時只影響該場次，不中斷整批，且不快取暫時失敗；下次相同內容匯入仍可重試。log 只記活動 ID 與錯誤類別，不記例外內文。

### 新增活動欄位

<!--
維護註解：llm_tagging_hash 是補標前輸入的成功快取標記，content_hash 是最終活動內容。
調整 shared/models.py 的 hash 排除欄位時，需同步檢查 upsert 的命中、空結果與失敗重試行為；
暫時失敗不能保存成成功空結果，否則相同內容將失去下次重試的機會。
-->

| 欄位                    | 用途                                                                      |
| ----------------------- | ------------------------------------------------------------------------- |
| `session_description` | 保留爬蟲 `raw_fields.場次說明`，補標前遮蔽個資                          |
| `llm_tagging_hash`    | 規則轉換完成、LLM 補標前的內容 hash；避免補標後的 tags 讓下次誤判內容有變 |
| `llm_tag_evidence`    | 新增標籤 → 原文片段；隨活動一併儲存                                      |
| `content_hash`        | 最終活動內容 hash，包含合併後的 tags 與依據；不包含 `llm_tagging_hash`  |

### 部署設定

<!--
維護註解：設定表須與 template.yaml、shared/llm_tagging.py、backend/ingest/app.py 一起更新。
單次 SDK timeout、整批補標 budget 與 Lambda timeout 是不同限制；調整任一數值時，
需重新檢查 reserve 與 context 剩餘時間的判斷，讓最後仍有時間完成規則回退與資料寫入。
-->

| 設定                                                   | 預設／行為                                                                                                                                       |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| SAM `TaggingAIProvider` → `TAGGING_AI_PROVIDER`   | `azure`；可選 `gemini`，獨立於 LINE 查詢的 `AIProvider`                                                                                    |
| `AZURE_OPENAI_BASE_URL`、`AZURE_OPENAI_DEPLOYMENT` | 沿用 SAM `AzureOpenAIBaseUrl`、`AzureOpenAIDeployment`；使用 Azure 時需提供實際部署設定                                                      |
| `GEMINI_MODEL`                                       | 沿用 SAM `GeminiModel`                                                                                                                         |
| `AZURE_OPENAI_API_KEY`、`GEMINI_API_KEY`           | 可於本機覆寫；雲端留空時，解密讀取 `${SSM_PREFIX}/azure-openai-api-key` 或 `${SSM_PREFIX}/gemini-api-key`，ingest 僅取得這兩個參數的讀取權限 |
| `LLM_TAGGING_ENABLED`                                | SAM 設為 `true`；本機未設定時停用補標                                                                                                          |
| `LLM_TAGGING_TIMEOUT_SECONDS`                        | 每次 SDK 呼叫 10 秒，允許 `(0, 30]`；不自動重試                                                                                                |
| `LLM_TAGGING_BUDGET_SECONDS`                         | 同一次 invocation 共用 780 秒上限；不足以再執行一次呼叫時，剩餘場次回退規則。Lambda 上限 900 秒，並檢查實際剩餘時間，預留寫入時間                |

### 測試驗證

`tests/test_llm_tagging.py` 使用假模型並攔截網路，驗證目錄、原文、標籤保留與上限、失敗回退、SSM、跨匯入快取及失敗重試。`tests/test_ingest.py` 另涵蓋 S3 匯入、時間預算與隔離 Layer 載入；`tests/test_template.py` 檢查部署設定與最小 SSM 權限。

```sh
python -m pytest tests/test_llm_tagging.py tests/test_upsert.py tests/test_ingest.py tests/test_activity_tagging.py tests/test_template.py -q
cfn-lint template.yaml
```
