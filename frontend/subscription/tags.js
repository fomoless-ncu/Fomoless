// 訂閱標籤頁的分區（假資料，不連 API）
// 來源：#26 標籤清單 v1 定案、PR #30 的 shared/models.py（TAG_CATALOG、LEARNING_PASSPORT_GROUPS）
// 改標籤要先改 shared/models.py，再同步這個檔案；tests/test_frontend_tags.py 會檢查兩邊一致。
//
// 規則：
// - format: true 的小區是活動形式。兩區都有的形式（講座、工作坊、競賽）存的時候要連區塊一起存，
//   例如「職涯成長:講座」；只在一區出現的形式（說明會、參訪、展演、成果發表、電影）直接存名稱
//   （組長在 #36 的說明，後端比對規則見 #27）
// - selectAll: true 的小區，點標題＝全選／全不選
//
// 注意：下面 = 後面必須是合法 JSON（雙引號、最後一項不加逗號），測試會直接讀它。
window.FOMO_TAG_SECTIONS = [
  {
    "key": "credit_hours",
    "name": "學習護照",
    "groups": [
      {"name": "生活知能", "selectAll": true, "tags": ["自我探索與生涯規劃", "其他生活知能", "大一週會", "院週會", "大一CPR"]},
      {"name": "服務學習（社會實踐）", "selectAll": true, "tags": ["服務學習課程", "校外服務"]},
      {"name": "人文藝術", "tags": ["人文藝術"]},
      {"name": "國際視野", "tags": ["國際視野"]}
    ]
  },
  {
    "key": "free_perks",
    "name": "福利",
    "groups": [
      {"name": "", "tags": ["餐點", "抽獎", "贈品", "證書"]}
    ]
  },
  {
    "key": "career",
    "name": "職涯成長",
    "groups": [
      {"name": "主題", "tags": ["職涯", "AI／科技", "國際交流", "志工服務"]},
      {"name": "活動形式", "format": true, "tags": ["講座", "工作坊", "說明會", "參訪", "競賽"]}
    ]
  },
  {
    "key": "entertainment_other",
    "name": "娛樂與其他",
    "groups": [
      {"name": "主題", "tags": ["身心健康", "運動"]},
      {"name": "活動形式", "format": true, "tags": ["講座", "工作坊", "展演", "成果發表", "電影", "競賽"]}
    ]
  },
  {
    "key": "club",
    "name": "社團",
    "groups": [
      {"name": "", "tags": ["聯誼性", "學術性", "康樂性", "系學會", "體育性", "服務性"]}
    ]
  }
];
