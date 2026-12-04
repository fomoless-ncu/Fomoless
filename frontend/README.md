# frontend/

學生端 LIFF 頁面（在 LINE 裡開啟）。

## 框架

目前用**純 HTML／CSS／JavaScript**，不需要 Node 或建置工具：

- LIFF SDK 本身就是一支 `<script>`，不需要框架也能用
- 頁面少（訂閱標籤、活動詳情、找活動），先不用 React／Vue
- 打包後就是靜態檔案，可以直接放 S3＋CloudFront（跟後端同一套 AWS）
- 組員不用裝 Node 也能改、能看

之後頁面變多、要共用元件時，再改用 Vite（可以直接沿用現在的 HTML/JS）。

## 頁面

| 資料夾 | 頁面 | issue | 狀態 |
| --- | --- | --- | --- |
| `subscription/` | 我的標籤（訂閱標籤） | #23 FE-1 | 假資料，存在瀏覽器 localStorage；右上角可切換深色／淺色（預設跟手機系統） |

## 本機預覽

直接用瀏覽器打開 `frontend/subscription/index.html` 就可以（雙擊檔案）。

## 標籤清單

`subscription/tags.js` 的分區照 #26 定案和 `shared/models.py` 的 `TAG_CATALOG`。
改標籤時兩邊都要改，`tests/test_frontend_tags.py` 會檢查兩邊一致。

訂閱存的值：

- 一般標籤存名稱，例如 `餐點`、`AI／科技`
- 兩區都有的活動形式（講座、工作坊、競賽）要連區塊一起存，例如 `職涯成長:講座`、`娛樂與其他:講座`
- 只在一區出現的活動形式（說明會、參訪、展演、成果發表、電影）直接存名稱，例如 `說明會`（後端比對規則見 #27）
