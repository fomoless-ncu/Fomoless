# 活動自動貼標籤：關鍵字規則＋LLM 補標（第一階段離線實驗）

本文件記錄 FomoLess「先關鍵字規則、後 LLM 補標」的規則設計、第一階段離線實驗成果（Azure OpenAI `gpt-5-mini`，2026-12-03 Portal 資料）、人工標註一致率、常見誤判案例與每週成本估算。

---

## 1. 處理流程與規則

```text
爬蟲 JSON → from_portal_crawler()（規則標籤 + 學習護照時數）
         → 已有非學習護照類型標籤？
             ├─ 是 → 結束（不呼叫 LLM）
             └─ 否 → redact_pii() → ActivityTagger.tag() → merge_and_validate_tags() → 最終 tags
```

| 規則 | 做法 | 目的 |
| --- | --- | --- |
| 只增不刪 | LLM 只能新增標籤，保留所有規則與結構化欄位結果 | 確保規則結果穩定、可預測 |
| 嚴格白名單 | 僅限 `TAG_CATALOG`（PR #30 v1），不在清單內直接丟棄 | 避免自創標籤導致訂閱配對失效 |
| 排除學習護照 | `Category.CREDIT_HOURS`（9 類）只由 `learning_passport_hours` 帶入，不開放 LLM 補貼 | 避免總介紹提時數但單場無時數時誤導學生 |
| 原文依據防幻覺 | 每個 LLM 標籤須附 `evidence`，正規化空白後必須存在於活動原文（≥2 實質字元、非遮蔽標記），否則丟棄 | 防止模型憑空捏造福利或活動類型 |
| 總數上限 | 規則＋LLM 合計最多 10 個標籤 | 對齊 `Event.tags` 模型上限 |
| 個資遮蔽與隔離 | 送入前經 `shared/privacy.py` `redact_pii()` 遮蔽聯絡資訊，並以 JSON 傳遞活動資料 | 避免外洩個資與提示詞注入 |
| 供應商抽象 | 沿用 `backend/webhook/llm/` 的 Azure／Gemini 介面（`ActivityTagger`），實驗優先用 Azure OpenAI | 方便切換供應商並對齊 Microsoft 競賽環境 |

---

## 2. 第一階段離線實驗結果

- **資料集**：2026-12-03 Portal 爬蟲資料，共 **44 筆場次**（31 個不重複活動；其中 8 筆為中大短程接駁車預約）。
- **模型與觸發條件**：Azure OpenAI `gpt-5-mini`（`reasoning_effort="low"`、`max_output_tokens=4096`、`store=False`），僅對規則未貼到非學習護照類型標籤的 **30 筆場次** 呼叫 LLM。

### 沒有類型標籤的比例：只用規則 vs 規則＋LLM

> 「類型標籤」指 `TAG_CATALOG` 排除學習護照（`Category.CREDIT_HOURS`）後的 24 個標籤。

| 方法 | 場次（全部 44 筆） | 場次（排除 8 筆接駁車，36 筆） | 不重複活動（31 筆） |
| --- | --- | --- | --- |
| 只用現行規則（`portal.py`） | 30 / 44（**68.2%**） | 22 / 36（**61.1%**） | 18 / 31（**58.1%**） |
| 只用 #21 補完標題規則（估算＊） | 23 / 44（**52.3%**） | 15 / 36（**41.7%**） | 12 / 31（**38.7%**） |
| **現行規則 ＋ LLM（Azure `gpt-5-mini`）** | **8 / 44（18.2%）** | **0 / 36（0.0%）** | **1 / 31（3.2%）** |

> ＊ #21 尚未合併。此列是依 #21 的類型關鍵字自行寫 regex（只看 `title`＋`session_name`），再對應成 `TAG_CATALOG` v1 標籤算出的估計值，不是 #21 正式程式的結果；#21 合併後應以正式規則重算。

- **覆蓋率**：加上 LLM 後，無類型標籤場次由 68.2% 降至 **18.2%（-50.0 個百分點）**；排除 8 筆接駁車預約後，實際校園活動 **100%（36/36）** 皆取得類型標籤。
- **穩定度與防幻覺**：30 次呼叫 **30/30 成功**、補上 **44 個有效標籤**、**0 個幻覺被過濾**；8 筆接駁車預約全數回傳空清單。
- **參數調校紀錄**：初版採預設 reasoning 與 `max_output_tokens=2048` 時，第 3 筆（`2784`）因推理耗盡配額導致 JSON 截斷（平均輸出 961.8 tokens／耗時 10.8s）；改為 `reasoning_effort="low"`＋`4096` 後達 30/30 成功、平均輸出降至 **387.8 tokens（-60%）**、延遲減半至 **5.5s**。

### 代表性補標案例

| 活動 ID | 標題 | 規則標籤 | LLM 補充標籤 | 原文依據（節錄） |
| --- | --- | --- | --- | --- |
| `2747` | 資訊電機學院院週會 | 院週會 | `講座`、`職涯`、`AI／科技` | 「講者：賴力弘」、「業界在找什麼樣的人」、「AI 浪潮下…」 |
| `2718` | 教務處與學務處聯合新書發表會 | 人文藝術 | `成果發表`、`餐點`、`贈品` | 「聯合新書發表會」、「活動備有簡餐」、「可獲得…繪本」 |
| `2783` | 今晚不開會：與校長的校園夜話 | 自我探索與生涯規劃、國際視野 | `講座` | 「特別邀請蕭述三校長與同學們相見。」 |
| `2377` | 3D 列印暨 AI 繪圖系列課程：浮雕框畫 | （無） | `工作坊`、`AI／科技` | 「親手帶回獨一無二的專屬成品」、「AI繪圖與3D列印技術」 |
| `2757`（8 場） | 預約 115 年 12 月中大短程接駁車 | （無） | （空清單） | 非活動類型，未硬貼標籤 |

---

## 3. 人工標註一致率（Precision／Recall）

從 2026-12-03 實驗結果抽出 **28 筆不重複活動** 完成人工標準答案複核（10 筆已有規則標籤、18 筆由 LLM 補標），排除學習護照後以 `eval` 計算一致率：

| 評估對象 | 筆數 | Micro Precision | Micro Recall | Micro F1 | Exact Match | TP / FP / FN |
| --- | --- | --- | --- | --- | --- | --- |
| 只用現行規則（`rule_tags`） | 28 | **100.0%** | **22.0%** | **36.1%** | 17.9% | 11 / 0 / 39 |
| **規則＋LLM（`final_tags`，全體）** | **28** | **89.1%** | **82.0%** | **85.4%** | **53.6%** | **41 / 5 / 9** |
| **僅 LLM 補標（`llm_tags`，實際呼叫 LLM）** | **18** | **85.7%** | **93.8%** | **89.6%** | **61.1%** | **30 / 5 / 2** |

- 加上 LLM 後，全體 Micro Recall 由 **22.0% → 82.0%（+60.0 個百分點）**，F1 由 **36.1% → 85.4%**；LLM 實際補標的 18 筆達 **85.7% Precision／93.8% Recall（F1 89.6%）**。
- 全體 9 個漏標（FN）中有 **7 個** 出自「規則已貼單一形式標籤而未進 LLM」的場次（漏掉內文中的 `餐點`、`AI／科技`、`國際交流`、`職涯`），真正由 LLM 漏標僅 **2 個**（`2749` 拾善團 `服務性`、`2784` `身心健康`）。

---

## 4. 常見誤判與改善方向

| 誤判類型 | 實測案例 | 原因與後續改善方向 |
| --- | --- | --- |
| 公版內文混入其他場次 | `2504` 個展參觀多貼 `講座`；`2551` 書展多貼 `電影` | `活動內容` 含同系列其他場次宣傳；#21 標題規則上線後會先命中 `展演`，提示詞亦可強調以 `場次名稱／場次說明` 為主 |
| 語意過度延伸 | `2637` 能源分享多貼 `志工服務`；`2638` 客語 AI 講座多貼 `國際交流` | 看到「公益行動」「全球視野」就聯想；在提示詞收緊兩標籤的觸發條件 |
| 主副形式界線不一致 | `2047` 107 影享會兩場皆有映後分享，一場多貼 `講座`、另一場沒貼 | 在提示詞明訂「電影放映＋映後座談」只標 `電影` |
| 社團性質漏標 | `2749` 拾善團漏貼 `服務性` | 僅靠文案難以辨識所有社團屬性；第二階段可改用課外組「社團名稱 → 6 大性質」規則查表 |

> **防呆驗證通過**：`2047`「場內禁止飲食」未誤貼 `餐點`、`2161` 翻糖甜點課程未誤貼 `餐點`、`2757` 8 筆接駁車預約全部回傳空清單。

---

## 5. 每週成本估算（約 60 個活動）

依 Azure OpenAI `gpt-5-mini` Standard 公開定價（Input \$0.25／1M tokens、Output \$2.00／1M tokens，匯率 1 USD = 32 TWD）與本次 30 筆實測平均用量（**1,990.8 input／387.8 output tokens**）：

- **單次呼叫成本**：`(1990.8 × 0.25 + 387.8 × 2.00) / 1,000,000 ≈ US$0.001273`（約 NT\$0.04）

| 情境（每週 60 個活動） | 呼叫比例 | 每週呼叫次數 | 每週成本（USD） | 每週成本（TWD） | 每月成本（4 週） |
| --- | --- | --- | --- | --- | --- |
| 現行規則 ＋ LLM（本次實測） | 68.2% | 約 40.9 次 | **\$0.0521** | **約 NT\$1.67** | 約 NT\$6.7 |
| #21 補完規則 ＋ LLM（估算區間＊） | 31.0%～52.3% | 約 18.6～31.4 次 | **\$0.0237～\$0.0400** | **約 NT\$0.76～NT\$1.28** | 約 NT\$3.0～NT\$5.1 |
| 最壞情況：全量呼叫 LLM | 100.0% | 60.0 次 | **\$0.0764** | **約 NT\$2.44** | 約 NT\$9.8 |

> ＊ 31.0% 取自 #21 issue 的試算，52.3% 是本文第 2 節的估計值（見該節註記），兩者都要等 #21 合併後再重算。

---

## 6. 相關檔案與重現指令

| 檔案 | 用途 |
| --- | --- |
| `backend/webhook/llm/activity_tagging.py` | 輸入／輸出 Schema、個資遮蔽、提示詞、`ActivityTagger` 與後驗證規則 |
| `backend/webhook/llm/azure_client.py`、`gemini_client.py` | 共用的 Azure OpenAI（Responses API）與 Gemini `LLMClient`（含 token 用量統計） |
| `backend/webhook/llm/factory.py` | `create_activity_tagger()` 工廠函式 |
| `scripts/llm_tagging_experiment.py` | 離線實驗 CLI（`run` 輸出 CSV、`sample` 抽樣、`eval` 算 Precision／Recall） |
| `tests/test_activity_tagging.py` | 21 項離線單元測試（攔截網路連線，含 Lambda 隔離匯入驗證） |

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
