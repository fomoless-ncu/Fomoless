"""匯入時補標：沿用 webhook LLM 介面，所有建議經過目錄、原文及數量驗證。

此模組處理單一活動的模型呼叫與驗證，不直接讀寫活動資料表。
呼叫順序為：判斷是否缺少類型 → 準備已遮蔽個資的輸入 → 呼叫模型 →
確認依據出現在活動內文 → 套用共用標籤規則 → 回傳新增標籤與原文。

持久化快取與合併寫入由 shared.import_portal.upsert_events() 負責，
因此相同活動是否需要重算，必須在進入本模組之前判斷。
"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache

import boto3
from botocore.config import Config

# 和 webhook 一樣用 llm.* 匯入：測試的搜尋路徑含 backend/webhook，Lambda 由 ActivityTaggingLayer 提供。
# 重用第一階段的 schema、供應商工廠與驗證規則，避免線上／離線各維護一份實作。
from llm.activity_tagging import (
    MAX_TAGS,
    ActivityTagger,
    TaggingOutput,
    build_tagging_input_from_event,
    merge_and_validate_tags,
)
from llm.factory import create_activity_tagger
from shared.models import TAG_CATALOG, Category, Event

logger = logging.getLogger(__name__)


class TaggingUnavailable(Exception):
    """暫時無法補標；匯入保留規則結果，下次允許重試。

    與「模型成功回傳空清單」區分：空清單可以快取，本例外代表這次沒有可靠結果，
    upsert 不應寫入成功快取標記。時間預算不足時也使用同一個失敗契約。
    """


def needs_llm_tagging(tags: list[str]) -> bool:
    """判斷還有沒有補標空間，且目前是否缺少活動類型。

    例如只有「餐點」「人文藝術」仍看不出活動形式或主題，應交由 LLM 補標。
    FORMAT、CAREER、ENTERTAINMENT_OTHER、CLUB 任一類標籤即代表已分類；
    未知標籤不算類型，達到總數上限時也不再支付模型呼叫成本。
    """
    return len(tags) < MAX_TAGS and not any(
        TAG_CATALOG.get(tag) not in (None, Category.CREDIT_HOURS, Category.FREE_PERKS) for tag in tags
    )


@lru_cache(maxsize=8)
def _ssm_secret(prefix: str, name: str) -> str:
    """解密讀取 SSM 金鑰，並在同一 Python 程序內重用成功讀取的值。

    prefix 也列入快取鍵，避免 dev／prod 路徑混用。lru_cache 不會快取例外，
    因此暫時讀取失敗仍可重試；這是金鑰快取，與 DynamoDB 的活動補標快取不同。
    """
    # 金鑰讀取同樣會消耗匯入時間；限制連線、讀取時間且只嘗試一次。
    ssm = boto3.client("ssm", config=Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1}))
    return ssm.get_parameter(Name=f"{prefix.rstrip('/')}/{name}", WithDecryption=True)["Parameter"]["Value"]


def _get_secret(name: str) -> str:
    """優先使用本機環境變數；空白或未設定時改讀目前環境的 Parameter Store。"""
    # 名稱與既有 LLM factory 的契約一致，不把金鑰寫入 prompt 或日誌。
    env_name = {"azure-openai-api-key": "AZURE_OPENAI_API_KEY", "gemini-api-key": "GEMINI_API_KEY"}[name]
    return os.getenv(env_name, "").strip() or _ssm_secret(os.getenv("SSM_PREFIX", "/fomoless/dev"), name)


def _original_evidence(evidence: str, sources: list[str]) -> str | None:
    """將模型所見的空白正規化片段對應回原文，找不到時回傳 None。

    只容許空白形式不同，例如「動手 製作」可對應「動手\n製作」；
    不接受同義改寫、增字或跨欄位拼接。回傳原始 match，保證儲存值是來源子字串。
    """
    # escape 每段文字，避免活動中的括號、加號等符號被當成 regex 指令。
    pattern = r"\s+".join(re.escape(word) for word in evidence.split())
    if not pattern:
        return None
    for source in sources:
        match = re.search(pattern, source)
        # 還原後的原文可能比正規化片段長，因此再次檢查依據的 200 字上限。
        if match and len(match.group()) <= 200:
            return match.group()
    return None


def suggest_tags(
    event: Event,
    existing_tags: list[str],
    *,
    tagger: ActivityTagger | None = None,
    raise_on_error: bool = False,
) -> list[tuple[str, str]]:
    """回傳新增標籤及原文依據，失敗回傳 []。

    event 是規則轉換後的活動；existing_tags 是本次必須保留的既有標籤。
    tagger 可注入假模型供離線測試使用，未提供時才建立實際供應商實作。
    匯入使用 raise_on_error=True，讓 upsert 回退規則結果且不把暫時失敗快取。
    不修改 event 或 existing_tags，也不讓 LLM 推測結構化的學習護照時數。
    """
    if not needs_llm_tagging(existing_tags):
        return []
    try:
        # 共用 builder 會遮蔽自由文字中的個資、限制長度並整理空白。
        # 複製 existing_tags，讓呼叫端的規則清單不受模型或後續合併影響。
        request = build_tagging_input_from_event(event).model_copy(update={"existing_tags": list(existing_tags)})
        if tagger is None:
            # 單次呼叫 timeout 與整批 budget 分開管理；整批 budget 由 ingest 檢查。
            timeout = float(os.getenv("LLM_TAGGING_TIMEOUT_SECONDS", "10"))
            if not 0 < timeout <= 30:
                raise ValueError("LLM_TAGGING_TIMEOUT_SECONDS must be in (0, 30]")
            tagger = create_activity_tagger(
                _get_secret,
                provider=os.getenv("TAGGING_AI_PROVIDER", "azure"),
                timeout=timeout,
            )
        output = tagger.tag(request)
        # 不信任供應商回傳的物件；即使 fake 或 SDK 跳過驗證也會再次套用 schema。
        output = TaggingOutput.model_validate(output.model_dump())
        # 標題、主辦單位、講者可協助模型理解活動，但不能單獨作為新增標籤的原文依據。
        # 先濾除不在內文的建議，再套用總數上限，避免無效建議占用有效標籤的名額。
        sources = [text for text in (event.description, event.session_description, event.perks) if text]
        originals = {
            suggestion.evidence: _original_evidence(suggestion.evidence, sources) for suggestion in output.suggestions
        }
        output = TaggingOutput(suggestions=[s for s in output.suggestions if originals[s.evidence] is not None])
        merged = merge_and_validate_tags(request, output)
        # 共用驗證負責目錄、時數限制、重複與上限；對外只回傳新增部分，既有標籤由 upsert 保留。
        result = []
        for suggestion in merged.added:
            original = originals[suggestion.evidence]
            if original is not None:
                result.append((suggestion.tag, original))
        return result
    except Exception as exc:
        if raise_on_error:
            # 只傳遞錯誤類別，隱藏可能含請求內文的例外鏈；由 upsert 決定規則回退與重試。
            raise TaggingUnavailable(type(exc).__name__) from None
        logger.warning("LLM tagging fallback event_id=%s error=%s", event.event_id, type(exc).__name__)
        return []
