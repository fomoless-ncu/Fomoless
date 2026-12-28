"""LLM 供應商層：只負責「給指令、輸入和 schema，拿回驗證過的結構化結果」。

任務（查詢解析、補標籤、推播文案、海報辨識……）只寫 prompt 和 schema，
呼叫同一個 LLMClient；新增供應商只要多一個 LLMClient 實作，任務程式不用改。
架構決策見 docs/adr/0003-llm-client-layer.md。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel

SchemaT = TypeVar("SchemaT", bound=BaseModel)


@dataclass(frozen=True)
class TokenUsage:
    """單次模型呼叫的 token 用量，供成本統計使用。"""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class ImageInput:
    """附在輸入裡的圖片（目前只有投稿海報用到）。"""

    data: bytes
    mime_type: str


class LLMClient(ABC):
    """結構化輸出的模型用戶端（Azure／Gemini 各一個實作）。

    失敗（逾時、API 錯誤、回應不符合 schema）一律拋出例外，由任務層決定怎麼退回。
    """

    last_usage: TokenUsage | None = None

    @abstractmethod
    def structured(
        self, *, instructions: str, input: str, schema: type[SchemaT], images: Sequence[ImageInput] = ()
    ) -> SchemaT:
        """以 instructions 為系統指令處理 input（可附圖片），回傳通過 schema 驗證的結果。"""
