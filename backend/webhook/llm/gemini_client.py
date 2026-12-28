"""Gemini 的 LLMClient：JSON schema 結構化輸出。"""

from __future__ import annotations

from collections.abc import Sequence

from google import genai
from google.genai import types

from .client import ImageInput, LLMClient, SchemaT, TokenUsage


class GeminiLLMClient(LLMClient):
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout: float,
        max_output_tokens: int | None = None,
    ):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.last_usage = None

    def structured(
        self, *, instructions: str, input: str, schema: type[SchemaT], images: Sequence[ImageInput] = ()
    ) -> SchemaT:
        self.last_usage = None
        options = types.HttpOptions(
            # Gemini 伺服器要求期限至少 10 秒；用戶端仍在 timeout 秒後放棄
            headers={"X-Server-Timeout": str(max(10, int(self.timeout) + 5))},
            timeout=int(self.timeout * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),  # 不重試，失敗交給任務層退回
        )
        contents: list = [input, *(types.Part.from_bytes(data=i.data, mime_type=i.mime_type) for i in images)]
        with genai.Client(api_key=self.api_key, http_options=options) as client:
            response = client.models.generate_content(
                model=self.model,
                contents=contents if images else input,
                config=types.GenerateContentConfig(
                    system_instruction=instructions,
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                    max_output_tokens=self.max_output_tokens,
                ),
            )

        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
            output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
            self.last_usage = TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=int(getattr(usage, "total_token_count", 0) or (input_tokens + output_tokens)),
            )

        return schema.model_validate_json(response.text or "")
