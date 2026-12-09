---
status: accepted
---

# LLM 分成供應商層（LLMClient）和任務層，供應商只實作一次

每個用到 LLM 的任務（活動查詢解析、補標籤、推播文案，之後的海報辨識）原本各自寫一套 Azure 和 Gemini 實作，類別數是「任務數 × 供應商數」，而且每一套都重複「建立 SDK 用戶端 → 送 prompt 與 schema → 驗證回傳」。改成兩層：`llm/client.py` 的 `LLMClient.structured(instructions, input, schema)` 由 `azure_client.py`、`gemini_client.py` 各實作一次；任務類別（`ActivityQueryParser`、`ActivityTagger`）只持有一個 `LLMClient`，只決定 prompt、schema 和參數（逾時、輸出上限）（#50）。

新增任務不用再寫供應商程式，新增供應商不用改任務；任務的測試用假的 `LLMClient` 就能寫，不用 mock 各家 SDK。推播文案（#27）的 `ActivityPushWriter` 也改成同樣結構，三個任務共用兩個 `LLMClient`。代價是各任務對同一家供應商的請求參數要透過 `create_llm_client()` 的共同參數表達，供應商專屬的選項（例如 Azure 的 `reasoning_effort`）由不支援的一方忽略。
