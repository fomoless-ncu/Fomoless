# shared：共用資料格式

所有模組對「活動資料」的唯一標準。**修改欄位或標籤請發 PR，並在群組通知所有組。**

| 檔案 | 用途 |
| --- | --- |
| `models.py` | `Event` 資料模型（一筆 = 一個場次）、標籤目錄 `TAG_CATALOG`、學習護照類別、Gemini 用的 `PosterExtraction` |
| `privacy.py` | 共用的 `redact_pii()` 個資遮罩與 `contains_pii()` 偵測規則，供活動匯入、Query 與 Push 使用 |
| `sample_events.json` | 16 筆假場次（2026-11、12 月），含名額、學習護照與軟實力時數，開發時當假資料庫 |
| `seed.py` | 把假活動寫進 DynamoDB（dev 或本機 DynamoDB Local） |
| `import_portal.py` | 把 Portal 爬蟲 JSON 轉成 `Event` 匯入 DynamoDB，可順便刪掉假資料；`upsert_events()` 也給匯入 Lambda 用 |
| `Makefile`、`build_layer.py` | `sam build` 時把白名單模組打包成 `SharedPythonLayer`，給 Lambda `import shared.*`（見 [docs/ingest.md](../docs/ingest.md#打包)） |

## 各組怎麼用

**爬蟲、電算中心 API 轉接器：產生場次**

```python
from datetime import datetime
from shared.models import Event, HourEntry, RegistrationMethod, Source, make_event_id

event = Event(
    event_id=make_event_id(Source.CRAWLER_PORTAL, session_url),  # 同一場次永遠同 id，可去重
    activity_id="A0001",                       # 同一活動的場次共用
    title="115-1學期客家學院週會",
    host="客家學院",
    start_at=datetime.fromisoformat("2026-11-10T10:00:00+08:00"),      # 一定要帶時區
    location="客家學院1樓國際會議廳",
    registration_method=RegistrationMethod.PORTAL,
    capacity=120, registered_count=120,
    learning_passport_hours=[HourEntry(category="院週會", hours=2)],  # 會自動加入「院週會」標籤
    soft_skill_hours=[HourEntry(category="批判思考", hours=0.66)],
    tags=["講座"],                              # 只能從 TAG_CATALOG 選
    source=Source.CRAWLER_PORTAL,
    source_url=session_url,
)
print(event.is_full)  # True
```

格式不對會丟出 `ValidationError`，訊息會說哪個欄位有問題。

**AI 海報辨識：讓 Gemini 照格式輸出**

```python
from shared.models import PosterExtraction, TAG_CATALOG

schema = PosterExtraction.model_json_schema()   # 當作 Gemini 的 response schema
result = PosterExtraction.model_validate_json(gemini_response_text)
```

Prompt 裡要列出 `TAG_CATALOG` 的標籤，請 Gemini 只能從中選。結果存成 `status=draft`，等主辦方確認後才改成 `published`。

**資料庫組：存取 DynamoDB**

```python
table.put_item(Item=event.to_dynamo_item())          # 寫入
event = Event.from_dynamo_item(resp["Item"])          # 讀出
```

`to_dynamo_item()` 會自動處理時間格式、Decimal 轉換、省略空值，並帶上 `month`、`categories`。

**LINE Bot、Discord Bot、前端：先用假資料**

```python
from shared.models import load_sample_events, CATEGORY_LABELS

for e in load_sample_events():
    print(e.start_at, e.title, [CATEGORY_LABELS[c] for c in e.categories])
```

前端可以直接讀 `sample_events.json` 當假 API 回應。

## 重要規則

| 規則 | 原因 |
| --- | --- |
| 時間一律帶時區，存成 `+08:00` | 依月份查詢用字串比對時間，格式不一致會查不到 |
| 標籤只能從 `TAG_CATALOG` 選 | 學生訂閱靠標籤配對，自創標籤不會被推播 |
| `event_id` 用 `make_event_id()` 產生 | 同一場次重複爬到時會覆寫，不會出現兩筆 |
| 一筆資料 = 一個場次 | 同一活動的多個場次各自一筆，用 `activity_id` 關聯 |
| 學習護照類別用 `LEARNING_PASSPORT_CATEGORIES` 的名稱 | 才會自動變成訂閱標籤；正式清單待電算中心提供 |
| AI 和擴充功能產生的資料先存 `draft` | 人工確認後才 `published`，草稿不會出現在查詢和推播 |

## Lambda 共用套件

`template.yaml` 的 `SharedPythonLayer` 依 `build_layer.py` 的 `LAYER_MODULES` 白名單打包共用模組，掛在 webhook 和匯入 Lambda 上。來源仍以本目錄為準，不另存一份程式碼；`build_layer.py` 僅於建置時複製到產物目錄。新增 Layer 模組時，請更新 `LAYER_MODULES` 白名單。

```python
from shared.privacy import contains_pii, redact_pii

text = redact_pii(description)
has_contact = contains_pii(ai_reason)
```

Query 在 `app.respond_to_text()` 呼叫 provider 前遮蔽使用者文字；Push 在 `push_service.py` 準備模型輸入時遮蔽公開欄位，並用 `contains_pii()` 驗證 AI 文案。兩個流程共用同一份 `_PATTERNS`，規則只需修改一處。其他程式直接呼叫 Query provider 時，應先使用共用函式處理輸入。

完整建置沿用 `sam build --config-env dev`，需要 Docker；僅建置 Layer 可執行 `sam build SharedPythonLayer --config-env dev`。`models.py` 所需的 Pydantic 由函式依賴提供。更多打包與測試說明見 [AI Push Writer](../docs/ai-push-writer.md)。

## 寫入假資料

```bash
# 本機 DynamoDB Local（不需 AWS 帳號）
docker run -d -p 8000:8000 amazon/dynamodb-local
python -m shared.seed --table fomoless-dev-events --local --create

# AWS dev 資料表（管理員）
python -m shared.seed --table fomoless-dev-events
```

## 匯入真實 Portal 資料

```bash
# 先 dry-run：只轉換、印出成功／跳過筆數，不連 AWS
python -m shared.import_portal output/portal_activities.json --dry-run

# 匯入 dev，並刪掉 sample_events.json 的 16 筆假資料（管理員）
python -m shared.import_portal output/portal_activities.json --table fomoless-dev-events --delete-samples
```

- 轉換失敗的資料記 warning 並跳過，不會中斷整批。
- `description` 寫入前會用 `shared/privacy.py` 遮蔽信箱、電話、分機、承辦人稱謂。
- `event_id` 由爬蟲的 `pk` 固定產生，重跑只會覆寫，不會重複。
- 假資料依 `event_id` 刪除（假資料裡也有 `crawler_portal` 來源，不能用來源判斷）。
- 名稱含 `prod` 的資料表要加 `--allow-prod` 才能寫入。
- 完整爬蟲 JSON 可能含個資，**不要 commit**。
