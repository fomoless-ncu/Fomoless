# FomoLess 使用者訂閱資料庫設計文件

- **目標路徑**：`docs/user-subscription-design.md`
- **資料庫服務**：AWS DynamoDB（獨立新表，On-Demand 計費模式）
- **核心設計目標**：支援「依使用者查訂閱」與「推播時依標籤反查訂閱者」，支援 **LINE** 與 **Discord** 雙推播管道，全程使用 `Query` / `GetItem`，避免全表 `Scan`。

---

## 1. 資料表策略與主鍵設計

### 1.1 建表決策：建立獨立新表
建立獨立資料表 **`FomoLess-UserSubscriptions`**，不與活動資料表（`Events`）混用：
- **責任與權限隔離**：使用者訂閱與推播平台識別碼（`line_id`、`discord_id`）屬於個人設定與通知狀態，獨立建表可縮小 IAM 存取權限範圍，避免活動爬蟲批次寫入影響訂閱查詢。
- **獨立擴展與監控**：活動資料以讀取為主、寫入集中在爬蟲排程；使用者訂閱的讀寫模式與生命週期完全不同，分表更利於觀察指標與調整索引。

### 1.2 單表多實體設計（Single-Table Pattern）
由於 DynamoDB 的 GSI 鍵值僅支援純量型態（`String`、`Number`、`Binary`），無法直接對 `List` 或 `String Set` 建立索引，因此將單一使用者的資料拆分為兩種 Item，共用同一個 `PK`：

| 實體類型 | Partition Key (`PK`) | Sort Key (`SK`) | 說明 |
| :--- | :--- | :--- | :--- |
| **使用者主檔** | `USER#<user_id>` | `PROFILE` | 儲存 LINE / Discord 綁定狀態、推播總開關、推播頻率 |
| **單一標籤訂閱** | `USER#<user_id>` | `SUB#<tag>` | 每個訂閱標籤一筆 Item，供 `GSI1` 依標籤反查訂閱者 |

---

## 2. 欄位定義與預設值

所有時間欄位統一採用 **ISO 8601 含時區格式**（例如：`2026-12-05T00:00:00+08:00`）。

### 2.1 使用者主檔（`SK = "PROFILE"`）

| 欄位名稱 | 資料型別 | 必填 | 預設值 | 說明與範例 |
| :--- | :--- | :---: | :--- | :--- |
| `PK` | `string` | 是 | — | 分區鍵：`USER#<user_id>`（系統產生之 UUID v4） |
| `SK` | `string` | 是 | `"PROFILE"` | 排序鍵：固定字串 `"PROFILE"` |
| `entity_type` | `string` | 是 | `"PROFILE"` | 實體類型識別 |
| `user_id` | `string` | 是 | — | 系統內部唯一使用者 ID（UUID v4） |
| `line_id` | `string \| null` | 是 | `null` | LINE Messaging API 提供的 `userId`（明文，如 `"U4af4980629..."`）；未綁定或遭封鎖時為 `null` |
| `discord_id` | `string \| null` | 是 | `null` | Discord User Snowflake ID（明文，如 `"284910293847561984"`）；未綁定或解除綁定時為 `null` |
| `notifications_enabled` | `boolean` | 是 | `true` | 推播總開關（當 `line_id` 與 `discord_id` 皆為 `null` 時不發送） |
| `notification_frequency` | `string` | 是 | `"weekly"` | 推播頻率，支援 `"weekly"`（每週）、`"monthly"`（每月） |
| `GSI2PK` | `string`（選填屬性） | 否 | 屬性省略 | 稀疏索引鍵：`LINE#<line_id>`，僅在 `line_id` 非 `null` 時寫入，為 `null` 時移除此屬性 |
| `GSI3PK` | `string`（選填屬性） | 否 | 屬性省略 | 稀疏索引鍵：`DISCORD#<discord_id>`，僅在 `discord_id` 非 `null` 時寫入，為 `null` 時移除此屬性 |
| `created_at` | `string` | 是 | 建立當下時間 | 帳號建立時間（ISO 8601） |
| `updated_at` | `string` | 是 | 建立當下時間 | 最後更新時間（ISO 8601） |

### 2.2 單一標籤訂閱（`SK = "SUB#<tag>"`）

| 欄位名稱 | 資料型別 | 必填 | 預設值 | 說明與範例 |
| :--- | :--- | :---: | :--- | :--- |
| `PK` | `string` | 是 | — | 分區鍵：`USER#<user_id>` |
| `SK` | `string` | 是 | — | 排序鍵：`SUB#<tag>`，例：`SUB#餐點`、`SUB#AI／科技` |
| `GSI1PK` | `string` | 是 | — | `GSI1` 分區鍵：`TAG#<tag>`，例：`TAG#餐點` |
| `GSI1SK` | `string` | 是 | — | `GSI1` 排序鍵：`FREQ#<notification_frequency>#USER#<user_id>` |
| `entity_type` | `string` | 是 | `"SUBSCRIPTION"` | 實體類型識別 |
| `user_id` | `string` | 是 | — | 系統內部唯一使用者 ID |
| `tag` | `string` | 是 | — | 訂閱標籤關鍵字，必須為 `TAG_CATALOG` 的 Key |
| `category` | `string` | 是 | — | 對應 `TAG_CATALOG[tag]` 的內部分類（如 `"FREE_PERKS"`） |
| `line_id` | `string \| null` | 是 | `null` | 冗餘投影欄位，供推播查詢直接取得 LINE 發送對象 |
| `discord_id` | `string \| null` | 是 | `null` | 冗餘投影欄位，供推播查詢直接取得 Discord 發送對象 |
| `notifications_enabled` | `boolean` | 是 | `true` | 冗餘投影欄位，同步自 `PROFILE` |
| `notification_frequency` | `string` | 是 | `"weekly"` | 冗餘投影欄位，同步自 `PROFILE` |
| `created_at` | `string` | 是 | 訂閱當下時間 | 訂閱建立時間（ISO 8601） |
| `updated_at` | `string` | 是 | 訂閱當下時間 | 最後更新時間（ISO 8601） |

> **一致性維護策略**：當使用者變更 `notification_frequency`、`notifications_enabled`、`line_id` 或 `discord_id` 時，後端先以 `PK = USER#<user_id>` 查出所有項目，再透過 `TransactWriteItems`（或 `BatchWriteItem`）同步更新 `PROFILE` 與所有 `SUB#*` 項目（每位使用者平均僅 5 個標籤，單次寫入上限遠低於 DynamoDB 交易上限 100 筆）。

---

## 3. 索引規劃與存取模式

### 3.1 索引結構總覽

| 索引名稱 | Partition Key (PK) | Sort Key (SK) | Projection（投影屬性） | 用途與特性 |
| :--- | :--- | :--- | :--- | :--- |
| **主表 (`Base Table`)** | `PK`: `USER#<user_id>` | `SK`: `PROFILE` 或 `SUB#<tag>` | `ALL` | 查詢單一使用者設定與完整訂閱清單、新增/刪除訂閱 |
| **`GSI1` (`TagSubscriptionIndex`)** | `GSI1PK`: `TAG#<tag>` | `GSI1SK`: `FREQ#<notification_frequency>#USER#<user_id>` | `INCLUDE`（`user_id`, `line_id`, `discord_id`, `notifications_enabled`, `tag`, `category`） | 週期推播時依標籤與推播頻率撈取所有訂閱者與雙管道發送 ID |
| **`GSI2` (`LineUserIndex`)** | `GSI2PK`: `LINE#<line_id>`（稀疏鍵） | `GSI2SK`: `PROFILE` | `KEYS_ONLY`（含主表 `PK`、`SK`） | LINE Webhook 收到封鎖或指令時反查使用者；未綁定者不寫入 `GSI2PK` |
| **`GSI3` (`DiscordUserIndex`)** | `GSI3PK`: `DISCORD#<discord_id>`（稀疏鍵） | `GSI3SK`: `PROFILE` | `KEYS_ONLY`（含主表 `PK`、`SK`） | Discord Bot 指令或 DM 發送失敗時反查使用者；未綁定者不寫入 `GSI3PK` |

### 3.2 存取模式對照表

| 編號     | 存取場景                                   | 查詢目標 | 操作方式                 | Key Condition / 條件式                                                                                                                                 |
|:---------|:-------------------------------------------|:---------|:-------------------------|:-------------------------------------------------------------------------------------------------------------------------------------------------------|
| **AP-1** | 查詢某位使用者的設定與所有訂閱標籤         | 主表     | `Query`                  | `PK = "USER#<user_id>"`（若僅需訂閱列表則加 `begins_with(SK, "SUB#")`）                                                                                |
| **AP-2** | 週期推播時找出訂閱某標籤的所有人           | `GSI1`   | `Query`                  | `GSI1PK = "TAG#<tag>"` AND `begins_with(GSI1SK, "FREQ#weekly#")`，Filter：`notifications_enabled = true AND (line_id <> :null OR discord_id <> :null)` |
| **AP-3** | 使用者新增或取消單一標籤訂閱               | 主表     | `PutItem` / `DeleteItem` | `PK = "USER#<user_id>"`, `SK = "SUB#<tag>"`                                                                                                            |
| **AP-4** | LINE Webhook 收到封鎖事件時反查使用者      | `GSI2`   | `Query`                  | `GSI2PK = "LINE#<line_id>"`                                                                                                                            |
| **AP-5** | Discord Bot 指令或 DM 無法傳送時反查使用者 | `GSI3`   | `Query`                  | `GSI3PK = "DISCORD#<discord_id>"`                                                                                                                      |
| **AP-6** | 查詢某位使用者在特定「大區塊」下的所有訂閱 | 主表     | `Query`                  | `PK = "USER#<user_id>"` AND `begins_with(SK, "SUB#職涯成長:")`                                                                                         |

---

## 4. 個資保護與生命週期管理

1. **最小化蒐集原則**：
   - `line_id`（LINE Messaging API Channel 專屬識別碼，`U` 開頭 33 字元字串）與 `discord_id`（Discord User Snowflake ID，17～19 位數字字串）皆採用 **明文儲存**，兩者皆為平台內部識別碼，無法直接反推使用者的電子郵件、電話或現實聯絡方式。
   - **明確不儲存**使用者真實姓名、LINE 顯示暱稱、Discord 使用者名稱（Username / Global Name）、大頭貼網址、學號或個人 Email。
2. **管道封鎖或無法傳送（LINE `unfollow` / Discord DM 關閉）**：
   - **LINE 封鎖官方帳號（`unfollow` Webhook）**：透過 `GSI2`（`GSI2PK = "LINE#<line_id>"`）定位 `USER#<user_id>`，將 `PROFILE` 與所有 `SUB#*` 項目的 `line_id` 設為 `null`，並移除 `GSI2PK` 屬性使其自動脫離稀疏索引。
   - **Discord 封鎖機器人或關閉私訊**：透過 `GSI3`（或已知 `user_id`）定位使用者，將 `PROFILE` 與所有 `SUB#*` 項目的 `discord_id` 設為 `null`，並移除 `GSI3PK` 屬性使其自動脫離稀疏索引。
   - **多管道獨立降級**：若使用者同時綁定 LINE 與 Discord，其中一個管道失效時僅清除該管道欄位，另一管道仍正常推播；若 `line_id` 與 `discord_id` 皆變為 `null`，則同步將 `notifications_enabled` 設為 `false`，並保留 `SUB#*` 標籤偏好以便日後重新綁定恢復。
3. **解除訂閱與刪除資料**：
   - **取消單一標籤**：直接對主表執行 `DeleteItem(PK="USER#<user_id>", SK="SUB#<tag>")`，DynamoDB 會自動同步刪除 `GSI1` 對應紀錄。
   - **完全退訂／刪除帳號**：以 `Query(PK="USER#<user_id>")` 取得該使用者所有 Item（`PROFILE` + 全部 `SUB#*`），並以 `BatchWriteItem` 執行實體刪除（Hard Delete）。

---

## 5. 與 `Event` 及 `TAG_CATALOG` 的關聯

### 5.1 單一真實來源（Single Source of Truth）
使用者訂閱標籤與活動標籤統一引用後端定義的 `TAG_CATALOG: dict[str, Category]`（涵蓋學習護照時數 `CREDIT_HOURS`、福利 `FREE_PERKS`、職涯成長 `CAREER`、娛樂與其他 `ENTERTAINMENT_OTHER`、活動形式 `FORMAT` 與社團性質 `CLUB` 六大內部分類）：
- **寫入驗證**：前端訂閱介面僅渲染 `TAG_CATALOG.keys()` 提供的合法選項；後端接收訂閱請求時強制驗證 `tag in TAG_CATALOG`，並自動帶入對應的 `Category` 字串存入 `category` 欄位，杜絕同義詞或無效標籤。
- **推播媒合與雙管道發送流程**：
  1. 排程器（EventBridge + Lambda）於每週（或每月）執行推播任務，從 `Events` 表取得該週期內開放報名的新增／即將開始活動，萃取出所有活動包含的不重複 `tags` 集合。
  2. 針對每個 `tag`，對 `GSI1` 執行一次 `Query`（`GSI1PK = "TAG#<tag>"` 且 `begins_with(GSI1SK, "FREQ#weekly#")`）。
  3. 推播 Worker 在記憶體中以 `user_id` 為 Key 聚合命中的活動清單（`dict[user_id, set[event_id]]`），並依據該使用者的 `line_id`（非 `null` 時發送 LINE Flex Message）與 `discord_id`（非 `null` 時發送 Discord DM Embed）分派通知，確保同一活動若同時符合多個訂閱標籤，只會合併在單一週報訊息中發送一次。

---

## 6. 讀寫量與費用粗估

### 6.1 估算基準與假設
- **計費模式**：AWS DynamoDB **On-Demand**（參考東京區域 `ap-northeast-1` 定價：讀取 `$0.285 / 百萬 RRU`、寫入 `$1.425 / 百萬 WRU`、儲存 `$0.285 / GB-月`）。
- **使用者規模**：500 人；平均每人訂閱 **5 個標籤**。
- **資料筆數與大小**（納入 `discord_id` 欄位後）：
  - `PROFILE`：500 筆（每筆約 `210 Bytes`）
  - `SUB#*`：`500 × 5 = 2,500` 筆（每筆約 `270 Bytes`）
  - 總儲存量：`(500 × 210 + 2,500 × 270) ≈ 780 KB`（`< 0.001 GB`）。
- **標籤命中率與推播頻率**：
  - `TAG_CATALOG` 約 29 個標籤；假設每週推播涵蓋約 **25 個活躍標籤**。
  - 各標籤平均對應 **10% 使用者**（`500 × 10% = 50` 人／標籤）。
  - 每次 `GSI1` Query 回傳 50 筆投影項目（含 `discord_id` 後每筆約 `185 Bytes`，單次 Query 回傳資料量約 `9.25 KB`，Eventually Consistent 讀取消耗 `2 RRU`）。

### 6.2 吞吐量與月費用試算

| 項目 | 計算方式 | 每月用量 | 預估月費用 (USD) |
| :--- | :--- | :--- | :--- |
| **資料儲存空間** | `780 KB`（含主表與 `GSI1`、`GSI2`、`GSI3` 索引空間約 `1.8 MB`） | `~0.0018 GB` | `< $0.01`（免費額度 25 GB 內） |
| **每週推播讀取 (`GSI1`)** | 單次 Query 讀取 `9.25 KB`（Eventually Consistent 消耗 `2 RRU`）<br>`25 個標籤 × 2 RRU × 4.33 週` | `~217 RRU` | `< $0.0001` |
| **使用者查詢與異動** | 假設每月 100 位使用者修改訂閱或綁定管道 2 次（每次 `1 RRU` + 主表與索引共 `4 WRU`） | `200 RRU` + `800 WRU` | `< $0.0015` |
| **初期建置寫入（一次性）** | 500 筆 `PROFILE`（含 `GSI2`、`GSI3`）+ 2,500 筆 `SUB#*`（含 `GSI1`） | `6,500 WRU`（首月） | `~$0.0093`（首月一次性） |
| **每月總計** | — | **`~417 RRU` / `~800 WRU`** | **`< $0.01 / 月`**（趨近於 $0） |