"""依環境設定建立活動查詢解析器與活動貼標籤器。"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from .activity_query import ActivityQueryParser

if TYPE_CHECKING:
    from .activity_tagging import ActivityTagger


def required_setting(name: str) -> str:
    """讀取必要設定，缺少時回報設定名稱。"""
    value = os.getenv(name, "").strip()

    if not value:
        raise ValueError(f"缺少環境設定：{name}")

    return value


def create_query_parser(
    get_secret: Callable[[str], str],
) -> ActivityQueryParser:
    """依必要設定 AI_PROVIDER 建立解析器，缺少設定時回報錯誤。"""
    provider = required_setting("AI_PROVIDER").lower()

    if provider == "azure":
        from .azure_query import AzureActivityQueryParser

        return AzureActivityQueryParser(
            base_url=required_setting("AZURE_OPENAI_BASE_URL"),
            deployment=required_setting("AZURE_OPENAI_DEPLOYMENT"),
            api_key=get_secret("azure-openai-api-key"),
        )

    if provider == "gemini":
        from .gemini_query import GeminiActivityQueryParser

        return GeminiActivityQueryParser(
            model=required_setting("GEMINI_MODEL"),
            api_key=get_secret("gemini-api-key"),
        )

    raise ValueError(f"不支援的 AI_PROVIDER：{provider}")


def create_activity_tagger(
    get_secret: Callable[[str], str],
    *,
    provider: str | None = None,
    timeout: float = 30.0,
) -> ActivityTagger:
    """依 AI_PROVIDER（或指定 provider）建立活動貼標籤器，缺少設定時回報錯誤。"""
    selected = (provider or required_setting("AI_PROVIDER")).strip().lower()

    if selected == "azure":
        from .azure_tagging import AzureActivityTagger

        return AzureActivityTagger(
            base_url=required_setting("AZURE_OPENAI_BASE_URL"),
            deployment=required_setting("AZURE_OPENAI_DEPLOYMENT"),
            api_key=get_secret("azure-openai-api-key"),
            timeout=timeout,
        )

    if selected == "gemini":
        from .gemini_tagging import GeminiActivityTagger

        return GeminiActivityTagger(
            model=required_setting("GEMINI_MODEL"),
            api_key=get_secret("gemini-api-key"),
            timeout=timeout,
        )

    raise ValueError(f"不支援的 AI_PROVIDER：{selected}")
