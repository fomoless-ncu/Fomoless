"""檢查 template.yaml 的 S3 ingest bucket 與匯入 Lambda 設定（不連 AWS，只解析範本）。

第二階段另檢查補標 Layer、Azure 預設供應商、時間預算與 SSM 權限範圍。
這些測試驗證部署宣告；Layer 內模組能否獨立載入則由 test_ingest.py 的隔離程序驗證。
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cfnlint.decode.cfn_yaml import load

TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"


@pytest.fixture(scope="module")
def resources():
    return load(str(TEMPLATE))["Resources"]


def test_webhook_timeout_covers_every_wait(resources):
    """載入動畫、Jev、LLM 都等到逾時，仍要留時間查資料和回覆；動畫要撐到 Lambda 結束。"""
    import app
    from llm.factory import QUERY_TIMEOUT_SECONDS
    from llm.jev_router import DEFAULT_TIMEOUT_SECONDS

    webhook = resources["LineWebhookFunction"]["Properties"]
    limit = webhook.get("Timeout") or load(str(TEMPLATE))["Globals"]["Function"]["Timeout"]
    assert limit - 3 >= app.LOADING_TIMEOUT_SECONDS + DEFAULT_TIMEOUT_SECONDS + QUERY_TIMEOUT_SECONDS
    assert limit <= app.LOADING_SECONDS
    assert app.LOADING_SECONDS % 5 == 0  # LINE 規定要是 5 的倍數


def test_webhook_layer_makes_tag_catalog_importable(resources, tmp_path):
    webhook = resources["LineWebhookFunction"]["Properties"]
    layer_ref = webhook["Layers"][0]["Ref"]
    layer_source = TEMPLATE.parent / resources[layer_ref]["Properties"]["ContentUri"]
    subprocess.run([sys.executable, str(layer_source / "build_layer.py"), str(tmp_path)], check=True)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path[:0] = sys.argv[1:]; "
                "from app import handler; from llm.activity_query import ActivityQuery; "
                "assert callable(handler); ActivityQuery(period='this_week', tags=['講座'])"
            ),
            str(TEMPLATE.parent / webhook["CodeUri"]),
            str(tmp_path / "python"),
        ],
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
    """保留 S3／DynamoDB 必要權限，新增的 SSM 權限只允許兩個供應商金鑰路徑。"""
    policies = _ingest(resources)["Policies"]
    assert [next(iter(p)) for p in policies] == [
        "S3ReadPolicy",
        "DynamoDBCrudPolicy",
        "SSMParameterReadPolicy",
        "SSMParameterReadPolicy",
    ]
    # 用 !Ref IngestBucket 會循環依賴（bucket 的事件通知 → 函式 → 角色 → bucket）
    bucket_name = policies[0]["S3ReadPolicy"]["BucketName"]
    assert bucket_name == resources["IngestBucket"]["Properties"]["BucketName"]
    assert policies[1]["DynamoDBCrudPolicy"]["TableName"] == {"Ref": "EventsTable"}
    # 不能退回整個 /fomoless/{Stage}/*，否則匯入函式也能讀到無關的 LINE 金鑰。
    assert [p["SSMParameterReadPolicy"]["ParameterName"]["Fn::Sub"] for p in policies[2:]] == [
        "fomoless/${Stage}/azure-openai-api-key",
        "fomoless/${Stage}/gemini-api-key",
    ]


def test_ingest_uses_shared_layer_built_by_makefile(resources):
    """ingest 同時需要資料模型／匯入邏輯，以及重用的 LLM 模組，兩個 Layer 缺一不可。"""
    assert _ingest(resources)["Layers"] == [{"Ref": "SharedPythonLayer"}, {"Ref": "ActivityTaggingLayer"}]
    layer = resources["SharedPythonLayer"]
    assert layer["Metadata"] == {"BuildMethod": "makefile", "BuildArchitecture": "arm64"}
    assert layer["Properties"]["ContentUri"] == "shared/"
    makefile = (TEMPLATE.parent / "shared" / "Makefile").read_text(encoding="utf-8")
    assert "build-SharedPythonLayer:" in makefile


def test_webhook_uses_shared_layer_once(resources):
    """webhook 要 import shared.privacy；Layer 掛在函式上，不放 Globals，避免匯入 Lambda 重複掛載。"""
    webhook = resources["LineWebhookFunction"]["Properties"]
    assert webhook["Layers"] == [{"Ref": "SharedPythonLayer"}]
    # 整個範本有兩個 Layer，但補標 Layer 只掛 ingest，不需增加 LINE webhook 的載入依賴。
    assert sum(1 for r in resources.values() if r["Type"] == "AWS::Serverless::LayerVersion") == 2


def test_ingest_tagging_configuration(resources):
    """雲端明確啟用補標並預設 Azure，整批預算必須小於平台 timeout 才有寫入餘裕。"""
    env = _ingest(resources)["Environment"]["Variables"]
    assert env["LLM_TAGGING_ENABLED"] == "true"
    assert env["TAGGING_AI_PROVIDER"] == {"Ref": "TaggingAIProvider"}
    assert int(env["LLM_TAGGING_BUDGET_SECONDS"]) < _ingest(resources)["Timeout"]
    assert load(str(TEMPLATE))["Parameters"]["TaggingAIProvider"]["Default"] == "azure"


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
    assert props["TreatMissingData"] == "breaching"  # 沒呼叫就沒有資料點
    # prod 沒有爬蟲上傳，不建這個告警，否則會一直響
    assert alarm["Condition"] == "HasCrawlerUploaders"


def test_events_api_is_read_only_and_routed(resources):
    fn = resources["EventsApiFunction"]["Properties"]
    assert fn["Handler"] == "events_api.handler"
    assert fn["CodeUri"] == resources["LineWebhookFunction"]["Properties"]["CodeUri"]
    policies = [next(iter(p)) for p in fn["Policies"]]
    assert policies == ["DynamoDBReadPolicy"]  # 只能讀活動表
    routes = {(e["Properties"]["Method"], e["Properties"]["Path"]) for e in fn["Events"].values()}
    assert routes == {("GET", "/events"), ("GET", "/events/{event_id}")}
    assert (TEMPLATE.parent / fn["CodeUri"] / "events_api.py").exists()


# ---------------------------------------------------------------------
# 主辦方投稿（#49）
# ---------------------------------------------------------------------
def test_submission_api_cannot_touch_events_table(resources):
    """投稿 API 不用登入，不能有活動表或其他金鑰的權限。"""
    fn = resources["SubmissionApiFunction"]["Properties"]
    inline, *ssm = fn["Policies"]
    assert [s["Resource"] for s in inline["Statement"]] == [
        {"Fn::GetAtt": ["SubmissionsTable", "Arn"]},
        {"Fn::Sub": "${SubmissionBucket.Arn}/uploads/*"},
        {"Fn::Sub": "${SubmissionBucket.Arn}/posters/*"},
        {"Ref": "ReviewTopic"},
    ]
    assert not any("Delete" in a or "*" in a for s in inline["Statement"] for a in s["Action"])
    assert "s3:GetObject" in inline["Statement"][2]["Action"]  # 少了它，海報的短期網址會回 403
    assert [p["SSMParameterReadPolicy"]["ParameterName"]["Fn::Sub"] for p in ssm] == [
        "fomoless/${Stage}/azure-openai-api-key",
        "fomoless/${Stage}/gemini-api-key",
    ]


def test_submission_routes_match_handler(resources):
    fn = resources["SubmissionApiFunction"]["Properties"]
    routes = {f"{e['Properties']['Method']} {e['Properties']['Path']}" for e in fn["Events"].values()}
    source = (TEMPLATE.parent / fn["CodeUri"] / "submission_api.py").read_text(encoding="utf-8")
    assert len(routes) == 6
    for route in routes:
        assert f'route == "{route}"' in source, route


def test_submission_timeouts_fit_http_api_limit(resources):
    from llm.factory import SUBMISSION_TIMEOUT_SECONDS

    timeout = resources["SubmissionApiFunction"]["Properties"]["Timeout"]
    assert SUBMISSION_TIMEOUT_SECONDS + 5 < timeout < 30


def test_submission_data_is_private_and_expires(resources):
    bucket = resources["SubmissionBucket"]["Properties"]
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    rules = {r["Prefix"]: r["ExpirationInDays"] for r in bucket["LifecycleConfiguration"]["Rules"]}
    assert rules == {"uploads/": 1, "posters/": 120}
    ttl = resources["SubmissionsTable"]["Properties"]["TimeToLiveSpecification"]
    assert ttl == {"AttributeName": "expires_at", "Enabled": True}


def test_submission_function_imports_from_its_layers(resources, tmp_path):
    """用兩個 Layer 的實際產物載入，抓白名單漏檔。"""
    for script in ("shared/build_layer.py", "backend/webhook/build_tagging_layer.py"):
        subprocess.run([sys.executable, str(TEMPLATE.parent / script), str(tmp_path)], check=True)
    code = (
        "import sys; sys.path[:0] = sys.argv[1:]; "
        "from submission_api import handler; from llm.host_submission import HostExtractor; assert callable(handler)"
    )
    source = str(TEMPLATE.parent / resources["SubmissionApiFunction"]["Properties"]["CodeUri"])
    subprocess.run([sys.executable, "-I", "-c", code, source, str(tmp_path / "python")], check=True)


def test_review_api_permissions_and_routes(resources, tmp_path):
    """能發布活動的只有這個函式；名單也只有它讀得到。"""
    fn = resources["ReviewApiFunction"]["Properties"]
    ssm, inline, email = fn["Policies"]
    (send,) = email["Fn::If"][1]["Statement"]  # 只能用設定好的寄件者
    assert send["Condition"] == {"StringEquals": {"ses:FromAddress": {"Ref": "SubmissionEmailSender"}}}
    assert "Subscription" not in resources["ReviewTopic"]["Properties"]  # repo 是公開的，email 手動訂閱
    assert ssm["SSMParameterReadPolicy"]["ParameterName"]["Fn::Sub"] == "fomoless/${Stage}/reviewers"
    publish = [s for s in inline["Statement"] if s["Resource"] == {"Fn::GetAtt": ["EventsTable", "Arn"]}]
    assert [s["Action"] for s in publish] == ["dynamodb:PutItem"]
    source = (TEMPLATE.parent / fn["CodeUri"] / "review_api.py").read_text(encoding="utf-8")
    for event in fn["Events"].values():
        assert f'route == "{event["Properties"]["Method"]} {event["Properties"]["Path"]}"' in source
    # 只帶共用 Layer，不能用到 llm
    subprocess.run([sys.executable, str(TEMPLATE.parent / "shared/build_layer.py"), str(tmp_path)], check=True)
    code = "import sys; sys.path[:0] = sys.argv[1:]; from review_api import handler; assert callable(handler)"
    subprocess.run(
        [sys.executable, "-I", "-c", code, str(TEMPLATE.parent / fn["CodeUri"]), str(tmp_path / "python")], check=True
    )


# ---------------------------------------------------------------------
# 使用者訂閱（#136）
# ---------------------------------------------------------------------
def test_users_api_only_touches_users_table(resources):
    fn = resources["UsersApiFunction"]["Properties"]
    (policy,) = fn["Policies"]
    assert [s["Resource"] for s in policy["Statement"]] == [{"Fn::GetAtt": ["UsersTable", "Arn"]}]
    routes = {f"{e['Properties']['Method']} {e['Properties']['Path']}" for e in fn["Events"].values()}
    assert routes == {"GET /me/subscriptions", "PUT /me/subscriptions"}


def test_users_table_matches_local_copy_and_expires(resources):
    """測試用的表要跟部署的一致，不然索引寫錯也測不出來。"""
    import boto3
    from moto import mock_aws

    from shared.seed import create_local_users_table

    props = resources["UsersTable"]["Properties"]
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="ap-east-2")
        create_local_users_table(dynamodb, "users")
        local = dynamodb.Table("users")
        assert local.key_schema == props["KeySchema"]
        (deployed,) = props["GlobalSecondaryIndexes"]
        (index,) = local.global_secondary_indexes
        assert {key: index[key] for key in deployed} == deployed
    assert props["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}


def test_users_function_imports_from_its_layer(resources, tmp_path):
    subprocess.run([sys.executable, str(TEMPLATE.parent / "shared/build_layer.py"), str(tmp_path)], check=True)
    code = "import sys; sys.path[:0] = sys.argv[1:]; from users_api import handler; assert callable(handler)"
    source = str(TEMPLATE.parent / resources["UsersApiFunction"]["Properties"]["CodeUri"])
    subprocess.run([sys.executable, "-I", "-c", code, source, str(tmp_path / "python")], check=True)


# ---------------------------------------------------------------------
# 儀表板（#57）
# ---------------------------------------------------------------------
REPO = TEMPLATE.parent


def _dashboard_widgets(resources):
    """把 !Sub 的 ${...} 換成假的值後解析 JSON；JSON 寫壞會直接在這裡失敗。"""
    import json
    import re

    body = resources["Dashboard"]["Properties"]["DashboardBody"]["Fn::Sub"]
    refs = set(re.findall(r"\$\{([A-Za-z0-9:.]+)\}", body))
    widgets = json.loads(re.sub(r"\$\{[A-Za-z0-9:.]+\}", "X", body))["widgets"]
    return widgets, refs


def test_dashboard_body_is_valid_json_and_refs_exist(resources):
    widgets, refs = _dashboard_widgets(resources)

    assert len(widgets) == 8
    for ref in refs:
        name = ref.split(".")[0]
        assert name.startswith("AWS::") or name in resources, f"儀表板引用了不存在的資源：{ref}"
    for widget in widgets:
        assert {"x", "y", "width", "height"} <= set(widget)


def test_dashboard_ingest_timeout_line_matches_function_timeout(resources):
    """匯入耗時圖的紅線寫死在儀表板裡；改了 IngestFunction 的 Timeout 要一起改。"""
    widgets, _ = _dashboard_widgets(resources)
    timeout_ms = resources["IngestFunction"]["Properties"]["Timeout"] * 1000
    lines = [
        line["value"]
        for widget in widgets
        for line in widget["properties"].get("annotations", {}).get("horizontal", [])
    ]

    assert lines == [timeout_ms]


def test_dashboard_log_queries_match_log_messages_in_code(resources):
    """儀表板用 log 文字統計；程式改了 log 文字，儀表板會默默變成 0，所以在這裡對照。"""
    import re

    webhook = (REPO / "backend" / "webhook" / "app.py").read_text(encoding="utf-8")
    ingest = (REPO / "backend" / "ingest" / "app.py").read_text(encoding="utf-8")
    widgets, _ = _dashboard_widgets(resources)
    queries = " ".join(w["properties"]["query"] for w in widgets if w["type"] == "log")

    for problem in ("Activity parsing failed", "Activity query failed", "Flex reply failed", "Invalid LINE signature"):
        assert problem in queries and problem in webhook, problem

    # 匯入結果：把 logger 的格式字串 %s／%d 換成 *，要等於儀表板的 parse 樣式
    log_format = re.search(r'"(匯入完成 %s：[^"]+)"', ingest).group(1)
    assert re.sub(r"%[sd]", "*", log_format) in queries

    # Jev 路由（#46）：jev_router 合併後才有這個 log
    if (REPO / "backend" / "webhook" / "llm" / "jev_router.py").exists():
        assert re.search(r'"Jev route: intent=%s source=%s"', webhook)


# ---------------------------------------------------------------------
# 學生端 LIFF 網頁（S3＋CloudFront）
# ---------------------------------------------------------------------
def test_frontend_bucket_is_private_and_only_cloudfront_reads(resources):
    bucket = resources["FrontendBucket"]["Properties"]
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    statements = resources["FrontendBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert len(statements) == 1
    statement = statements[0]
    assert statement["Principal"] == {"Service": "cloudfront.amazonaws.com"}
    assert statement["Action"] == "s3:GetObject"
    assert "FrontendDistribution" in str(statement["Condition"])  # 只有自己的 distribution 能讀


def test_frontend_distribution_uses_https_and_oac(resources):
    config = resources["FrontendDistribution"]["Properties"]["DistributionConfig"]
    origin = config["Origins"][0]
    assert origin["OriginAccessControlId"] == {"Fn::GetAtt": ["FrontendOriginAccessControl", "Id"]}
    behavior = config["DefaultCacheBehavior"]
    assert behavior["ViewerProtocolPolicy"] == "redirect-to-https"  # LIFF 只接受 HTTPS
    assert behavior["AllowedMethods"] == ["GET", "HEAD"]


def test_cloudfront_can_read_only_posters_from_ingest_bucket(resources):
    # portal/ 是還沒遮蔽個資的原始 JSON：權限放寬到整個 bucket 就會公開個資
    statements = resources["IngestBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    allow = [s for s in statements if s["Effect"] == "Allow"]
    assert [s["Resource"] for s in allow] == [{"Fn::Sub": "${IngestBucket.Arn}/posters/*"}]
    assert allow[0]["Principal"] == {"Service": "cloudfront.amazonaws.com"}
    assert allow[0]["Action"] == "s3:GetObject"
    assert "FrontendDistribution" in str(allow[0]["Condition"])  # 只有自己的 distribution 能讀


def test_cloudfront_serves_posters_over_https_with_oac(resources):
    config = resources["FrontendDistribution"]["Properties"]["DistributionConfig"]
    [behavior] = config["CacheBehaviors"]
    assert behavior["PathPattern"] == "/posters/*"
    assert behavior["ViewerProtocolPolicy"] == "redirect-to-https"
    [origin] = [o for o in config["Origins"] if o["Id"] == behavior["TargetOriginId"]]
    assert origin["DomainName"] == {"Fn::GetAtt": ["IngestBucket", "RegionalDomainName"]}
    assert origin["OriginAccessControlId"] == {"Fn::GetAtt": ["FrontendOriginAccessControl", "Id"]}


def test_posters_cannot_run_scripts_on_frontend_domain(resources):
    # 上傳權限只能限制副檔名，內容可能是網頁
    [behavior] = resources["FrontendDistribution"]["Properties"]["DistributionConfig"]["CacheBehaviors"]
    assert behavior["ResponseHeadersPolicyId"] == {"Ref": "PosterResponseHeaders"}
    config = resources["PosterResponseHeaders"]["Properties"]["ResponseHeadersPolicyConfig"]
    headers = config["SecurityHeadersConfig"]
    assert headers["ContentSecurityPolicy"] == {
        "ContentSecurityPolicy": "default-src 'none'; sandbox",
        "Override": True,
    }
    assert headers["ContentTypeOptions"] == {"Override": True}


def test_ci_uses_frontend_outputs(resources):
    outputs = load(str(TEMPLATE))["Outputs"]
    workflow = (TEMPLATE.parent / ".github" / "workflows" / "ci-cd.yml").read_text(encoding="utf-8")
    for name in ("FrontendBucketName", "FrontendDistributionId", "FrontendUrl", "WebhookUrl"):
        assert name in outputs
        assert f"output {name}" in workflow, name


def test_rich_menu_workflow_reads_existing_output():
    """手動更新選單的 workflow 用 FrontendUrl 組按鈕連結；輸出改名時要一起改。"""
    workflow = (TEMPLATE.parent / ".github" / "workflows" / "rich-menu.yml").read_text(encoding="utf-8")
    assert "FrontendUrl" in load(str(TEMPLATE))["Outputs"]
    assert "OutputKey=='FrontendUrl'" in workflow


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 執行 CloudFront Function")
@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("/", "/index.html"),
        ("/subscription/", "/subscription/index.html"),
        ("/subscription", "/subscription/index.html"),
        ("/subscription/tags.js", "/subscription/tags.js"),
        ("/config.js", "/config.js"),
    ],
)
def test_frontend_index_rewrite(resources, uri, expected):
    code = resources["FrontendIndexRewrite"]["Properties"]["FunctionCode"]
    script = code + f"\nconsole.log(handler({{request: {{uri: {json.dumps(uri)}}}}}).uri);"
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == expected
