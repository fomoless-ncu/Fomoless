"""Azure OpenAI 的 LLMClient：Responses API 結構化輸出。"""

from __future__ import annotations

from openai import OpenAI

from .client import LLMClient, SchemaT, TokenUsage


class AzureLLMClient(LLMClient):
    """base_url 是 Azure 的 /openai/v1/ 網址；deployment 是實際的部署名稱。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        deployment: str,
        timeout: float,
        max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ):
        self.base_url = base_url
        self.api_key = api_key
        self.deployment = deployment
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort
        self.last_usage = None

    def structured(self, *, instructions: str, input: str, schema: type[SchemaT]) -> SchemaT:
        self.last_usage = None
        request: dict = {
            "model": self.deployment,
            "instructions": instructions,
            "input": input,
            "text_format": schema,
            "store": False,             # 不讓 Azure 保存請求內容
        }
        if self.max_output_tokens is not None:
            request["max_output_tokens"] = self.max_output_tokens
        if self.reasoning_effort is not None:
            request["reasoning"] = {"effort": self.reasoning_effort}

        # 不重試：學生在等回覆，失敗交給任務層退回
        with OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, max_retries=0) as client:
            response = client.responses.parse(**request)

        usage = getattr(response, "usage", None)
        if usage is not None:
            input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            self.last_usage = TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=int(getattr(usage, "total_tokens", 0) or (input_tokens + output_tokens)),
            )

        parsed = response.output_parsed
        if parsed is None:
            raise ValueError("Azure 未回傳可解析的結構化結果")
        # SDK 回傳的物件可能略過驗證（例如 model_construct），重新驗證一次
        return schema.model_validate(parsed.model_dump())
