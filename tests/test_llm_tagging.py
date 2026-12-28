"""第二階段：假 LLM、SSM 與 DynamoDB，禁止任何真實網路連線。

前半驗證 suggest_tags() 的單筆契約：何時呼叫、哪些建議能接受，以及錯誤如何回退。
後半透過 moto 的記憶體資料表驗證 upsert 的持久化快取，不依賴真正的模型或 AWS。
測試使用有明確原文的固定資料，避免模型輸出隨機性影響驗證結果。
"""

import logging
import socket
import sys
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend" / "webhook"))

from llm.activity_tagging import TagSuggestion, TaggingOutput
from shared import llm_tagging
from shared.import_portal import UpsertResult, upsert_events
from shared.llm_tagging import TaggingUnavailable, suggest_tags
from shared.models import Event, LEARNING_PASSPORT_CATEGORIES, Source
from shared.seed import create_local_table


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """每個案例都封鎖連線與 DNS；即使 mock 漏設，也不能誤呼叫真實服務。"""
    def fail(*args, **kwargs):
        raise AssertionError("Network access is forbidden")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    # 清除前一案例的金鑰快取，確保 SSM 呼叫次數與 prefix 都由目前案例決定。
    llm_tagging._ssm_secret.cache_clear()


def event(**overrides):
    """建立只有學習護照標籤的活動，讓一般案例確實進入 LLM 補標分支。"""
    data = dict(
        event_id="evt-1", title="信心娃娃", host="諮商中心", source=Source.CRAWLER_PORTAL,
        start_at="2026-12-10T10:00:00+08:00", tags=["人文藝術"],
        description="透過動手製作信心娃娃認識自己。現場提供餐盒。",
    )
    return Event(**{**data, **overrides})


def fake_tagger(*suggestions):
    """模擬 ActivityTagger.tag() 的回應格式，保留呼叫紀錄供案例檢查。"""
    return Mock(tag=Mock(return_value=TaggingOutput(suggestions=[
        TagSuggestion(tag=tag, evidence=evidence) for tag, evidence in suggestions
    ])))


def test_rejects_unknown_tags_hallucinations_title_only_and_credit_hours():
    """混合有效與無效建議，只接受目錄內、有內文依據且非推測時數的標籤。"""
    ev = event(title="信心娃娃 講座")
    tagger = fake_tagger(
        ("自創標籤", "動手製作信心娃娃"),
        ("抽獎", "抽出十位幸運兒"),
        ("講座", "講座"),  # 只在標題，未出現在內文
        ("國際視野", "認識自己"),  # 時數只信結構化欄位
        ("工作坊", "動手製作信心娃娃"),
        ("餐點", "現場提供餐盒"),
    )
    assert suggest_tags(ev, ev.tags, tagger=tagger) == [
        ("工作坊", "動手製作信心娃娃"), ("餐點", "現場提供餐盒"),
    ]
    assert ev.tags == ["人文藝術"]


def test_never_removes_existing_tags_and_deduplicates_suggestions():
    """函式只提供新增部分；重複建議與空結果都不能修改傳入的規則清單。"""
    ev = event()
    tagger = fake_tagger(("人文藝術", "認識自己"), ("工作坊", "動手製作信心娃娃"), ("工作坊", "認識自己"))
    additions = suggest_tags(ev, ev.tags, tagger=tagger)
    assert additions == [("工作坊", "動手製作信心娃娃")]
    assert ev.tags == ["人文藝術"]
    # 回傳空清單也不能要求刪除既有結果。
    assert suggest_tags(ev, ev.tags, tagger=fake_tagger()) == []
    assert ev.tags == ["人文藝術"]


def test_caps_combined_tags_at_ten():
    """既有九個時數標籤只剩一個名額，不能把十個上限誤解為可再新增十個。"""
    ev = event(tags=LEARNING_PASSPORT_CATEGORIES)
    additions = suggest_tags(ev, ev.tags, tagger=fake_tagger(
        ("工作坊", "動手製作信心娃娃"), ("餐點", "現場提供餐盒"),
    ))
    assert additions == [("工作坊", "動手製作信心娃娃")]
    assert len(ev.tags + [tag for tag, _ in additions]) == 10


def test_overlong_or_malformed_response_falls_back():
    """供應商若跳過 schema 驗證，呼叫端仍須拒絕超長或帶有刪除指令的回應。"""
    tagger = Mock()
    # model_construct 刻意略過 Pydantic 驗證，模擬不可信 SDK／替身送入十一個建議。
    tagger.tag.return_value = TaggingOutput.model_construct(suggestions=[
        TagSuggestion(tag="工作坊", evidence="認識自己") for _ in range(11)
    ])
    assert suggest_tags(event(), ["人文藝術"], tagger=tagger) == []
    tagger.tag.return_value = {"tags": [], "delete_tags": ["人文藝術"]}
    assert suggest_tags(event(), ["人文藝術"], tagger=tagger) == []


@pytest.mark.parametrize("tags", [["講座"], ["職涯"], ["聯誼性"], LEARNING_PASSPORT_CATEGORIES + ["餐點"]])
def test_skips_already_classified_or_full_events(tags):
    """已有形式、主題或社團類型，或標籤已滿時，應連模型函式都不呼叫。"""
    tagger = fake_tagger()
    assert suggest_tags(event(), tags, tagger=tagger) == []
    tagger.tag.assert_not_called()


def test_perks_alone_do_not_prevent_type_classification():
    """「餐點」只表示福利，不能因此略過缺少活動類型的場次。"""
    ev = event(tags=["餐點"])
    tagger = fake_tagger(("工作坊", "動手製作信心娃娃"))
    assert suggest_tags(ev, ev.tags, tagger=tagger) == [("工作坊", "動手製作信心娃娃")]


def test_session_body_is_used_and_whitespace_maps_back_to_original():
    """只有場次說明也可補標；送模型前遮蔽個資，儲存依據時保留原文換行。"""
    ev = event(description=None, session_description="請洽王小姐 0912-345-678。一起動手\n製作娃娃。")
    tagger = fake_tagger(("工作坊", "動手 製作娃娃"))
    assert suggest_tags(ev, [], tagger=tagger) == [("工作坊", "動手\n製作娃娃")]
    prompt = tagger.tag.call_args.args[0].to_prompt()
    assert "0912-345-678" not in prompt
    assert "王小姐" not in prompt


@pytest.mark.parametrize("error", [TimeoutError("secret body"), RuntimeError("secret key"), ValueError("bad JSON")])
def test_failures_fall_back_without_logging_sensitive_content(error, caplog):
    """一般呼叫安全回傳 []；匯入模式以例外區分失敗，且日誌不能含例外內文。"""
    tagger = Mock(tag=Mock(side_effect=error))
    with caplog.at_level(logging.WARNING):
        assert suggest_tags(event(), ["人文藝術"], tagger=tagger) == []
    assert str(error) not in caplog.text
    with pytest.raises(TaggingUnavailable):
        suggest_tags(event(), [], tagger=tagger, raise_on_error=True)


@pytest.mark.parametrize("provider,secret,env_name", [
    ("azure", "azure-openai-api-key", "AZURE_OPENAI_API_KEY"),
    ("gemini", "gemini-api-key", "GEMINI_API_KEY"),
])
def test_provider_factory_timeout_and_ssm(monkeypatch, provider, secret, env_name):
    """兩家供應商都使用指定 timeout、環境 prefix 與解密讀取，成功金鑰只讀一次。"""
    monkeypatch.setenv("TAGGING_AI_PROVIDER", provider)
    monkeypatch.setenv("SSM_PREFIX", "/fomoless/test")
    monkeypatch.setenv("LLM_TAGGING_TIMEOUT_SECONDS", "7")
    monkeypatch.delenv(env_name, raising=False)
    ssm = Mock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "test-secret"}}
    client = Mock(return_value=ssm)
    monkeypatch.setattr(llm_tagging.boto3, "client", client)
    tagger = fake_tagger()

    def factory(get_secret, **kwargs):
        # 連續取兩次同一金鑰，刻意驗證程序內的 SSM 快取，而不是只驗證回傳值。
        assert kwargs == {"provider": provider, "timeout": 7.0}
        assert get_secret(secret) == get_secret(secret) == "test-secret"
        return tagger

    monkeypatch.setattr(llm_tagging, "create_activity_tagger", factory)
    assert suggest_tags(event(), []) == []
    ssm.get_parameter.assert_called_once_with(Name=f"/fomoless/test/{secret}", WithDecryption=True)


def test_local_key_and_default_azure(monkeypatch):
    """未指定供應商時優先 Azure；本機已有金鑰就不應存取 SSM。"""
    monkeypatch.delenv("TAGGING_AI_PROVIDER", raising=False)
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "local-key")
    client = Mock(side_effect=AssertionError("SSM should not be used"))
    monkeypatch.setattr(llm_tagging.boto3, "client", client)

    def factory(get_secret, **kwargs):
        assert kwargs["provider"] == "azure"
        assert get_secret("azure-openai-api-key") == "local-key"
        return fake_tagger()

    monkeypatch.setattr(llm_tagging, "create_activity_tagger", factory)
    assert suggest_tags(event(), []) == []
    client.assert_not_called()


@pytest.fixture
def table(monkeypatch):
    """使用假憑證與 moto 建立獨立資料表，隔離每個快取案例的資料狀態。"""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        db = boto3.resource("dynamodb")
        create_local_table(db, "tagging-events")
        yield db.Table("tagging-events")


def test_persistent_cache_preserves_tags_evidence_and_created_at(table, monkeypatch):
    """驗證首次補標、同內容跨呼叫沿用，以及內容變更後重算的完整生命週期。"""
    tagger = fake_tagger(("工作坊", "動手製作信心娃娃"))
    monkeypatch.setattr(llm_tagging, "create_activity_tagger", Mock(return_value=tagger))
    enrich = lambda ev, tags: suggest_tags(ev, tags, raise_on_error=True)
    original = event(created_at="2026-11-01T10:00:00+08:00")
    assert upsert_events(table, [original], tag_suggester=enrich) == UpsertResult(1, 0, 0)
    stored = table.get_item(Key={"event_id": original.event_id})["Item"]
    assert stored["tags"] == ["人文藝術", "工作坊"]
    assert stored["llm_tag_evidence"] == {"工作坊": "動手製作信心娃娃"}
    assert stored["llm_tagging_hash"] == original.compute_content_hash()
    # 資料庫存的是補標後內容；讀回 Event 計算出的 hash 必須與最終 content_hash 相符。
    assert Event.from_dynamo_item(stored).compute_content_hash() == stored["content_hash"]
    tagger.tag.reset_mock()
    # 換一個 callback 模擬新的 Lambda invocation，沒有依賴程序內的 LLM 回應快取。
    rerun = event(created_at="2026-12-01T10:00:00+08:00", views=999)
    unused = Mock(side_effect=AssertionError("cached event must not call LLM"))
    assert upsert_events(table, [rerun], tag_suggester=unused) == UpsertResult(0, 0, 1)
    unused.assert_not_called()
    assert table.get_item(Key={"event_id": original.event_id})["Item"] == stored
    # 真正修改內文才重算；前面只變 created_at／views，不應使快取失效。
    changed = event(description=original.description + "歡迎一起參加。")
    assert upsert_events(table, [changed], tag_suggester=enrich) == UpsertResult(0, 1, 0)
    tagger.tag.assert_called_once()
    updated = table.get_item(Key={"event_id": original.event_id})["Item"]
    assert updated["created_at"] == stored["created_at"]


def test_empty_success_is_cached_and_legacy_items_are_backfilled(table):
    """舊資料補跑一次後，即使沒有新增標籤，也必須保存成功標記以免反覆呼叫。"""
    ev = event()
    upsert_events(table, [ev])  # 原有規則資料，內容雖沒變仍要補跑一次
    empty = Mock(return_value=[])
    assert upsert_events(table, [ev], tag_suggester=empty) == UpsertResult(0, 1, 0)
    assert upsert_events(table, [ev], tag_suggester=empty) == UpsertResult(0, 0, 1)
    empty.assert_called_once()


def test_one_failure_does_not_abort_batch_or_cache_transient_failure(table):
    """同批一筆逾時不影響另一筆；再次匯入只重試失敗筆，成功筆沿用快取。"""
    bad, good = event(), event(event_id="evt-2")

    def enrich(ev, tags):
        if ev.event_id == bad.event_id:
            raise TimeoutError("sensitive model request")
        return [("工作坊", "動手製作信心娃娃")]

    assert upsert_events(table, [bad, good], tag_suggester=enrich) == UpsertResult(2, 0, 0)
    stored = table.get_item(Key={"event_id": bad.event_id})["Item"]
    assert stored["tags"] == ["人文藝術"]
    assert "llm_tagging_hash" not in stored
    retry = Mock(return_value=[("工作坊", "動手製作信心娃娃")])
    assert upsert_events(table, [bad, good], tag_suggester=retry) == UpsertResult(0, 1, 1)
    retry.assert_called_once()
