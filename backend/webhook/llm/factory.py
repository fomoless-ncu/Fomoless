"""依環境設定建立 LLMClient，以及使用它的任務（活動查詢解析、活動補標籤）。

供應商只在 create_llm_client() 選一次；任務只決定自己的參數（逾時、輸出上限等）。
SDK 在用到時才 import，webhook 冷啟動時不載入用不到的供應商。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from .activity_query import ActivityQueryParser
from .client import LLMClient

if TYPE_CHECKING:
    from .activity_tagging import ActivityTagger

QUERY_TIMEOUT_SECONDS = 8.0      # 查詢在學生等待回覆時執行，要短
TAGGING_TIMEOUT_SECONDS = 30.0   # 補標籤在匯入時執行，可以等久一點
TAGGING_MAX_OUTPUT_TOKENS = 4096  # Azure 推理模型的推理 token 也算在輸出上限內，要留足夠空間


def required_setting(name: str) -> str:
    """讀取必要設定，缺少時回報設定名稱。"""
    value = os.getenv(name, "").strip()

    if not value:
        raise ValueError(f"缺少環境設定：{name}")

    return value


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
    return ActivityQueryParser(create_llm_client(get_secret, timeout=QUERY_TIMEOUT_SECONDS))


def create_activity_tagger(
    get_secret: Callable[[str], str],
    *,
    provider: str | None = None,
    timeout: float = TAGGING_TIMEOUT_SECONDS,
) -> ActivityTagger:
    """建立活動補標籤器（匯入流程與實驗腳本使用）。"""
    from .activity_tagging import ActivityTagger

    return ActivityTagger(create_llm_client(
        get_secret,
        provider=provider,
        timeout=timeout,
        max_output_tokens=TAGGING_MAX_OUTPUT_TOKENS,
        reasoning_effort="low",
    ))
