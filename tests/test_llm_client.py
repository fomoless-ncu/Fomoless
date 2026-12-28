"""LLM 供應商層（#50 ④）：任務只依賴 LLMClient，用假的 client 就能測，不用 mock SDK。"""

import pytest

from llm.activity_push import (
    PUSH_PROMPT,
    ActivityPushWriter,
    PushCandidate,
    PushDraft,
    PushInput,
)
from llm.activity_query import QUERY_PROMPT, ActivityQuery, ActivityQueryParser
from llm.activity_tagging import (
    TAGGING_PROMPT,
    ActivityTagger,
    TaggingOutput,
    TagSuggestion,
    build_tagging_input,
)
from llm.client import ImageInput, LLMClient, TokenUsage
from llm.host_submission import HOST_SUBMISSION_PROMPT, HostExtraction, HostExtractor


class FakeLLMClient(LLMClient):
    """記下收到的指令與 schema，回傳指定的結果。"""

    def __init__(self, result, usage=None, error=None):
        self.result, self.usage, self.error = result, usage, error
        self.calls = []

    def structured(self, *, instructions, input, schema, images=()):
        call = {"instructions": instructions, "input": input, "schema": schema}
        self.calls.append(call | {"images": list(images)} if images else call)
        self.last_usage = self.usage
        if self.error:
            raise self.error
        return self.result


def test_query_parser_sends_prompt_and_schema():
    expected = ActivityQuery(period="this_week", tags=["講座"])
    llm = FakeLLMClient(expected)

    assert ActivityQueryParser(llm).parse("這週有講座嗎") == expected
    assert llm.calls == [{"instructions": QUERY_PROMPT, "input": "這週有講座嗎", "schema": ActivityQuery}]


def test_tagger_sends_prompt_schema_and_keeps_usage():
    request = build_tagging_input(event_id="e1", title="插花工作坊", description="基礎插花教學")
    expected = TaggingOutput(suggestions=[TagSuggestion(tag="工作坊", evidence="基礎插花教學")])
    usage = TokenUsage(input_tokens=300, output_tokens=40, total_tokens=340)
    llm = FakeLLMClient(expected, usage=usage)
    tagger = ActivityTagger(llm)

    assert tagger.tag(request) == expected
    assert tagger.last_usage == usage
    assert llm.calls[0]["instructions"] == TAGGING_PROMPT
    assert llm.calls[0]["schema"] is TaggingOutput
    assert llm.calls[0]["input"] == request.to_prompt()


def test_push_writer_sends_prompt_and_schema():
    request = PushInput(
        user_tags=["工作坊"],
        events=[PushCandidate(event_id="e1", title="插花工作坊", tags=["工作坊"], summary="基礎插花教學")],
    )
    expected = PushDraft(
        opening="這週有符合你興趣的活動！", recommendations=[{"event_id": "e1", "reason": "適合喜歡實作的你。"}]
    )
    llm = FakeLLMClient(expected)

    assert ActivityPushWriter(llm).generate(request) == expected
    assert llm.calls == [{"instructions": PUSH_PROMPT, "input": request.to_prompt(), "schema": PushDraft}]


def test_task_errors_propagate_for_caller_fallback():
    """供應商失敗時任務直接拋出例外，由呼叫端（webhook、匯入）決定怎麼退回。"""
    tagger = ActivityTagger(FakeLLMClient(None, error=TimeoutError()))

    with pytest.raises(TimeoutError):
        tagger.tag(build_tagging_input(event_id="e1", title="講座"))
    assert tagger.last_usage is None


def test_host_extractor_sends_poster_as_image():
    expected = HostExtraction.model_construct()
    llm = FakeLLMClient(expected)
    image = ImageInput(b"jpeg", "image/jpeg")

    assert HostExtractor(llm).from_poster(image) is expected
    assert llm.calls[0]["images"] == [image]
    assert llm.calls[0]["instructions"] == HOST_SUBMISSION_PROMPT
    HostExtractor(llm).from_copy("文案")
    assert "images" not in llm.calls[1]


class _Usage:
    input_tokens = output_tokens = total_tokens = 1


def test_azure_client_embeds_image_as_data_url(monkeypatch):
    from llm import azure_client

    sent = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.responses = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def parse(self, **request):
            sent.update(request)
            return type("Response", (), {"usage": _Usage(), "output_parsed": ActivityQuery(period="this_week")})()

    monkeypatch.setattr(azure_client, "OpenAI", FakeOpenAI)
    client = azure_client.AzureLLMClient(base_url="https://x", api_key="k", deployment="d", timeout=1)
    client.structured(instructions="i", input="讀圖", schema=ActivityQuery, images=[ImageInput(b"abc", "image/png")])

    assert sent["store"] is False
    text, image = sent["input"][0]["content"]
    assert text == {"type": "input_text", "text": "讀圖"}
    assert image["image_url"] == "data:image/png;base64,YWJj"

    client.structured(instructions="i", input="純文字", schema=ActivityQuery)
    assert sent["input"] == "純文字"


def test_gemini_client_sends_image_part(monkeypatch):
    from llm import gemini_client

    sent = {}

    class FakeGenai:
        def __init__(self, **kwargs):
            self.models = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def generate_content(self, **request):
            sent.update(request)
            return type("Response", (), {"usage_metadata": None, "text": '{"period": "this_week"}'})()

    monkeypatch.setattr(gemini_client.genai, "Client", FakeGenai)
    client = gemini_client.GeminiLLMClient(api_key="k", model="m", timeout=1)
    client.structured(instructions="i", input="讀圖", schema=ActivityQuery, images=[ImageInput(b"abc", "image/png")])

    text, image = sent["contents"]
    assert text == "讀圖"
    assert (image.inline_data.data, image.inline_data.mime_type) == (b"abc", "image/png")


def test_host_extraction_schema_is_valid_for_azure_strict_mode():
    """Azure 結構化輸出要求每個欄位都是必填、不允許多餘欄位；SDK 在本機就會檢查。"""
    from openai.lib._pydantic import to_strict_json_schema

    schema = to_strict_json_schema(HostExtraction)
    assert set(schema["required"]) == set(HostExtraction.model_fields)
    assert schema["additionalProperties"] is False
