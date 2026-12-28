"""shared/tagging.py：關鍵字規則、否定處理與 TAG_CATALOG 一致性（DB-4，#21）。"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.models import TAG_CATALOG, Category
from shared.tagging import (
    HOST_RULES,
    MAX_PERKS_LEN,
    MAX_TAGS,
    TAGS_WITHOUT_RULES,
    TEXT_RULES,
    TITLE_RULES,
    infer_tags,
    is_negated,
    split_sentences,
)

# ---------------------------------------------------------------------------
# 類型與主題：一個關鍵字一列（只放標題）
# ---------------------------------------------------------------------------
TITLE_CASES = [
    # 講座
    ("AI 倫理講座", "講座"),
    ("校友專題演講", "講座"),
    ("永續發展論壇", "講座"),
    ("學長姐經驗分享會", "講座"),
    ("急救講習", "講座"),
    ("產學座談", "講座"),
    ("校友專訪", "講座"),
    ("院長開講", "講座"),
    ("人文講堂", "講座"),
    # 工作坊
    ("履歷健檢工作坊", "工作坊"),
    ("Design Thinking Workshop", "工作坊"),
    ("Arduino 實作課", "工作坊"),
    ("皮革手作", "工作坊"),
    # 說明會
    ("交換學生說明會", "說明會"),
    # 參訪
    ("台積電企業參訪", "參訪"),
    ("參觀科學園區工廠", "參訪"),
    # 競賽
    ("程式競賽", "競賽"),
    ("系際盃籃球比賽", "競賽"),
    ("創業大賽", "競賽"),
    ("資安挑戰賽", "競賽"),
    ("聖誕燃脂賽", "競賽"),
    ("校園黑客松", "競賽"),
    ("GDG Hackathon", "競賽"),
    ("永續創意松", "競賽"),
    # 展演
    ("館藏展覽", "展演"),
    ("圖書館書展", "展演"),
    ("學生個展", "展演"),
    ("百年特展", "展演"),
    ("藝術聯展", "展演"),
    ("畢業成果展", "展演"),
    ("水彩畫展", "展演"),
    ("校園攝影展", "展演"),
    ("跨年演唱會", "展演"),
    ("管樂社音樂會", "展演"),
    ("鋼琴演奏會", "展演"),
    ("中大音樂節", "展演"),
    ("草地音樂祭", "展演"),
    ("熱舞社舞展", "展演"),
    ("戲劇社年度公演：戲劇之夜", "展演"),
    ("期末展演", "展演"),
    # 成果發表
    ("專題成果發表", "成果發表"),
    ("期末成果展", "成果發表"),
    ("新書發表會", "成果發表"),
    ("社團成發", "成果發表"),
    # 電影
    ("電影欣賞", "電影"),
    ("客家影展", "電影"),
    ("107 影享會", "電影"),
    ("紀錄片特映", "電影"),
    ("露天放映", "電影"),
    ("紀錄片映後座談", "電影"),
    # 職涯
    ("職涯輔導講座", "職涯"),
    ("業師面對面", "職涯"),
    ("求職技巧", "職涯"),
    ("就業博覽會", "職涯"),
    ("職場溝通", "職涯"),
    ("暑期實習說明會", "職涯"),
    ("校園徵才", "職涯"),
    ("人才招募說明", "職涯"),
    ("履歷健診", "職涯"),
    ("模擬面試", "職涯"),
    ("企業參訪：半導體廠", "職涯"),
    # AI／科技
    ("當人文學遇見AI", "AI／科技"),
    ("AIGC 創作入門", "AI／科技"),
    ("人工智慧導論", "AI／科技"),
    ("生成式工具應用", "AI／科技"),
    ("Gemini 實戰", "AI／科技"),
    ("ChatGPT 提示詞", "AI／科技"),
    ("GitHub Copilot 體驗", "AI／科技"),
    ("機器學習入門", "AI／科技"),
    ("深度學習讀書會", "AI／科技"),
    ("大數據分析", "AI／科技"),
    ("資料科學營", "AI／科技"),
    ("程式設計入門", "AI／科技"),
    ("Python 自學", "AI／科技"),
    ("資訊安全意識", "AI／科技"),
    ("資安週", "AI／科技"),
    ("半導體產業趨勢", "AI／科技"),
    ("3D 列印浮雕框畫", "AI／科技"),
    ("區塊鏈與金融", "AI／科技"),
    ("元宇宙導覽", "AI／科技"),
    # 國際交流
    ("出國進修講座", "國際交流"),
    ("海外校友分享", "國際交流"),
    ("留學申請", "國際交流"),
    ("交換學生經驗談", "國際交流"),
    ("雙聯交換計畫", "國際交流"),
    ("交換生之夜", "國際交流"),
    ("國際交流午茶", "國際交流"),
    ("跨文化溝通", "國際交流"),
    ("姊妹校線上交流", "國際交流"),
    ("外籍生語言交換", "國際交流"),
    ("國際生迎新", "國際交流"),
    ("國際志工招募", "國際交流"),
    ("打工度假經驗", "國際交流"),
    ("Erasmus 計畫介紹", "國際交流"),
    # 志工服務
    ("捐血志工", "志工服務"),
    ("志願服務基礎訓練", "志工服務"),
    ("偏鄉服務隊", "志工服務"),
    ("海岸淨灘", "志工服務"),
    ("淨山健行", "志工服務"),
    # 身心健康
    ("心理健康講座", "身心健康"),
    ("情緒急救站", "身心健康"),
    ("人際關係探索", "身心健康"),
    ("正念練習", "身心健康"),
    ("SEL 社會情緒學習", "身心健康"),
    ("人格測驗解析", "身心健康"),
    ("期中紓壓", "身心健康"),
    ("舒壓手作", "身心健康"),
    ("與壓力共處", "身心健康"),
    ("冥想初體驗", "身心健康"),
    ("諮商中心開放日", "身心健康"),
    ("身心平衡", "身心健康"),
    ("睡眠衛教", "身心健康"),
    ("自我照顧小學堂", "身心健康"),
    # 運動
    ("校園路跑", "運動"),
    ("半程馬拉松", "運動"),
    ("系際球賽", "運動"),
    ("羽球體驗", "運動"),
    ("三對三籃球", "運動"),
    ("排球教學", "運動"),
    ("桌球友誼賽", "運動"),
    ("網球入門", "運動"),
    ("壘球聯誼", "運動"),
    ("足球之夜", "運動"),
    ("有氧舞蹈", "運動"),
    ("Zumba 派對", "運動"),
    ("瑜珈伸展", "運動"),
    ("瑜伽晨練", "運動"),
    ("健身房導覽", "運動"),
    ("體育週", "運動"),
    ("全校運動會", "運動"),
    ("游泳檢定", "運動"),
    ("合歡山登山", "運動"),
]

# 福利：一個關鍵字一列（放內文）
TEXT_CASES = [
    # 餐點
    ("出席者提供便當", "餐點"),
    ("前 70 名簽到送餐盒", "餐點"),
    ("完整參與發放餐券", "餐點"),
    ("提供餐卷一份", "餐點"),
    ("現場有披薩", "餐點"),
    ("Pizza night", "餐點"),
    ("活動備有簡餐", "餐點"),
    ("中場提供茶點", "餐點"),
    # 抽獎
    ("活動結束前抽獎", "抽獎"),
    ("填問卷參加摸彩", "抽獎"),
    ("隨機抽選幸運兒", "抽獎"),
    ("將抽出 3 名得主", "抽獎"),
    # 贈品
    ("完成問卷可獲得贈品", "贈品"),
    ("贈送紀念品", "贈品"),
    ("精美伴手禮", "贈品"),
    ("簽到即送參加禮", "贈品"),
    ("準備小禮物", "贈品"),
    ("好禮等你拿", "贈品"),
    ("現場發送禮品", "贈品"),
    ("超商禮券 100 元", "贈品"),
    ("禮卷乙張", "贈品"),
    ("精美禮物", "贈品"),
    ("限量文創小物", "贈品"),
    # 證書
    ("結業頒發證書", "證書"),
    ("核發研習證明書", "證書"),
    ("全程參與可獲研習證明", "證書"),
    ("提供參加證明", "證書"),
    ("可申請參與證明", "證書"),
    ("發給結業證明", "證書"),
    ("完訓證明", "證書"),
    ("結訓證明", "證書"),
    ("核發時數證明", "證書"),
]

HOST_CASES = [
    ("資訊工程學系系學會", "系學會"),
    ("數學系系學生會", "系學會"),
]


@pytest.mark.parametrize("title, tag", TITLE_CASES)
def test_title_keyword(title, tag):
    assert tag in infer_tags(title).tags


@pytest.mark.parametrize("text, tag", TEXT_CASES)
def test_text_keyword(text, tag):
    result = infer_tags("校園活動", text)
    assert tag in result.tags
    assert result.perks and text.strip("。") in result.perks


@pytest.mark.parametrize("host, tag", HOST_CASES)
def test_host_keyword(host, tag):
    assert tag in infer_tags("期末聚會", host=host).tags


@pytest.mark.parametrize(
    "rules, cases",
    [(TITLE_RULES, TITLE_CASES), (TEXT_RULES, TEXT_CASES), (HOST_RULES, HOST_CASES)],
    ids=["title", "text", "host"],
)
def test_every_keyword_has_a_case(rules, cases):
    """每一個關鍵字都要在上面的表格裡有一列；新增關鍵字時記得補測試。"""
    missing = [
        (tag, pattern)
        for tag, patterns in rules.items()
        for pattern in patterns
        if not any(t == tag and re.search(pattern, text, re.IGNORECASE) for text, t in cases)
    ]
    assert not missing


# ---------------------------------------------------------------------------
# 一致性：規則和 TAG_CATALOG 對得上
# ---------------------------------------------------------------------------
def test_rule_tags_are_in_catalog():
    for rules in (TITLE_RULES, TEXT_RULES, HOST_RULES):
        assert set(rules) <= set(TAG_CATALOG)


def test_every_catalog_tag_has_a_rule():
    """TAG_CATALOG 新增標籤卻忘了加規則，CI 會擋下來。"""
    ruled = set(TITLE_RULES) | set(TEXT_RULES) | set(HOST_RULES)
    assert set(TAG_CATALOG) - TAGS_WITHOUT_RULES == ruled
    assert not ruled & TAGS_WITHOUT_RULES


def test_perk_rules_are_free_perks_and_title_rules_are_not():
    assert {TAG_CATALOG[t] for t in TEXT_RULES} == {Category.FREE_PERKS}
    assert Category.FREE_PERKS not in {TAG_CATALOG[t] for t in TITLE_RULES}
    assert set(TEXT_RULES) == {t for t, c in TAG_CATALOG.items() if c == Category.FREE_PERKS}


def test_learning_passport_tags_have_no_rules():
    passport = {t for t, c in TAG_CATALOG.items() if c == Category.CREDIT_HOURS}
    assert passport <= TAGS_WITHOUT_RULES


# ---------------------------------------------------------------------------
# 欄位分工與排除寫法
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "title, text, absent",
    [
        # 類型只看標題：內文的公版說明提到企業參訪、講座，不能貼
        ("設計你的校園生活", "職涯中心提供企業參訪、職涯講座等多元服務。", {"參訪", "講座", "職涯"}),
        # 學習護照只看結構化欄位：標題寫時數也不貼
        ("人文藝術時數認證活動", "", {"人文藝術"}),
        # 不能用「輔導」判斷身心健康
        ("職涯輔導", "", {"身心健康"}),
        # 「社員招募」不是求職
        ("吉他社社員招募", "", {"職涯"}),
        # 英文單字裡的 ai、sel 不算
        ("Taiwan Email Selection", "", {"AI／科技", "身心健康"}),
        # 體育館只是地點
        ("體育館開放", "", {"運動"}),
        # 賽事志工不是競賽
        ("賽事志工招募", "", {"競賽"}),
        # 參觀展覽不是參訪
        ("參觀故宮展品", "", {"參訪"}),
        # 關鍵字藏在別的詞裡
        ("校園攝影展", "", {"電影"}),
        ("微分方程式解題", "", {"AI／科技"}),
        ("專業師資帶領", "", {"職涯"}),
    ],
)
def test_field_ownership(title, text, absent):
    assert not absent & set(infer_tags(title, text).tags)


@pytest.mark.parametrize(
    "text",
    [
        "本活動全程免費，歡迎參加",                         # 免費入場不是福利
        "使用免費版工具即可",
        "11:50-12:50 午餐/午休",                           # 課表時段
        "無故缺席者將影響後續報名及抽獎等權益",               # 職涯中心公版罰則（2310、2474、2663）
        "缺席將影響抽獎權益",
        "場內禁止飲食，請勿攜帶飲料",                         # 禁止事項
        "本活動不提供便當",                                  # 否定
        "不提供午餐",                                        # 否定詞跨進關鍵字（命中從「提供」開始）
        "未提供茶點",
        "恕不提供餐點",
        "現場無餐盒",
        "活動未提供餐券",
        "不會發放贈品",
        "翻糖甜點製作",                                      # 課程主題
        "療癒小物 DIY",
        "便當需自費 80 元",                                  # 要付錢
        "學習護照認證：簽到、簽退",                            # 不是證書
    ],
)
def test_not_a_perk(text):
    result = infer_tags("校園活動", text)
    perks = {t for t in result.tags if TAG_CATALOG[t] == Category.FREE_PERKS}
    assert not perks
    assert result.perks is None


@pytest.mark.parametrize(
    "text, tag",
    [
        # 2590：同一句有肯定也有否定 → 貼
        ("※活動事先報名並完整參與者，提供餐卷一份 ※曾報名但無故缺席者，惟不提供餐券。", "餐點"),
        ("完整參與者提供餐卷一份，無故缺席者不提供餐券", "餐點"),
        # 否定只作用在同一子句：前面子句的「無」不影響
        ("名額無上限，現場提供便當", "餐點"),
        # 否定只作用在同一句：另一句肯定就貼
        ("本場不提供便當。下週場次提供便當。", "餐點"),
        # 「無須／無需」不是否定
        ("無須報名即提供便當", "餐點"),
        ("無需事先報名，現場備有茶點", "餐點"),
        # 否定詞要在關鍵字前面才算：關鍵字裡的「無」不算
        ("提供無糖飲料", "餐點"),
    ],
)
def test_affirmative_wins(text, tag):
    assert tag in infer_tags("校園活動", text).tags


def test_perks_keeps_matched_sentences_only():
    text = "講者：王大明。前 70 名簽到送餐盒！結束後抽獎 ※聯絡人：活動組"
    result = infer_tags("講座", text)
    assert result.perks == "前 70 名簽到送餐盒；結束後抽獎"
    assert {"餐點", "抽獎"} <= set(result.tags)


def test_perks_is_truncated():
    text = "。".join(f"第{i}場提供便當，地點在工程五館一樓大廳旁邊的空間" for i in range(20))
    result = infer_tags("講座", text)
    assert result.perks is not None and len(result.perks) <= MAX_PERKS_LEN


def test_tags_follow_catalog_order_and_cap():
    title = "AI 職涯講座工作坊說明會參訪競賽展覽成果發表電影志工心理路跑出國"
    tags = infer_tags(title, "提供便當、抽獎、贈品、證書").tags
    assert len(tags) == MAX_TAGS
    order = list(TAG_CATALOG)
    assert tags == sorted(tags, key=order.index)


def test_empty_input():
    assert infer_tags(None, None) == ([], None)
    assert infer_tags("", "") == ([], None)


def test_split_sentences_dedupes_and_splits_numbering():
    text = "說明 1. 提供便當 2. 現場抽獎\n說明"
    assert split_sentences(text) == ["說明", "提供便當", "現場抽獎"]


@pytest.mark.parametrize(
    "sentence, keyword, expected",
    [
        ("不提供便當", "便當", True),
        ("無便當", "便當", True),
        ("名額無限，提供便當", "便當", False),
        ("無故缺席者提供便當", "便當", False),
        ("提供便當", "便當", False),
    ],
)
def test_is_negated(sentence, keyword, expected):
    assert is_negated(sentence, sentence.index(keyword)) is expected


@pytest.mark.parametrize(
    "sentence, matched, expected",
    [
        ("不提供午餐", "提供午餐", True),
        ("未提供茶點", "提供茶點", True),
        ("提供無糖飲料", "提供無糖飲料", False),
        ("無須報名即提供便當", "提供便當", False),
    ],
)
def test_is_negated_checks_through_the_match(sentence, matched, expected):
    start = sentence.index(matched)
    assert is_negated(sentence, start, start + len(matched)) is expected


def test_long_sentence_keeps_only_context_around_keyword():
    """內文沒有標點時整段是一句，perks 只留關鍵字附近（覓覓微光新書發表會的真實寫法）。"""
    text = "時間 115/12/11 12:00 地點 教研大樓三樓圓弧空間 內容 師長致詞 15 分鐘 新書分享 35 分鐘 師生交流活動 10 分鐘 活動備有簡餐 學習護照 人文藝術時數 1 小時 適用安心就學輔導方案"
    result = infer_tags("新書發表會", text)
    assert "餐點" in result.tags
    assert "活動備有簡餐" in result.perks
    assert result.perks.startswith("…") and len(result.perks) < len(text)


def test_same_excerpt_from_different_sentences_kept_once():
    """活動內容和場次說明只差在關鍵字以外的地方時，perks 不重複。"""
    filler = "一" * 40
    text = f"{filler}敬備午餐{filler}甲\n{filler}敬備午餐{filler}乙"
    result = infer_tags("講座", text)
    assert result.perks is not None and result.perks.count("敬備午餐") == 1
