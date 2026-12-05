"""依環境設定建立活動查詢解析器、活動貼標籤器與 Jev 輸入路由的意圖分類器。"""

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
