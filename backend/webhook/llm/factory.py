"""依環境設定建立 LLMClient、使用它的任務（活動查詢解析、活動補標籤），以及 Jev 輸入路由的意圖分類器。

供應商只在 create_llm_client() 選一次；任務只決定自己的參數（逾時、輸出上限等）。
SDK 在用到時才 import，webhook 冷啟動時不載入用不到的供應商。
Jev 不是 LLM（只回機率、不生成文字），所以不走 LLMClient，由 create_intent_classifier() 另外建立。
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from .activity_query import ActivityQueryParser
from .client import LLMClient

if TYPE_CHECKING:
    from .activity_tagging import ActivityTagger
    from .host_submission import HostExtractor

QUERY_TIMEOUT_SECONDS = 8.0  # 查詢在學生等待回覆時執行，要短
# 查詢的推理強度：gpt-5-mini 預設（medium）p95 6.4 秒、偶爾逾時；low 降到 4.3 秒，minimal 會答錯時數類別（#69）。
# 只對 Azure 推理模型有效，Gemini 忽略；換成不支援推理參數的模型時要改成 None。
QUERY_REASONING_EFFORT = "low"
TAGGING_TIMEOUT_SECONDS = 30.0  # 補標籤在匯入時執行，可以等久一點
# 投稿預填：主辦方在網頁上等，HTTP API 最長約 30 秒，要留時間給冷啟動
SUBMISSION_TIMEOUT_SECONDS = 20.0
SUBMISSION_MAX_OUTPUT_TOKENS = 4096
TAGGING_MAX_OUTPUT_TOKENS = 4096  # Azure 推理模型的推理 token 也算在輸出上限內，要留足夠空間


def required_setting(name: str) -> str:
    """讀取必要設定，缺少時回報設定名稱。"""
    value = os.getenv(name, "").strip()

    if not value:
        raise ValueError(f"缺少環境設定：{name}")

    return value


def preload_llm_sdk(provider: str | None = None) -> str | None:
    """依 AI_PROVIDER 預先載入對應供應商模組與 SDK，不載入另一家；未設定或不支援時略過。"""
    selected = (provider or os.getenv("AI_PROVIDER") or "").strip().lower()
    if selected == "azure":
        importlib.import_module(".azure_client", __package__)
        return "azure"
    if selected == "gemini":
        importlib.import_module(".gemini_client", __package__)
        return "gemini"
    return None


def create_llm_client(
    get_secret: Callable[[str], str],
    *,
    timeout: float,
    provider: str | None = None,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> LLMClient:
    """依 AI_PROVIDER（或指定 provider）建立 LLMClient，缺少設定時回報錯誤、不讀金鑰。

    reasoning_effort 只有 Azure 推理模型會用到，Gemini 忽略。
    """
    selected = (provider or required_setting("AI_PROVIDER")).strip().lower()

    if selected == "azure":
        from .azure_client import AzureLLMClient

        return AzureLLMClient(
            base_url=required_setting("AZURE_OPENAI_BASE_URL"),
            deployment=required_setting("AZURE_OPENAI_DEPLOYMENT"),
            api_key=get_secret("azure-openai-api-key"),
            timeout=timeout,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
        )

    if selected == "gemini":
        from .gemini_client import GeminiLLMClient

        return GeminiLLMClient(
            model=required_setting("GEMINI_MODEL"),
            api_key=get_secret("gemini-api-key"),
            timeout=timeout,
            max_output_tokens=max_output_tokens,
        )

    raise ValueError(f"不支援的 AI_PROVIDER：{selected}")


def create_query_parser(get_secret: Callable[[str], str]) -> ActivityQueryParser:
    """建立活動查詢解析器（webhook 使用）。"""
    return ActivityQueryParser(
        create_llm_client(
            get_secret,
            timeout=QUERY_TIMEOUT_SECONDS,
            reasoning_effort=QUERY_REASONING_EFFORT,
        )
    )


def create_intent_classifier(get_secret: Callable[[str], str]):
    """依 INTENT_CLASSIFIER 建立 Jev 輸入路由的分類器；rules（預設）回傳 None，只用規則判斷。

    jev 模式讀取金鑰 jev-api-key（本機用環境變數 JEV_API_KEY），端點與模型可用
    JEV_ENDPOINT、JEV_MODEL 換成 OpenRouter 等相容服務。缺少金鑰時拋出例外，由呼叫端退回規則。
    """
    mode = os.getenv("INTENT_CLASSIFIER", "rules").strip().lower()

    if mode == "rules":
        return None

    if mode == "jev":
        from .jev_router import (
            DEFAULT_JEV_ENDPOINT,
            DEFAULT_JEV_MODEL,
            DEFAULT_TIMEOUT_SECONDS,
            JevIntentClassifier,
        )

        return JevIntentClassifier(
            api_key=get_secret("jev-api-key"),
            endpoint=os.getenv("JEV_ENDPOINT", "").strip() or DEFAULT_JEV_ENDPOINT,
            model=os.getenv("JEV_MODEL", "").strip() or DEFAULT_JEV_MODEL,
            timeout=float(os.getenv("JEV_TIMEOUT_SECONDS", "").strip() or DEFAULT_TIMEOUT_SECONDS),
        )

    raise ValueError(f"不支援的 INTENT_CLASSIFIER：{mode}")


def create_activity_tagger(
    get_secret: Callable[[str], str],
    *,
    provider: str | None = None,
    timeout: float = TAGGING_TIMEOUT_SECONDS,
) -> ActivityTagger:
    """建立活動補標籤器（匯入流程與實驗腳本使用）。"""
    from .activity_tagging import ActivityTagger

    return ActivityTagger(
        create_llm_client(
            get_secret,
            provider=provider,
            timeout=timeout,
            max_output_tokens=TAGGING_MAX_OUTPUT_TOKENS,
            reasoning_effort="low",
        )
    )


def create_host_extractor(get_secret: Callable[[str], str]) -> HostExtractor:
    """建立投稿文案的擷取器（投稿 API 使用）。"""
    from .host_submission import HostExtractor

    return HostExtractor(
        create_llm_client(
            get_secret,
            timeout=SUBMISSION_TIMEOUT_SECONDS,
            max_output_tokens=SUBMISSION_MAX_OUTPUT_TOKENS,
            reasoning_effort="low",
        )
    )
