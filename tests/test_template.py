"""檢查 template.yaml 的 S3 ingest bucket 與匯入 Lambda 設定（不連 AWS，只解析範本）。"""

import subprocess
import sys
from pathlib import Path

import pytest
from cfnlint.decode.cfn_yaml import load

TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"


@pytest.fixture(scope="module")
def resources():
    return load(str(TEMPLATE))["Resources"]


def test_webhook_layer_makes_tag_catalog_importable(resources, tmp_path):
    webhook = resources["LineWebhookFunction"]["Properties"]
    layer_ref = webhook["Layers"][0]["Ref"]
    layer_source = TEMPLATE.parent / resources[layer_ref]["Properties"]["ContentUri"]
    subprocess.run([sys.executable, str(layer_source / "build_layer.py"), str(tmp_path)], check=True)
    subprocess.run(
        [sys.executable, "-I", "-c", (
            "import sys; sys.path[:0] = sys.argv[1:]; "
            "from app import handler; from llm.activity_query import ActivityQuery; "
            "assert callable(handler); ActivityQuery(period='this_week', tags=['講座'])"
        ), str(TEMPLATE.parent / webhook["CodeUri"]), str(tmp_path / "python")],
        check=True,
    )


def test_ingest_bucket_name_matches_crawler_upload_policy(resources):
    # IAM 政策 FomoLess-CrawlerUpload 寫死 fomoless-dev-ingest-<帳號ID>/portal/*.json，
    # 改名會讓爬蟲組上傳失敗（AccessDenied）
    name = resources["IngestBucket"]["Properties"]["BucketName"]
    assert name == {"Fn::Sub": "fomoless-${Stage}-ingest-${AWS::AccountId}"}


def test_ingest_bucket_blocks_public_access(resources):
    block = resources["IngestBucket"]["Properties"]["PublicAccessBlockConfiguration"]
    assert block == {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }


def test_ingest_bucket_is_retained_on_stack_delete(resources):
    assert resources["IngestBucket"]["DeletionPolicy"] == "Retain"


def test_ingest_bucket_expires_raw_json_only_under_portal(resources):
    # 原始 JSON 未遮蔽個資，30 天內刪除；規則只限 portal/，避免之後放進來的其他檔案被一起刪掉
    rules = resources["IngestBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    expiring = [r for r in rules if r["Status"] == "Enabled" and "ExpirationInDays" in r]
    assert expiring
    for rule in expiring:
        assert rule.get("Prefix") == "portal/"
        assert rule["ExpirationInDays"] <= 30


def test_ingest_bucket_policy_denies_http(resources):
    statements = resources["IngestBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    deny = [s for s in statements if s["Effect"] == "Deny"]
    assert deny
    assert deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def _policy_statements(resources):
    return resources["CrawlerUploadPolicy"]["Properties"]["PolicyDocument"]["Statement"]


def test_crawler_upload_policy_only_when_uploaders_given(resources):
    # prod 不帶 CrawlerUploaders，就不能建出上傳政策
    assert resources["CrawlerUploadPolicy"]["Condition"] == "HasCrawlerUploaders"
    assert resources["CrawlerUploadPolicy"]["Properties"]["Users"] == {"Ref": "CrawlerUploaders"}


def test_crawler_upload_policy_is_put_only(resources):
    # 金鑰外流也只能塞檔案進來，不能讀、列出、刪除
    for statement in _policy_statements(resources):
        assert statement["Effect"] == "Allow"
        assert statement["Action"] == "s3:PutObject"


def test_crawler_upload_policy_limits_paths_and_extensions(resources):
    resources_allowed = []
    for statement in _policy_statements(resources):
        res = statement["Resource"]
        resources_allowed += res if isinstance(res, list) else [res]
    paths = sorted(r["Fn::Sub"] for r in resources_allowed)
    assert paths == sorted(
        [
            "${IngestBucket.Arn}/portal/*.json",
            "${IngestBucket.Arn}/posters/*.jpg",
            "${IngestBucket.Arn}/posters/*.jpeg",
            "${IngestBucket.Arn}/posters/*.png",
            "${IngestBucket.Arn}/posters/*.webp",
        ]
    )


# ---------------------------------------------------------------------------
# PU-5：匯入 Lambda、DLQ、告警
# ---------------------------------------------------------------------------
def _ingest(resources):
    return resources["IngestFunction"]["Properties"]


def test_ingest_triggers_only_on_portal_json(resources):
    event = _ingest(resources)["Events"]["PortalJsonUploaded"]
    assert event["Type"] == "S3"
    assert event["Properties"]["Bucket"] == {"Ref": "IngestBucket"}
    rules = event["Properties"]["Filter"]["S3Key"]["Rules"]
    assert {r["Name"]: r["Value"] for r in rules} == {"prefix": "portal/", "suffix": ".json"}


def test_ingest_policies_are_minimal_and_avoid_circular_dependency(resources):
    policies = _ingest(resources)["Policies"]
    assert [next(iter(p)) for p in policies] == ["S3ReadPolicy", "DynamoDBCrudPolicy"]
    # 用 !Ref IngestBucket 會循環依賴（bucket 的事件通知 → 函式 → 角色 → bucket）
    bucket_name = policies[0]["S3ReadPolicy"]["BucketName"]
    assert bucket_name == resources["IngestBucket"]["Properties"]["BucketName"]
    assert policies[1]["DynamoDBCrudPolicy"]["TableName"] == {"Ref": "EventsTable"}


def test_ingest_uses_shared_layer_built_by_makefile(resources):
    assert _ingest(resources)["Layers"] == [{"Ref": "SharedPythonLayer"}]
    layer = resources["SharedPythonLayer"]
    assert layer["Metadata"] == {"BuildMethod": "makefile", "BuildArchitecture": "arm64"}
    assert layer["Properties"]["ContentUri"] == "shared/"
    makefile = (TEMPLATE.parent / "shared" / "Makefile").read_text()
    assert "build-SharedPythonLayer:" in makefile


def test_webhook_uses_shared_layer_once(resources):
    """webhook 要 import shared.privacy；Layer 掛在函式上，不放 Globals，避免匯入 Lambda 重複掛載。"""
    webhook = resources["LineWebhookFunction"]["Properties"]
    assert webhook["Layers"] == [{"Ref": "SharedPythonLayer"}]
    assert sum(1 for r in resources.values() if r["Type"] == "AWS::Serverless::LayerVersion") == 1


def test_ingest_failures_go_to_dlq(resources):
    config = _ingest(resources)["EventInvokeConfig"]
    assert config["DestinationConfig"]["OnFailure"] == {
        "Type": "SQS",
        "Destination": {"Fn::GetAtt": ["IngestDLQ", "Arn"]},
    }
    assert resources["IngestDLQ"]["Type"] == "AWS::SQS::Queue"


def test_ingest_log_group_matches_function_name(resources):
    name = _ingest(resources)["FunctionName"]["Fn::Sub"]
    assert resources["IngestLogGroup"]["Properties"]["LogGroupName"] == {"Fn::Sub": f"/aws/lambda/{name}"}


def test_alarms_notify_alarm_topic(resources):
    for name in ("IngestFailedAlarm", "IngestStaleAlarm"):
        assert resources[name]["Properties"]["AlarmActions"] == [{"Ref": "AlarmTopic"}]
    # repo 是公開的：信箱不能寫進範本，訂閱要部署後手動建立
    assert "Subscription" not in resources["AlarmTopic"]["Properties"]
    assert not any(r["Type"] == "AWS::SNS::Subscription" for r in resources.values())


def test_stale_alarm_fires_after_60_hours_without_upload(resources):
    alarm = resources["IngestStaleAlarm"]
    props = alarm["Properties"]
    assert props["MetricName"] == "Invocations"
    assert props["Period"] * props["EvaluationPeriods"] == 60 * 3600
    assert props["DatapointsToAlarm"] == props["EvaluationPeriods"]
    assert props["TreatMissingData"] == "breaching"   # 沒呼叫就沒有資料點
    # prod 沒有爬蟲上傳，不建這個告警，否則會一直響
    assert alarm["Condition"] == "HasCrawlerUploaders"
