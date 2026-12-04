"""Azure OpenAI 活動貼標籤實作，沿用 Responses API 結構化輸出。"""

from __future__ import annotations

from openai import OpenAI

from .activity_tagging import (
    ActivityTagger,
    TAGGING_PROMPT,
    TaggingInput,
    TaggingOutput,
    TokenUsage,
)


class AzureActivityTagger(ActivityTagger):
    """base_url 為 Azure 的 /openai/v1/ 網址；deployment 使用實際部署名稱。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        deployment: str,
        timeout: float = 30.0,
        max_output_tokens: int = 4096,
        reasoning_effort: str | None = "low",
    ):
        self.base_url = base_url
        self.api_key = api_key
        self.deployment = deployment
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort
        self.last_usage: TokenUsage | None = None

    def tag(self, request: TaggingInput) -> TaggingOutput:
        self.last_usage = None
        parse_kwargs: dict = {
            "model": self.deployment,
            "instructions": TAGGING_PROMPT,
            "input": request.to_prompt(),
            "text_format": TaggingOutput,
            "max_output_tokens": self.max_output_tokens,
            "store": False,
        }
        if self.reasoning_effort is not None:
            parse_kwargs["reasoning"] = {"effort": self.reasoning_effort}

        with OpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            timeout=self.timeout,
            max_retries=0,
        ) as client:
            response = client.responses.parse(**parse_kwargs)

        usage = getattr(response, "usage", None)
        if usage is not None:
            input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            total_tokens = int(
                getattr(usage, "total_tokens", 0) or (input_tokens + output_tokens)
            )
            self.last_usage = TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
            )

        if response.output_parsed is None:
            raise ValueError("Azure 未回傳可解析的活動標籤結果")

        return TaggingOutput.model_validate(response.output_parsed.model_dump())
