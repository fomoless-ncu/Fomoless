"""活動 LLM 補貼標籤的契約、防幻覺驗證、供應商介面與工廠測試；不連線外部 API。"""

import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.activity_tagging import (  # noqa: E402
    ActivityTagger,
    LLM_ALLOWED_TAGS,
    LLM_ALLOWED_TAG_SET,
    MAX_TAGS,
    TAGGING_PROMPT,
    TagSuggestion,
    TaggingInput,
    TaggingOutput,
    TokenUsage,
    build_tagging_input,
    build_tagging_input_from_event,
    evidence_exists_in_source,
    has_type_tag,
    merge_and_validate_tags,
)
from llm.azure_tagging import AzureActivityTagger  # noqa: E402
from llm.factory import create_activity_tagger  # noqa: E402
from llm.gemini_tagging import GeminiActivityTagger  # noqa: E402
from shared.adapters.portal import from_portal_crawler  # noqa: E402
from shared.models import Category, TAG_CATALOG  # noqa: E402
from shared.privacy import MASK  # noqa: E402


@pytest.fixture(autouse=True)
def forbid_network_in_tagging_tests(monkeypatch):
    """單元測試攔截 socket／DNS，確保不會誤連真實模型服務。"""

    def fail(*args, **kwargs):
        raise AssertionError("Network access is forbidden in tagging unit tests")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)


def sample_input(**overrides) -> TaggingInput:
    defaults = {
        "event_id": "crawler_portal-abc123",
        "title": "花間有智慧｜花藝手作與佛法生活智慧體驗｜插花課程",
        "host": "拾善團",
        "description": "活動結合基礎插花教學、甜點茶聚，兩人同行免費享用小點心與飲料。",
        "existing_tags": ["人文藝術"],
    }
    defaults.update(overrides)
    return build_tagging_input(**defaults)


def test_allowed_tags_match_tag_catalog_excluding_credit_hours():
    expected = {t for t, c in TAG_CATALOG.items() if c != Category.CREDIT_HOURS}
    assert LLM_ALLOWED_TAG_SET == expected
    assert len(LLM_ALLOWED_TAGS) == len(expected)
    assert "人文藝術" not in LLM_ALLOWED_TAG_SET
    assert "AI／科技" in LLM_ALLOWED_TAG_SET
    for tag in LLM_ALLOWED_TAGS:
        assert tag in TAGGING_PROMPT


@pytest.mark.parametrize(
    "tags, expected",
    [
        ([], False),
        (["人文藝術"], False),
        (["自我探索與生涯規劃", "國際視野"], False),
        (["講座"], True),
        (["人文藝術", "電影"], True),
        (["餐點"], True),
        (["不存在標籤"], False),
    ],
)
def test_has_type_tag_excludes_learning_passport(tags, expected):
    assert has_type_tag(tags) is expected


def test_build_tagging_input_redacts_pii_and_deduplicates_descriptions():
    req = build_tagging_input(
        event_id="evt-1",
        title="校園活動",
        activity_title="校園活動",
        description="請洽王小姐 03-0000000 分機：57312 或 test@example.org",
        session_description="請洽王小姐 03-0000000 分機：57312 或 test@example.org",
        existing_tags=["人文藝術", "人文藝術"],
    )
    assert req.activity_title is None
    assert req.session_description is None
    assert req.existing_tags == ["人文藝術"]
    prompt_json = req.to_prompt()
    for pii in ("王小姐", "03-0000000", "57312", "test@example.org"):
        assert pii not in prompt_json
    assert MASK in (req.description or "")


def test_build_tagging_input_from_event_includes_session_description():
    fixture = Path(__file__).parent / "fixtures" / "portal" / "full_2590.json"
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    raw["raw_fields"]["場次說明"] = "本場次額外提供美味餐盒與抽獎機會"
    ev = from_portal_crawler(raw)
    req = build_tagging_input_from_event(ev, raw_item=raw)
    assert req.event_id == ev.event_id
    assert req.session_description == "本場次額外提供美味餐盒與抽獎機會"
    assert req.existing_tags == ev.tags


def test_evidence_exists_in_source_handles_whitespace_and_rejects_hallucinations():
    sources = ["活動結合\xa0基礎插花教學，免費享用\n小點心與飲料。"]
    assert evidence_exists_in_source("基礎插花教學", sources)
    assert evidence_exists_in_source("免費享用 小點心與飲料", sources)
    assert not evidence_exists_in_source("贈送精美禮品", sources)
    assert not evidence_exists_in_source("花", sources)  # 太短
    assert not evidence_exists_in_source("！！", sources)  # 無實質文字
    assert not evidence_exists_in_source(MASK, [f"聯絡人：{MASK}"])


def test_merge_and_validate_tags_enforces_all_rules():
    req = sample_input(existing_tags=["人文藝術", "講座"])
    output = TaggingOutput(
        suggestions=[
            # 合法且有原文
            TagSuggestion(tag="工作坊", evidence="基礎插花教學"),
            # 不在 TAG_CATALOG
            TagSuggestion(tag="手作藝術", evidence="花藝手作"),
            # 學習護照不開放 LLM 補貼
            TagSuggestion(tag="國際視野", evidence="生活智慧"),
            # 規則已貼，不可重複新增
            TagSuggestion(tag="講座", evidence="插花課程"),
            # LLM 重複建議
            TagSuggestion(tag="工作坊", evidence="插花課程"),
            # 原文不存在（幻覺）
            TagSuggestion(tag="抽獎", evidence="現場抽大獎"),
            # 合法且有原文
            TagSuggestion(tag="餐點", evidence="免費享用小點心與飲料"),
        ]
    )

    merged = merge_and_validate_tags(req, output)

    # 規則標籤一律保留，順序不變
    assert merged.rule_tags == ["人文藝術", "講座"]
    assert merged.llm_tags == ["工作坊", "餐點"]
    assert merged.final_tags == ["人文藝術", "講座", "工作坊", "餐點"]

    reasons = {(item.tag, item.reason) for item in merged.dropped}
    assert reasons == {
        ("手作藝術", "not_in_catalog"),
        ("國際視野", "credit_hours_not_allowed"),
        ("講座", "already_present"),
        ("工作坊", "duplicate"),
        ("抽獎", "evidence_not_found"),
    }


def test_merge_and_validate_tags_caps_total_at_max_tags():
    existing = ["人文藝術", "國際視野", "院週會", "大一週會", "其他生活知能", "大一CPR", "服務學習課程", "校外服務"]
    req = build_tagging_input(
        event_id="evt-cap",
        title="講座 工作坊 說明會 競賽",
        description="包含餐點、抽獎、贈品、證書。",
        existing_tags=existing,
    )
    output = TaggingOutput(
        suggestions=[
            TagSuggestion(tag="講座", evidence="講座"),
            TagSuggestion(tag="工作坊", evidence="工作坊"),
            TagSuggestion(tag="說明會", evidence="說明會"),
        ]
    )

    merged = merge_and_validate_tags(req, output)
    assert len(merged.final_tags) == MAX_TAGS
    assert merged.final_tags[:8] == existing
    assert merged.llm_tags == ["講座", "工作坊"]
    assert [(d.tag, d.reason) for d in merged.dropped] == [("說明會", "max_tags_reached")]


def test_tagging_output_rejects_extra_fields_and_blank_values():
    with pytest.raises(ValidationError):
        TaggingOutput.model_validate({"suggestions": [], "extra_field": 1})
    with pytest.raises(ValidationError):
        TagSuggestion.model_validate({"tag": " ", "evidence": "有效依據"})
    with pytest.raises(ValidationError):
        TagSuggestion.model_validate({"tag": "講座", "evidence": " "})


def test_azure_tagger_request_response_and_usage():
    req = sample_input()
    expected = TaggingOutput(suggestions=[TagSuggestion(tag="工作坊", evidence="基礎插花教學")])
    with patch("llm.azure_tagging.OpenAI") as factory:
        client = factory.return_value.__enter__.return_value
        client.responses.parse.return_value = SimpleNamespace(
            output_parsed=expected,
            usage=SimpleNamespace(input_tokens=500, output_tokens=80, total_tokens=580),
        )
        tagger = AzureActivityTagger(
            base_url="https://example.test/openai/v1/",
            api_key="test-key",
            deployment="gpt-5-mini",
            timeout=25.0,
        )
        assert isinstance(tagger, ActivityTagger)
        result = tagger.tag(req)
        assert result == expected
        assert tagger.last_usage == TokenUsage(input_tokens=500, output_tokens=80, total_tokens=580)
        assert factory.call_args.kwargs["timeout"] == 25.0
        assert factory.call_args.kwargs["max_retries"] == 0
        call_kwargs = client.responses.parse.call_args.kwargs
        assert call_kwargs["model"] == "gpt-5-mini"
        assert call_kwargs["instructions"] == TAGGING_PROMPT
        assert call_kwargs["input"] == req.to_prompt()
        assert call_kwargs["text_format"] is TaggingOutput
        assert call_kwargs["max_output_tokens"] == 4096
        assert call_kwargs["reasoning"] == {"effort": "low"}
        assert call_kwargs["store"] is False

        client.responses.parse.return_value = SimpleNamespace(output_parsed=None, usage=None)
        with pytest.raises(ValueError, match="Azure"):
            tagger.tag(req)


def test_gemini_tagger_request_response_and_usage():
    req = sample_input()
    expected = TaggingOutput(suggestions=[TagSuggestion(tag="餐點", evidence="小點心與飲料")])
    with patch("llm.gemini_tagging.genai.Client") as factory:
        client = factory.return_value.__enter__.return_value
        client.models.generate_content.return_value = SimpleNamespace(
            text=expected.model_dump_json(),
            usage_metadata=SimpleNamespace(
                prompt_token_count=420,
                candidates_token_count=65,
                total_token_count=485,
            ),
        )
        tagger = GeminiActivityTagger(api_key="test-key", model="gemini-3.1-flash-lite", timeout=20.0)
        assert isinstance(tagger, ActivityTagger)
        result = tagger.tag(req)
        assert result == expected
        assert tagger.last_usage == TokenUsage(input_tokens=420, output_tokens=65, total_tokens=485)
        options = factory.call_args.kwargs["http_options"]
        assert options.timeout == 20000
        assert options.retry_options.attempts == 1
        call_kwargs = client.models.generate_content.call_args.kwargs
        assert call_kwargs["contents"] == req.to_prompt()
        assert call_kwargs["config"].system_instruction == TAGGING_PROMPT
        assert call_kwargs["config"].response_json_schema == TaggingOutput.model_json_schema()


@pytest.mark.parametrize(
    "provider, cls, secret_name",
    [
        ("azure", AzureActivityTagger, "azure-openai-api-key"),
        ("gemini", GeminiActivityTagger, "gemini-api-key"),
    ],
)
def test_create_activity_tagger_factory(monkeypatch, provider, cls, secret_name):
    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv("AZURE_OPENAI_BASE_URL", "https://example.test/openai/v1/")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-5-mini")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
    get_secret = Mock(return_value="test-key")
    tagger = create_activity_tagger(get_secret)
    assert isinstance(tagger, cls)
    get_secret.assert_called_once_with(secret_name)


def test_create_activity_tagger_provider_override(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("AZURE_OPENAI_BASE_URL", "https://example.test/openai/v1/")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-5-mini")
    get_secret = Mock(return_value="test-key")
    tagger = create_activity_tagger(get_secret, provider="azure")
    assert isinstance(tagger, AzureActivityTagger)
    get_secret.assert_called_once_with("azure-openai-api-key")


def test_webhook_factory_imports_without_shared_package():
    """模擬 LineWebhookFunction（未掛載 SharedPythonLayer）：匯入 factory 不得依賴 shared。"""
    import subprocess

    webhook_dir = str(ROOT / "backend" / "webhook")
    root_dir = str(ROOT)
    code = (
        f"import pathlib, sys; "
        f"root = pathlib.Path({root_dir!r}).resolve(); "
        f"sys.path = [{webhook_dir!r}] + [p for p in sys.path if p and pathlib.Path(p).resolve() != root]; "
        "import llm.factory as f; "
        "assert 'shared' not in sys.modules; "
        "assert callable(f.create_query_parser)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=webhook_dir)
    assert proc.returncode == 0, proc.stderr


def test_experiment_runner_only_calls_llm_for_untagged_and_evaluates():
    from scripts.llm_tagging_experiment import (
        build_annotation_sample,
        estimate_weekly_cost,
        evaluate_annotations,
        run_experiment,
    )

    fixture_dir = Path(__file__).parent / "fixtures" / "portal"
    tagged_raw = json.loads((fixture_dir / "full_2590.json").read_text(encoding="utf-8"))
    untagged_raw = json.loads((fixture_dir / "learning_passport_2621.json").read_text(encoding="utf-8"))
    # 確保第一筆已有規則標籤（講座），第二筆修改標題讓規則貼不到類型標籤
    untagged_raw["title"] = "校園心靈成長小聚"
    untagged_raw["session_name"] = "校園心靈成長小聚"
    untagged_raw["raw_fields"]["活動內容"] = "一起透過靜心與心理探索放鬆身心，現場提供小點心。"

    class FakeTagger(ActivityTagger):
        def __init__(self):
            self.calls = 0

        def tag(self, request: TaggingInput) -> TaggingOutput:
            self.calls += 1
            self.last_usage = TokenUsage(input_tokens=600, output_tokens=90, total_tokens=690)
            return TaggingOutput(
                suggestions=[
                    TagSuggestion(tag="身心健康", evidence="靜心與心理探索放鬆身心"),
                    TagSuggestion(tag="餐點", evidence="現場提供小點心"),
                    TagSuggestion(tag="抽獎", evidence="不存在的幻覺原文"),
                ]
            )

    tagger = FakeTagger()
    rows, summary = run_experiment([tagged_raw, untagged_raw], tagger=tagger)

    assert tagger.calls == 1
    assert summary.total_sessions == 2
    assert summary.rule_no_type_sessions == 1
    assert summary.final_no_type_sessions == 0
    assert summary.llm_called == 1
    assert summary.llm_added_tags_total == 2
    assert summary.llm_dropped_tags_total == 1
    assert summary.dropped_by_reason == {"evidence_not_found": 1}

    by_called = {r["llm_called"]: r for r in rows}
    assert by_called["no"]["llm_tags"] == ""
    assert "身心健康" in by_called["yes"]["llm_tags"]
    assert "餐點" in by_called["yes"]["llm_tags"]
    assert "抽獎" not in by_called["yes"]["final_tags"]

    cost = estimate_weekly_cost(summary, provider="azure", weekly_activities=60)
    assert cost["expected_llm_calls_per_week"] == pytest.approx(30.0)
    assert cost["weekly_cost_usd"] > 0

    sample = build_annotation_sample(rows, size=2, seed=42)
    assert len(sample) == 2

    # 模擬人工標註評估
    annotated = [
        {"event_id": "1", "title": "A", "llm_called": "yes", "final_tags": "身心健康、餐點、人文藝術", "manual_tags": "身心健康、講座"},
        {"event_id": "2", "title": "B", "llm_called": "yes", "final_tags": "", "manual_tags": "無"},
        {"event_id": "3", "title": "C", "llm_called": "yes", "final_tags": "電影", "manual_tags": ""},  # 空白略過
    ]
    metrics = evaluate_annotations(annotated)
    assert metrics.evaluated_rows == 2
    assert (metrics.tp, metrics.fp, metrics.fn) == (1, 1, 1)
    assert metrics.micro_precision == pytest.approx(0.5)
    assert metrics.micro_recall == pytest.approx(0.5)
    assert metrics.exact_match_rate == pytest.approx(0.5)

