# AGENTS.md：FomoLess 開發規則

給 AI agent（Claude Code、Codex、Cursor、Copilot）和組員看的專案規則。動手前先讀完。
名詞定義見 `GLOSSARY.md`，架構決策見 `docs/adr/`，協作流程見 `docs/collaboration.md`。

> 原則：**能用機器檢查的規則，就寫成 lint、型別、測試或 CI**，這份文件只寫機器檢查不到的專案慣例。
> 同一個錯誤出現第二次，就把它變成檢查，不要只在這裡多加一行。（參考 [pstack](https://github.com/cursor/plugins/tree/main/pstack)）

**語言**：回覆、註解、文件、PR 標題與說明一律用繁體中文；程式碼識別字和分支上的 commit 訊息用英文（見「工作流程」）。

## 指令

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest                      # 在 repo 根目錄跑，不要用 python -m pytest（CI 用的是 pytest）
ruff check --fix . && ruff format .   # lint＋格式化，設定在 pyproject.toml
mypy                        # 型別檢查
cfn-lint template.yaml      # 有改 template.yaml 才需要
```

發 PR 前以上都要通過。CI 會跑同樣的檢查，沒過不能合併。

## 專案地圖

| 位置 | 內容 | 部署到 |
| --- | --- | --- |
| `backend/webhook/` | LINE Webhook：簽章驗證 → 意圖路由 → LLM 解析 → 活動搜尋 → 回覆 | Lambda `line-webhook` |
| `backend/webhook/llm/` | LLM 與決策模型（Azure／Gemini／Jev）的介面與實作 | 同上 |
| `backend/ingest/` | S3 上傳的爬蟲 JSON → 轉換 → upsert 到 DynamoDB | Lambda `ingest` |
| `backend/submission/` | 主辦方投稿 API：文案／海報 → AI 預填 → 草稿 → 送審（`docs/host-submission.md`） | Lambda `submission-api` |
| `shared/` | 共用：`Event` 模型、個資遮蔽、Portal 轉換、匯入 | `SharedPythonLayer`（白名單見 `shared/build_layer.py`） |
| `crawler/` | Portal 爬蟲，在組員電腦執行，只上傳 JSON 到 S3 | 不部署 |
| `frontend/` | LIFF 網頁（純 HTML／CSS／JS） | 尚未部署 |
| `template.yaml` | 所有 AWS 資源（SAM） | CI/CD |
| `tests/` | pytest；`tests/fixtures/` 放測試資料 | 不部署 |
| `scripts/` | 一次性或手動執行的工具（評估、實驗） | 不部署 |

## 硬性規則

| 規則 | 為什麼 | 由誰強制 |
| --- | --- | --- |
| 測試不連網路、不連真的 AWS、不呼叫真的 LLM | CI 沒有金鑰；測試要快、要穩定 | 測試（moto、mock）＋ review |
| 金鑰一律用 `get_secret()` 讀 Parameter Store，不寫進程式、`env.json`、log | repo 是公開的 | review |
| log 只記意圖、筆數、錯誤類型，**不記使用者原文、活動內文、錯誤訊息全文** | 個資；錯誤訊息可能夾帶請求內容 | 測試（`caplog`）＋ review |
| 時間一律帶時區（`+08:00`），沒有時區的時間視為錯誤 | DynamoDB 用字串比大小，混用時區會查錯 | `Event` 驗證 |
| 標籤只能來自 `shared/models.py` 的 `TAG_CATALOG` | 訂閱存的是標籤名稱，自創標籤配對會失效 | `Event` 驗證、測試 |
| 寫入 DynamoDB 的活動一律經過 `Event` 模型驗證 | 單一資料格式，下游不用各自防呆 | 程式結構 |
| **一筆資料＝一個場次**：同一活動的多個場次共用 `activity_id`，查詢時再合併；不要改成「一筆一個活動＋sessions 清單」 | DynamoDB 不能對清單裡的欄位建索引，GSI `month-start_at-index` 會失效 | review |
| LINE webhook 一律回 200，失敗只記 log；簽章不符才回 400 | 回其他錯誤碼 LINE 會重送，學生收到重複回覆 | 測試＋ review |
| DynamoDB `query` 要處理分頁（`LastEvaluatedKey`） | 一次最多回 1 MB，資料變多會默默漏資料 | review |
| webhook 用到 `shared` 的新模組時，要加進 `shared/build_layer.py` 的白名單 | 沒打包進 Layer，部署後 import 會失敗 | CI 打包 Layer（之後加部署後煙霧測試） |
| 外部服務失敗要有退路，學生一定收得到回覆 | 回覆有 reply token 時限，LLM 會逾時 | 測試 |
| 新增環境變數或部署參數，同步更新 `template.yaml`、`env.json.example`、文件 | 本機和雲端的設定要一致 | review |

## 設計原則

挑選自 pstack，改寫成這個專案的例子：

- **最小改動，先刪再加**：能刪就不加；只有一個呼叫者的包裝函式直接合併掉。不要為了「以後可能用到」加抽象層。
- **先定資料形狀**：寫邏輯前先定好 Pydantic 模型或資料結構。例如查詢條件是 `ActivityQuery`，LLM 輸出一律是結構化 schema，不解析自由文字。
- **在邊界驗證，內部信任型別**：LINE 訊息、爬蟲 JSON、LLM 輸出、環境變數都在進來的地方解析驗證；內部的商業邏輯寫成純函式（例如 `is_registration_open(event, now)`），容易測試。
- **用結構表達領域，不要散落的 if**：對照表、列舉、模型取代一長串條件判斷（例如 `PERIOD_LABELS`、`TAG_CATALOG`）。
- **操作要冪等**：重跑、重試、中途失敗都要收斂到同一個結果（例如 `upsert_events()`、S3 匯入重試）。
- **事實由程式填，LLM 只做判斷或寫文案**：時間、地點、時數、網址從資料庫來，LLM 不產生事實。
- **修根本原因**：防呆只有在「那個狀態本來就可能合法出現」時才算修好；同一個前提連續兩次修不好，回頭檢查前提。
- **測試行為，不測實作**：斷言使用者看得到的結果（回覆內容、查到的活動），不斷言內部呼叫順序。
- **證明它能動**：用真實結果驗證（跑過的指令、實際的回覆、實測的數字），不要只說「應該可以」或「能編譯」。

## 寫 LLM 功能

- 輸入輸出都用 Pydantic 模型，供應商用結構化輸出（schema），不解析自由文字。
- 送給外部模型前先遮蔽個資（`shared/privacy.py`），不送 LINE userId。
- 欄位預設值用 `None` 不用 `False`：Azure 會把非 null 的 default 送進 schema。
- 便宜的判斷先做：規則 → Jev（決策模型）→ LLM。不是每則訊息都需要 LLM。
- 失敗、逾時、驗證不過都要有退路，並有測試。
- 準確率要附數字：用標好答案的資料評估（例如 `scripts/jev_eval.py`），不要憑感覺。

## 工作流程

1. 每個任務一張 issue（範本「開發任務」），指派負責人。
2. 從最新的 `develop` 開分支：`feature/`、`fix/`、`chore/`、`docs/`、`refactor/`。
3. 分支上的 commit 用 Conventional Commits，一行英文：`feat: add open-registration query`。
4. **PR 標題**用「英文前綴: [任務代號] 中文說明」：`feat: [LB-6] 查詢開放報名中與新上架的活動`。沒有對應 issue 時可以省略任務代號。repo 設定 squash 一律用 PR 標題，所以 develop 上只會留下 PR 標題，分支上的 commit 不會留下。dependabot 的英文標題是例外。
5. PR 發到 `develop`，照範本填。說明第一行：完成整張 issue 寫 `Closes #issue`，只做一部分（例如追蹤 issue 拆成多個 PR）寫 `Refs #issue`，避免第一個 PR 合併就提早關掉 issue。PR 盡量在 400 行以內，大功能拆小。
6. PR 說明要寫：做了什麼、為什麼、**怎麼驗證的**（跑了哪些指令、結果是什麼）、跟其他 PR 或 issue 的關係。
7. 1 人 approve 後 squash merge；合併到 `develop` 會自動部署 dev。

## 審查清單

- 有沒有違反上面的硬性規則？
- 有沒有附測試？測試測的是行為嗎？失敗與邊界情況有沒有測？
- 會不會影響其他模組或開著的 PR？（共用檔案：`app.py`、`shared/models.py`、`template.yaml`、`llm/factory.py`）
- 部署後會不會壞？（Layer 白名單、環境變數、IAM 權限）
- 有沒有可以刪掉的程式？
- 文件、`GLOSSARY.md`、`env.json.example` 有沒有同步？

## 不要做的事

- 不要 commit 金鑰、`env.json`、完整爬蟲 JSON、cookie。
- 不要在測試裡打真的 API，也不要為了讓測試通過去改測試的意圖。
- 不要直接 push 到 `develop` 或 `main`，不要 force-push 別人的分支。
- 不要手動 `sam deploy` 到 dev／prod，只由 CI/CD 部署（手動部署會讓環境跟 repo 不一致）。
- 不要在沒討論的情況下改 `TAG_CATALOG` 的名稱或刪標籤（訂閱資料存的就是名稱）。
- 不要加沒有用到的參數、設定或抽象層。
- 不要提到比賽決賽，也不要拿它當排程、合併時機或優先順序的理由：專案沒有決賽行程，一律照正常 sprint 進行。
