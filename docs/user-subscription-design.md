# FomoLess 使用者訂閱資料庫設計文件

此設計文件以 AWS DynamoDB 作為資料庫，並以 LINE + Discord 作為推播方式進行設計。
估價僅供參考。

> **目前的實作（#136，`shared/users.py`）和下面設計不同的地方**
>
> - **反查 LINE 使用者**：不用 `GSI2`，改用一筆對照項 `PK=LINE#<line_id>`、`SK=LINK`、`user_id`。GSI 是最終一致，同一個人連續送出兩次可能建出兩個帳號；對照項可以用條件寫入保證只有一個，讀取也是強一致。
> - **儲存訂閱**：不先查差集，每次交易直接寫滿 36 個訂閱鍵（有選就 `Put`、沒選就 `Delete`），重送結果相同。因此 `SUB#*` 不記 `created_at`。
> - **封鎖官方帳號**：只在全部項目寫入 `expires_at`，不改 `notifications_enabled`。推播本來就會跳過有 `expires_at` 的人，解除封鎖後才不會把使用者自己關掉的推播打開。
> - **收藏活動（#139）**：`PK=USER#<user_id>`、`SK=FAV#<event_id>`、`GSI1PK=EVENT#<event_id>`，活動開始 30 天後自動刪除。活動前一天 18:00 由 `event_reminders.py` 推播，一個人一天最多一則；提醒過就移除 `GSI1PK`，同一場不會再提醒。和每週推播用同一個開關 `PushEnabled`（預設關閉），也遵守使用者自己的推播開關。
> - **Discord**：還沒做，資料表先不建 `GSI3`，也沒有 `discord_id`。

---

## 1. 資料表策略與主鍵設計

### 1.1 建表決策：建立獨立新表
建立獨立資料表 **`fomoless-${Stage}-users`**（命名對齊現有活動表 `fomoless-${Stage}-events`，依 `dev` / `prod` 環境隔離），不與活動資料表混用：
- **責任與權限隔離**：使用者訂閱與推播平台識別碼（`line_id`、`discord_id`）屬於個人設定與通知狀態，獨立建表可縮小 IAM 存取權限範圍，避免活動爬蟲批次寫入影響訂閱查詢。
- **獨立擴展與監控**：活動資料以讀取為主、寫入集中在爬蟲排程；使用者訂閱的讀寫模式與生命週期完全不同，分表更利於觀察指標與調整索引。

### 1.2 單表多實體設計（Single-Table Pattern）
由於 DynamoDB 的 GSI 鍵值僅支援純量型態（`String`、`Number`、`Binary`），無法直接對 `List` 或 `String Set` 建立索引，因此將單一使用者的資料拆分為兩種 Item，共用同一個 `PK`：

| 實體類型 | Partition Key (`PK`) | Sort Key (`SK`) | 說明 |
| :--- | :--- | :--- | :--- |
| **使用者主檔** | `USER#<user_id>` | `PROFILE` | 儲存 LINE / Discord 綁定狀態、推播總開關、推播頻率 |
| **單一標籤訂閱** | `USER#<user_id>` | `SUB#<subscription_key>` | 每個訂閱鍵一筆 Item，供 `GSI1` 依訂閱鍵反查訂閱者 |

> **主鍵選用說明**：維持以系統內部 UUID v4（`user_id`）作為主鍵核心，使帳號模型不綁死單一推播平台，保有日後支援 LINE 與 Discord 獨立註冊、個別綁定與解除綁定的彈性。

---

## 2. 欄位定義與預設值

所有時間欄位統一採用 **ISO 8601 含時區格式**（例如：`2026-12-05T00:00:00+08:00`）。選填屬性無值時**直接省略（不寫入 `null`）**，查詢過濾統一使用 `attribute_exists(...)`。

### 2.1 使用者主檔（`SK = "PROFILE"`）

| 欄位名稱 | 資料型別 | 必填 | 預設值 | 說明與範例 |
| :--- | :--- | :---: | :--- | :--- |
| `PK` | `string` | 是 | — | 分區鍵：`USER#<user_id>`（系統產生之 UUID v4） |
| `SK` | `string` | 是 | `"PROFILE"` | 排序鍵：固定字串 `"PROFILE"` |
| `entity_type` | `string` | 是 | `"PROFILE"` | 實體類型識別 |
| `user_id` | `string` | 是 | — | 系統內部唯一使用者 ID（UUID v4） |
| `line_id` | `string` | 否 | 屬性省略 | LINE Messaging API 提供的 `userId`（明文，如 `"U4af4980629..."`）；未綁定時不寫入 |
| `discord_id` | `string` | 否 | 屬性省略 | Discord User Snowflake ID（明文，如 `"284910293847561984"`）；未綁定時不寫入 |
| `notifications_enabled` | `boolean` | 是 | `true` | 推播總開關（當 `line_id` 與 `discord_id` 皆不存在時不發送） |
| `notification_frequency` | `string` | 是 | `"weekly"` | 推播頻率；**v1 僅實作 `"weekly"`（每週）**，`"monthly"`（每月）為預留值 |
| `GSI2PK` | `string` | 否 | 屬性省略 | 稀疏索引分區鍵：`LINE#<line_id>`，僅在 `line_id` 存在時寫入 |
| `GSI2SK` | `string` | 否 | 屬性省略 | 稀疏索引排序鍵：固定字串 `"PROFILE"`，與 `GSI2PK` 同步寫入／移除 |
| `GSI3PK` | `string` | 否 | 屬性省略 | 稀疏索引分區鍵：`DISCORD#<discord_id>`，僅在 `discord_id` 存在時寫入 |
| `GSI3SK` | `string` | 否 | 屬性省略 | 稀疏索引排序鍵：固定字串 `"PROFILE"`，與 `GSI3PK` 同步寫入／移除 |
| `created_at` | `string` | 是 | 建立當下時間 | 帳號建立時間（ISO 8601） |
| `updated_at` | `string` | 是 | 建立當下時間 | 最後更新時間（ISO 8601） |
| `expires_at` | `number` | 否 | 屬性省略 | DynamoDB TTL 過期時間（Unix Epoch 秒數）；僅於所有有效推播管道均失效時寫入（失效當下 + 30 天），逾期由 DynamoDB 自動清除；恢復時移除 |

### 2.2 單一標籤訂閱（`SK = "SUB#<subscription_key>"`）

| 欄位名稱 | 資料型別 | 必填 | 預設值 | 說明與範例 |
| :--- | :--- | :---: | :--- | :--- |
| `PK` | `string` | 是 | — | 分區鍵：`USER#<user_id>` |
| `SK` | `string` | 是 | — | 排序鍵：`SUB#<subscription_key>`，例：`SUB#餐點`、`SUB#職涯成長:講座` |
| `GSI1PK` | `string` | 是 | — | `GSI1` 分區鍵：`TAG#<subscription_key>`，例：`TAG#餐點`、`TAG#職涯成長:講座` |
| `GSI1SK` | `string` | 是 | — | `GSI1` 排序鍵：`USER#<user_id>` |
| `entity_type` | `string` | 是 | `"SUBSCRIPTION"` | 實體類型識別 |
| `user_id` | `string` | 是 | — | 系統內部唯一使用者 ID |
| `subscription_key` | `string` | 是 | — | 訂閱鍵，必須屬於 36 個合法訂閱值之一（規則見第 5.1 節） |
| `created_at` | `string` | 是 | 訂閱當下時間 | 訂閱建立時間（ISO 8601） |
| `expires_at` | `number` | 否 | 屬性省略 | DynamoDB TTL 過期時間（Unix Epoch 秒數）；僅於所有有效推播管道均失效時寫入（失效當下 + 30 天），逾期由 DynamoDB 自動清除；恢復時移除 |

> **單一真相來源設計**：`SUB#*` 不重複存放 `line_id`、`discord_id`、`notifications_enabled` 與 `notification_frequency`。使用者修改推播設定或綁定／解綁管道時，只需單筆 `UpdateItem` 更新 `PROFILE`，避免跨項目同步問題與寫入放大；週期推播時先以 `GSI1` 聚合命中的 `user_id`，再以 `BatchGetItem` 批次讀取對應 `PROFILE` 驗證開關、頻率與發送管道。

---

## 3. 索引規劃與存取模式

### 3.1 索引結構總覽

| 索引名稱 | Partition Key (PK) | Sort Key (SK) | Projection（投影屬性） | 用途與特性 |
| :--- | :--- | :--- | :--- | :--- |
| **主表 (`Base Table`)** | `PK`: `USER#<user_id>` | `SK`: `PROFILE` 或 `SUB#<subscription_key>` | `ALL` | 查詢單一使用者設定與完整訂閱清單、整批或單筆異動訂閱、推播時以 `BatchGetItem` 讀取 `PROFILE` |
| **`GSI1` (`TagSubscriptionIndex`)** | `GSI1PK`: `TAG#<subscription_key>` | `GSI1SK`: `USER#<user_id>` | `KEYS_ONLY`（含主表 `PK`、`SK`） | 週期推播時依訂閱鍵反查所有訂閱者 `PK`；亦供標籤改名／刪除時反查受影響訂閱 |
| **`GSI2` (`LineUserIndex`)** | `GSI2PK`: `LINE#<line_id>`（稀疏鍵） | `GSI2SK`: `PROFILE` | `KEYS_ONLY`（含主表 `PK`、`SK`） | LIFF 登入驗證或 LINE Webhook 收到事件時反查使用者；未綁定者不寫入 `GSI2PK`、`GSI2SK` |
| **`GSI3` (`DiscordUserIndex`)** | `GSI3PK`: `DISCORD#<discord_id>`（稀疏鍵） | `GSI3SK`: `PROFILE` | `KEYS_ONLY`（含主表 `PK`、`SK`） | Discord Bot 指令或 DM 發送失敗時反查使用者；未綁定者不寫入 `GSI3PK`、`GSI3SK` |

### 3.2 存取模式對照表

| 編號 | 存取場景 | 查詢目標 | 操作方式 | Key Condition / 條件與流程 |
| :--- | :--- | :--- | :--- | :--- |
| **AP-1** | 查詢某位使用者的設定與所有訂閱鍵 | 主表 | `Query` | `PK = "USER#<user_id>"`（若僅需訂閱列表則加 `begins_with(SK, "SUB#")`） |
| **AP-2** | 週期推播時找出訂閱某訂閱鍵的所有人並取得發送管道 | `GSI1` + 主表 | `Query` + `BatchGetItem` | ① `GSI1`：`GSI1PK = "TAG#<subscription_key>"` 取得命中使用者 `PK`<br>② 記憶體去重後，對主表以 `BatchGetItem(PK="USER#<user_id>", SK="PROFILE")` 取回主檔，篩選 `notifications_enabled == true`、`notification_frequency == "weekly"` 且存在 `line_id` 或 `discord_id` 者（若使用 DynamoDB Filter 則以 `attribute_exists(line_id) OR attribute_exists(discord_id)` 判斷） |
| **AP-3** | LIFF 整批儲存訂閱清單（`PUT /me/subscriptions`） | 主表 | `Query` + `TransactWriteItems` | 先以 `PK = "USER#<user_id>"` AND `begins_with(SK, "SUB#")` 查出現有訂閱，算出新增／移除差集後，以單次 `TransactWriteItems` 執行對應之 `Put`／`Delete`（合法訂閱鍵上限 36 個，低於 DynamoDB 單次交易 100 筆上限） |
| **AP-4** | 新增或取消單一訂閱鍵（選用／Bot 指令） | 主表 | `PutItem` / `DeleteItem` | `PK = "USER#<user_id>"`, `SK = "SUB#<subscription_key>"` |
| **AP-5** | LIFF 驗證或 LINE Webhook 依 `line_id` 反查使用者 | `GSI2` | `Query` | `GSI2PK = "LINE#<line_id>"` AND `GSI2SK = "PROFILE"` |
| **AP-6** | Discord Bot 指令或 DM 無法傳送時反查使用者 | `GSI3` | `Query` | `GSI3PK = "DISCORD#<discord_id>"` AND `GSI3SK = "PROFILE"` |

---

## 4. 個資保護與生命週期管理

1. **最小化蒐集原則**：
   - `line_id`（LINE Messaging API Channel 專屬識別碼，`U` 開頭 33 字元字串）與 `discord_id`（Discord User Snowflake ID，17～19 位數字字串）皆採用 **明文儲存**，兩者皆為平台內部識別碼，無法直接反推使用者的電子郵件、電話或現實聯絡方式。
   - **明確不儲存**使用者真實姓名、LINE 顯示暱稱、Discord 使用者名稱（Username / Global Name）、大頭貼網址、學號或個人 Email。
2. **管道封鎖或無法傳送（LINE `unfollow` / Discord DM 關閉）**：
   - **多管道獨立降級（尚有另一有效管道）**：若使用者同時綁定 LINE 與 Discord，當其中一個管道失效時，僅對 `PROFILE` 執行單筆 `UpdateItem` 移除失效管道的屬性與對應稀疏索引鍵（LINE 失效移除 `line_id`、`GSI2PK`、`GSI2SK`；Discord 失效移除 `discord_id`、`GSI3PK`、`GSI3SK`），不寫入 `expires_at`，另一管道仍正常推播。
   - **最後一個有效管道失效（保留識別碼 + 30 天 TTL）**：當使用者僅綁定單一管道（如 LINE 收到 `unfollow` Webhook，或最後一個有效管道失效）時，**保留該管道識別碼與稀疏索引鍵**（確保重新加入時可透過 `GSI2`／`GSI3` 找回原 `user_id`），將 `PROFILE` 的 `notifications_enabled` 設為 `false`，並以 `Query(PK="USER#<user_id>")` 查出 `PROFILE` 與所有 `SUB#*`，批次寫入 **`expires_at = 當前時間 + 30 天`（Unix Epoch 秒數）**。
   - **30 天內重新加入恢復（LINE `follow` Webhook 等）**：透過 `GSI2`／`GSI3` 找回原 `USER#<user_id>`，移除 `PROFILE` 與所有 `SUB#*` 的 `expires_at` 屬性，並將 `PROFILE` 的 `notifications_enabled` 恢復為 `true`，無縫還原原有訂閱清單。
   - **逾期自動清除與延遲防護**：超過 30 天未重新加入者，由資料表啟用的 **DynamoDB TTL（屬性 `expires_at`）** 自動清除 `PROFILE` 與所有 `SUB#*`，避免留下永久孤兒資料。由於 DynamoDB TTL 刪除最長可能有 48 小時延遲，推播查詢（AP-2）仍必須檢查 `notifications_enabled == true`（且不存在 `expires_at`），確保過渡期間絕不誤發。
3. **解除訂閱與刪除資料**：
   - **取消單一或整批標籤**：透過 `PUT /me/subscriptions`（AP-3）整批差集更新，或對主表執行 `DeleteItem(PK="USER#<user_id>", SK="SUB#<subscription_key>")`（AP-4），DynamoDB 會自動同步刪除 `GSI1` 對應紀錄。
   - **主動刪除帳號**：若使用者主動要求立即刪除資料，以 `Query(PK="USER#<user_id>")` 取得該使用者所有 Item（`PROFILE` + 全部 `SUB#*`），並以 `BatchWriteItem` 立即執行實體刪除（Hard Delete）。

---

## 5. 與 `Event` 及 `TAG_CATALOG` 的關聯

### 5.1 單一真實來源與合法 `subscription_key` 規則
活動標籤統一引用後端定義的 `TAG_CATALOG: dict[str, Category]`（目前共 **33 個**標籤，涵蓋學習護照時數 `CREDIT_HOURS` 9 個、福利 `FREE_PERKS` 4 個、職涯成長 `CAREER` 4 個、娛樂與其他 `ENTERTAINMENT_OTHER` 2 個、活動形式 `FORMAT` 8 個與社團性質 `CLUB` 6 個）。

依 #26 規則 3（對齊前端 `frontend/subscription/` 與 `tests/test_frontend_tags.py`），在兩個區塊共用出現的 3 個活動形式（`講座`、`工作坊`、`競賽`）在訂閱時必須加上區塊前綴，其餘標籤直接存原名：
- **合法 `subscription_key` 集合（共 36 個）**：
  - `TAG_CATALOG` 扣除 `{"講座", "工作坊", "競賽"}`（30 個）
  - 加上 6 個帶區塊前綴版本：`職涯成長:講座`、`娛樂與其他:講座`、`職涯成長:工作坊`、`娛樂與其他:工作坊`、`職涯成長:競賽`、`娛樂與其他:競賽`
- **寫入驗證**：後端接收訂閱請求（`PUT /me/subscriptions` 或單筆寫入）時，強制驗證每筆 `subscription_key` 皆屬於上述 36 個合法值（建議於 `shared/models.py` 統一匯出 `VALID_SUBSCRIPTION_KEYS` 供前後端共用），杜絕無效標籤或漏加前綴的共用形式，且**不額外儲存 `category` 欄位**。

### 5.2 推播媒合與雙管道發送流程
1. **撈取候選活動**：排程器（EventBridge + Lambda）於每週執行推播任務（v1 僅實作 `weekly`），從 `fomoless-${Stage}-events` 取得該週期內符合推播資格的活動清單（過濾與去重規則同 `backend/webhook/push_candidates.py`）。
2. **活動標籤展開為 `subscription_key`（同 `push_candidates._matched_subscriptions()`）**：
   - 針對每筆活動，先檢查其 `tags` 是否包含任一 `Category.CAREER` 標籤（`職涯`、`AI／科技`、`國際交流`、`志工服務`）：
     - 若活動含兩區共用形式（`講座`、`工作坊`、`競賽`）：有任一 `CAREER` 標籤時展開為 `職涯成長:<形式>`，否則展開為 `娛樂與其他:<形式>`。
     - 其餘活動標籤維持原名。
   - 彙整所有活動展開後的不重複 `subscription_key` 集合，並建立 `dict[subscription_key, set[event_id]]` 對應表。
3. **依訂閱鍵反查受眾（`GSI1`）**：針對每個 `subscription_key`，對 `GSI1` 執行一次 `Query`（`GSI1PK = "TAG#<subscription_key>"`），在記憶體中以 `user_id` 為 Key 聚合命中的活動清單（`dict[user_id, set[event_id]]`）。
4. **批次讀取主檔並發送通知（`BatchGetItem`）**：將命中的不重複 `user_id` 清單分批（每批最多 100 筆）執行 `BatchGetItem(PK="USER#<user_id>", SK="PROFILE")`，過濾出 `notifications_enabled == true`、`notification_frequency == "weekly"` 且未設定 `expires_at` 的有效使用者，再依該主檔存在的 `line_id`（發送 LINE 推播）與 `discord_id`（發送 Discord DM Embed）分派通知，確保同一活動若同時符合多個訂閱鍵，僅會合併在單一週報訊息中發送一次。

### 5.3 標籤改名與刪除之既有訂閱遷移
由於 `SUB#*` 直接以 `subscription_key` 作為 `SK` 與 `GSI1PK`，當 `TAG_CATALOG` 需改名或下架標籤時（先於 issue 討論定案後執行遷移腳本）：
- **標籤改名**：對 `GSI1` 執行 `Query(GSI1PK="TAG#<舊鍵>")` 撈出所有受影響的使用者 `PK`，逐批以 `TransactWriteItems` 對每位使用者「寫入新 `SUB#<新鍵>` ＋ 刪除舊 `SUB#<舊鍵>`」（若該使用者原本已訂閱新鍵，則僅刪除舊鍵），避免遷移期間遺失訂閱。
- **標籤刪除**：同樣透過 `GSI1` 查出 `TAG#<舊鍵>` 之全部項目，以 `BatchWriteItem` 批次刪除舊 `SUB#*`；若為整併至另一既有標籤，則比照改名流程搬移。

---

## 6. 讀寫量與費用粗估

### 6.1 估算基準與假設
- **計費模式**：AWS DynamoDB **On-Demand**（參考台北區域 `ap-east-2` 定價：讀取 `$0.156 / 百萬 RRU`、寫入 `$0.781 / 百萬 WRU`、儲存 `$0.3125 / GB-月`）。
- **使用者規模**：500 人；平均每人訂閱 **5 個訂閱鍵**。
- **資料筆數與大小**（移除 `SUB#*` 冗餘欄位、納入 `discord_id` 後）：
  - `PROFILE`：500 筆（每筆約 `250 Bytes`）
  - `SUB#*`：`500 × 5 = 2,500` 筆（每筆約 `190 Bytes`）
  - 主表總儲存量：`(500 × 250 + 2,500 × 190) ≈ 600 KB`（`< 0.001 GB`）。
- **標籤命中率與推播頻率**：
  - `TAG_CATALOG` 目前共 **33 個**標籤，展開為 **36 個**合法 `subscription_key`；假設每週推播涵蓋約 **25 個活躍訂閱鍵**。
  - 各訂閱鍵平均對應 **10% 使用者**（`500 × 10% = 50` 人／訂閱鍵）。
  - 每次 `GSI1`（`KEYS_ONLY`）Query 回傳 50 筆鍵值（每筆約 `120 Bytes`，共約 `6 KB`，Eventually Consistent 讀取消耗 `1 RRU`）。
  - 記憶體去重後，假設每週約 **400 位**不重複使用者命中活動，以 `BatchGetItem`（分 4 批、每批 100 筆）讀取 `PROFILE`（每筆 `< 4 KB`，Eventually Consistent 消耗 `0.5 RRU / 筆`）。

### 6.2 吞吐量與月費用試算

| 項目 | 計算方式 | 每月用量 | 預估月費用 (USD) |
| :--- | :--- | :--- | :--- |
| **資料儲存空間** | 主表 `600 KB`（含 `GSI1`、`GSI2`、`GSI3` 均採 `KEYS_ONLY`，總空間約 `1.3 MB`） | `~0.0013 GB` | `< $0.01`（免費額度 25 GB 內） |
| **每週推播：`GSI1` 反查** | 單次 Query 讀取 `~6 KB`（Eventually Consistent 消耗 `1 RRU`）<br>`25 個訂閱鍵 × 1 RRU × 4.33 週` | `~108 RRU` | `< $0.0001` |
| **每週推播：`BatchGetItem` 讀主檔** | 去重後 400 筆 `PROFILE`（每筆 `0.5 RRU`）<br>`400 × 0.5 RRU × 4.33 週` | `~866 RRU` | `< $0.0002` |
| **使用者查詢與異動** | 假設每月 100 位使用者查詢並修改訂閱或設定 2 次（每次 `1 RRU` + 平均 `4 WRU`，改 `PROFILE` 僅需單筆 `1 WRU`） | `200 RRU` + `800 WRU` | `< $0.001` |
| **初期建置寫入（一次性）** | 500 筆 `PROFILE`（含 `GSI2`、`GSI3`）+ 2,500 筆 `SUB#*`（含 `GSI1`） | `6,500 WRU`（首月） | `~$0.0051`（首月一次性） |
| **每月總計** | — | **`~1,174 RRU` / `~800 WRU`** | **`< $0.01 / 月`**（趨近於 `$0`） |