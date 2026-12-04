"""Gemini 活動貼標籤實作，沿用既有 SDK 與結構化 JSON 輸出。"""

from __future__ import annotations

from google import genai
from google.genai import types

from .activity_tagging import (
    ActivityTagger,
    TAGGING_PROMPT,
    TaggingInput,
    TaggingOutput,
    TokenUsage,
)


class GeminiActivityTagger(ActivityTagger):
    """ActivityTagger 的 Gemini 實作。"""

    def __init__(self, *, api_key: str, model: str, timeout: float = 30.0):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.last_usage: TokenUsage | None = None

    def tag(self, request: TaggingInput) -> TaggingOutput:
        self.last_usage = None
        timeout_ms = int(self.timeout * 1000)
        server_timeout = max(10, int(self.timeout) + 5)
        options = types.HttpOptions(
            headers={"X-Server-Timeout": str(server_timeout)},
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        )
        with genai.Client(api_key=self.api_key, http_options=options) as client:
            response = client.models.generate_content(
                model=self.model,
                contents=request.to_prompt(),
                config=types.GenerateContentConfig(
                    system_instruction=TAGGING_PROMPT,
                    response_mime_type="application/json",
                    response_json_schema=TaggingOutput.model_json_schema(),
                    max_output_tokens=2048,
                ),
            )

        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
            output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
            total_tokens = int(
                getattr(usage, "total_token_count", 0) or (input_tokens + output_tokens)
            )
            self.last_usage = TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
            )

        return TaggingOutput.model_validate_json(response.text or "")
