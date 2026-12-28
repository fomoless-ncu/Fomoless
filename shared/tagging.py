"""活動自動貼標籤（DB-4，#21）：用關鍵字規則從活動文字判斷 TAG_CATALOG 標籤。

原則：類型看標題，福利看全文，時數看結構化欄位。

| 規則表 | 看哪裡 | 標籤 |
| --- | --- | --- |
| TITLE_RULES | 活動名稱＋場次名稱 | 活動形式（講座、工作坊…）與主題（職涯、AI／科技…） |
| TEXT_RULES | 標題＋活動內容＋場次說明，逐句判斷否定 | 福利（餐點、抽獎、贈品、證書） |
| HOST_RULES | 承辦單位 | 社團性質中能從名稱看出來的（系學會） |
| （不在這裡） | learning_passport_hours | 學習護照類別，由 Event 自動帶入（models.py） |

內文不能拿來判斷類型：職涯中心的公版說明裡寫著「企業參訪」，同系列活動的內容也會互相提到。
福利只看內文：真實資料裡只有 1 筆把福利寫在標題。

所有 adapter（Portal、之後的計中 API、主辦方投稿、海報辨識）都呼叫 infer_tags()，
models.py 只放「有哪些標籤」，這裡放「怎麼判斷」。
規則貼不到的活動，再由 LLM 補標（shared/llm_tagging.py，#70）：LLM 只能新增，不能刪除這裡的結果。

新增標籤時（#26），要在這裡補規則；tests/test_tagging.py 的一致性檢查會擋下沒有規則的標籤。
"""

from __future__ import annotations

import re
from typing import NamedTuple

from shared.models import TAG_CATALOG, Category

MAX_TAGS = 10  # 對齊 Event.tags 的上限
MAX_PERKS_LEN = 200  # 對齊 Event.perks 的上限
PERK_CONTEXT = 30  # 句子太長（內文沒有標點）時，只留關鍵字前後各 30 字

# ---------------------------------------------------------------------------
# 類型：只看活動名稱＋場次名稱。比對不分大小寫；要分大小寫的用 (?-i:...)。
# ---------------------------------------------------------------------------
# 英文縮寫前後不能接英文字母，避免 mail、Taiwan 裡的 ai 被當成 AI
_EN = r"(?<![A-Za-z])"
_EN_END = r"(?![A-Za-z])"

TITLE_RULES: dict[str, list[str]] = {
    # 活動形式
    "講座": [r"講座", r"演講", r"論壇", r"分享會", r"講習", r"座談", r"專訪", r"開講", r"講堂"],
    "工作坊": [r"工作坊", r"workshop", r"實作", r"手作"],
    "說明會": [r"說明會"],
    "參訪": [r"參訪", r"參觀[^。，]{0,6}(?:公司|企業|工廠|廠區)"],
    "競賽": [r"競賽", r"比賽", r"大賽", r"挑戰賽", r"燃脂賽", r"黑客松", r"hackathon", r"創意松"],
    "展演": [
        r"展覽",
        r"書展",
        r"個展",
        r"特展",
        r"聯展",
        r"成果展",
        r"畫展",
        r"攝影展",
        r"演唱會",
        r"音樂會",
        r"演奏會",
        r"音樂節",
        r"音樂祭",
        r"舞展",
        r"戲劇",
        r"展演",
    ],
    "成果發表": [r"成果發表", r"成果展", r"發表會", r"成發"],
    "電影": [r"電影", r"(?<!攝)影展", r"影享會", r"特映", r"放映", r"映後"],
    # 主題
    "職涯": [
        r"職涯",
        r"(?<!專)業師",
        r"求職",
        r"就業",
        r"職場",
        r"實習",
        r"徵才",
        r"人才招募",
        r"履歷",
        r"面試",
        r"企業參訪",
    ],
    "AI／科技": [
        rf"{_EN}(?-i:AI|AIGC){_EN_END}",
        r"人工智慧",
        r"生成式",
        r"gemini",
        r"chatgpt",
        r"copilot",
        r"機器學習",
        r"深度學習",
        r"大數據",
        r"資料科學",
        r"(?<!方)程式",
        r"python",
        r"資訊安全",
        r"資安",
        r"半導體",
        r"3D\s*列印",
        r"區塊鏈",
        r"元宇宙",
    ],
    "國際交流": [
        r"出國",
        r"海外",
        r"留學",
        r"交換學生",
        r"交換計畫",
        r"交換生",
        r"國際交流",
        r"跨文化",
        r"姊妹校",
        r"外籍生",
        r"國際生",
        r"國際志工",
        r"打工度假",
        r"erasmus",
    ],
    "志工服務": [r"志工", r"志願服務", r"服務隊", r"淨灘", r"淨山"],
    "身心健康": [
        r"心理",
        r"情緒",
        r"人際",
        r"正念",
        rf"{_EN}(?-i:SEL){_EN_END}",
        r"人格測驗",
        r"紓壓",
        r"舒壓",
        r"壓力",
        r"冥想",
        r"諮商",
        r"身心",
        r"睡眠",
        r"自我照顧",
    ],
    "運動": [
        r"路跑",
        r"馬拉松",
        r"球賽",
        r"羽球",
        r"籃球",
        r"排球",
        r"桌球",
        r"網球",
        r"壘球",
        r"足球",
        r"有氧",
        r"zumba",
        r"瑜珈",
        r"瑜伽",
        r"健身",
        r"體育(?!館)",
        r"運動會",
        r"游泳",
        r"登山",
    ],
}
# 注意：
# - 「輔導」不收進身心健康：2590「職涯輔導講座」會誤判
# - 「招募」不單獨收進職涯：社團「社員招募」不是求職；「產業」也不收（文化產業、產業分析不一定是職涯）
# - 「攝影展」不算電影、「方程式」不算 AI／科技、「專業師資」不算業師
# - 「參觀」要接公司、工廠才算參訪：「參觀展覽」是展演
# - 「賽事志工」不算競賽（不含上面任何一個競賽關鍵字）

# ---------------------------------------------------------------------------
# 福利：看全文，切成句子後逐句判斷，命中的句子存進 Event.perks
# ---------------------------------------------------------------------------
# 發放福利的動詞：午餐、飲料這類字單獨出現常是課表時段或禁止事項，前面要有這些動詞才算
_GIVE = r"(?:提供|敬備|備有|供應|招待|領取|獲得|贈送|致贈|發放|送)"

TEXT_RULES: dict[str, list[str]] = {
    # 「免費便當」「免費點心」已在 #26 合併成「餐點」
    "餐點": [
        r"便當",
        r"餐盒",
        r"餐券",
        r"餐卷",
        r"披薩",
        r"pizza",
        rf"{_GIVE}[^。，！？\s]{{0,6}}(?:午餐|晚餐|早餐|餐點|輕食|簡餐|點心|茶點|下午茶|飲料|飲品|咖啡|甜點)",
    ],
    # 職涯中心缺席罰則的公版文字：「影響後續…抽獎等權益」
    "抽獎": [r"抽獎(?![^。，]{0,4}權益)", r"摸彩", r"隨機抽選", r"抽出\s*\d*\s*(?:名|位)"],
    "贈品": [
        r"贈品",
        r"紀念品",
        r"伴手禮",
        r"參加禮",
        r"小禮物",
        r"好禮",
        r"禮品",
        r"禮券",
        r"禮卷",
        r"精美禮物",
        r"文創小物",
    ],
    # 參加或完成後拿得到的證明文件。不收「認證」：學習護照公版寫「簽到以認證時數」
    "證書": [
        r"證書",
        r"證明書",
        r"研習證明",
        r"參加證明",
        r"參與證明",
        r"結業證明",
        r"完訓證明",
        r"結訓證明",
        r"時數證明",
    ],
}
# 不收：「免費」（全程免費是免費入場，不是福利）、「甜點」「小物」單獨出現（常是課程主題，例如翻糖甜點）

# 否定詞：只看同一個子句裡、關鍵字前面 NEGATION_WINDOW 個字。
# backend/webhook/search.py 的 activity_has_perk() 也用這一份。
NEGATION = r"不(?:會)?(?:提供|供應|含|附贈|發放)|未(?:提供|供應)|沒有|無(?![故論法限須需])|恕不"
NEGATION_WINDOW = 8

# 句子含這些字就整句跳過：禁止事項、要自己付錢的不算福利
SKIP_SENTENCE = r"禁止飲食|請勿攜帶|勿攜帶|不得攜帶|禁止攜帶|自費|付費|自理|另收|酌收"

# 切句：句號、驚嘆號、問號、※📌🎁▌、分號、換行、編號（1. 2、 (3) 一、）
_SENTENCE_SPLIT = re.compile(
    r"[。！？!?；;\n※📌🎁▌]+"
    r"|\s(?=\(?\d{1,2}[\.、)）]\s*\D)"
    r"|\s(?=[一二三四五六七八九十][、．.])"
)
_NUMBERING = re.compile(r"^(?:\(?\d{1,2}[\.、)）]|[一二三四五六七八九十][、．.])\s*")
# 子句邊界：否定詞只看到最近的逗號為止（「名額無限，提供便當」的「無」不算）
_CLAUSE_BOUNDARY = re.compile(r"[，,、：:]")

# ---------------------------------------------------------------------------
# 承辦單位：社團性質中能從名稱看出來的
# ---------------------------------------------------------------------------
HOST_RULES: dict[str, list[str]] = {
    "系學會": [r"系學會", r"系學生會"],
}

# 刻意不寫規則的標籤，tests/test_tagging.py 的一致性檢查會讀這份清單
# - 學習護照類別：只看 learning_passport_hours（Event 自動帶入）
# - 社團性質：社團名稱看不出性質（例如「拾善團」是服務性），要等課外組社團名冊對照（#26 追蹤單位）
TAGS_WITHOUT_RULES: frozenset[str] = frozenset(
    tag for tag, category in TAG_CATALOG.items() if category == Category.CREDIT_HOURS
) | frozenset({"聯誼性", "學術性", "康樂性", "體育性", "服務性"})


def _compile(rules: dict[str, list[str]]) -> dict[str, re.Pattern[str]]:
    return {tag: re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE) for tag, patterns in rules.items()}


_TITLE = _compile(TITLE_RULES)
_TEXT = _compile(TEXT_RULES)
_HOST = _compile(HOST_RULES)
_NEGATION = re.compile(NEGATION)
_SKIP = re.compile(SKIP_SENTENCE)


class TagResult(NamedTuple):
    tags: list[str]
    perks: str | None  # 命中福利的句子（以「；」串接，最多 200 字），給 Event.perks


def split_sentences(text: str) -> list[str]:
    """依標點、符號與編號切句，去掉空白與重複的句子（場次說明常和活動內容重複）。"""
    seen: dict[str, None] = {}
    for part in _SENTENCE_SPLIT.split(text or ""):
        sentence = _NUMBERING.sub("", " ".join(part.split())).strip(" ，,、：:")
        if sentence:
            seen.setdefault(sentence, None)
    return list(seen)


def is_negated(sentence: str, start: int, end: int | None = None) -> bool:
    """關鍵字（sentence[start:end]）前面、同一子句內 NEGATION_WINDOW 個字裡有沒有否定詞。

    否定詞可以跨進關鍵字本身：「不提供午餐」的命中是從「提供」開始，往前只看得到「不」，
    所以連同關鍵字一起比對；但否定詞一定要從關鍵字前面開始（「提供無糖飲料」的「無」不算）。
    """
    end = start if end is None else end
    window_start = max(0, start - NEGATION_WINDOW)
    # 子句邊界：否定詞只看到最近的逗號為止
    boundary = list(_CLAUSE_BOUNDARY.finditer(sentence, window_start, start))
    if boundary:
        window_start = boundary[-1].end()
    return any(m.start() < start for m in _NEGATION.finditer(sentence, window_start, end))


def _affirmed(pattern: re.Pattern[str], sentence: str) -> re.Match[str] | None:
    """句子裡只要有一處命中且沒被否定就算數（同一句「提供餐卷…惟不提供餐券」→ 算）。回傳第一處肯定的命中。"""
    return next((m for m in pattern.finditer(sentence) if not is_negated(sentence, m.start(), m.end())), None)


def _excerpt(sentence: str, matches: list[re.Match[str]]) -> str:
    """句子太長時只留命中關鍵字附近的文字，LINE 卡片才看得到重點。"""
    if len(sentence) <= PERK_CONTEXT * 2:
        return sentence
    start = max(0, min(m.start() for m in matches) - PERK_CONTEXT)
    end = min(len(sentence), max(m.end() for m in matches) + PERK_CONTEXT)
    return ("…" if start else "") + sentence[start:end].strip() + ("…" if end < len(sentence) else "")


def _join_perks(sentences: list[str]) -> str | None:
    if not sentences:
        return None
    text = "；".join(sentences)
    return text if len(text) <= MAX_PERKS_LEN else text[: MAX_PERKS_LEN - 1] + "…"


def infer_tags(title: str | None, text: str | None = None, host: str | None = None) -> TagResult:
    """依關鍵字規則推斷標籤。

    title：活動名稱＋場次名稱（只用來判斷類型與主題）
    text：活動內容＋場次說明等內文（和 title 一起用來判斷福利）
    host：承辦單位（只用來判斷系學會）

    回傳的標籤依 TAG_CATALOG 的順序排列、不重複、最多 MAX_TAGS 個；
    學習護照類別不在這裡處理（Event 會依 learning_passport_hours 自動帶入）。
    """
    title = title or ""
    found: set[str] = {tag for tag, pattern in _TITLE.items() if pattern.search(title)}
    found |= {tag for tag, pattern in _HOST.items() if host and pattern.search(host)}

    perk_sentences: list[str] = []
    for sentence in split_sentences(f"{title}\n{text or ''}"):
        if _SKIP.search(sentence):
            continue
        hits = {tag: m for tag, pattern in _TEXT.items() if (m := _affirmed(pattern, sentence))}
        if hits:
            found.update(hits)
            excerpt = _excerpt(sentence, list(hits.values()))
            # 活動內容和場次說明常只差在別處，截出來的片段一樣時只留一次
            if excerpt not in perk_sentences:
                perk_sentences.append(excerpt)

    tags = [tag for tag in TAG_CATALOG if tag in found][:MAX_TAGS]
    return TagResult(tags=tags, perks=_join_perks(perk_sentences))
