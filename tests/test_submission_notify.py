"""新投稿通知與審核結果信（#114）。用 moto 模擬 SNS、SQS、SES。"""

import json

import boto3
import notify
import pytest
from botocore.exceptions import EndpointConnectionError
from moto.core import DEFAULT_ACCOUNT_ID
from moto.ses import ses_backends
from test_review_api import aws, review, ssm, stored, submitted  # noqa: F401
from test_submission_api import call, create


@pytest.fixture
def inbox(ssm, monkeypatch):  # noqa: F811
    """訂閱新投稿通知的信箱，回傳收到的訊息。"""
    topic = boto3.client("sns").create_topic(Name="new")["TopicArn"]
    queue = boto3.resource("sqs").create_queue(QueueName="inbox")
    boto3.client("sns").subscribe(TopicArn=topic, Protocol="sqs", Endpoint=queue.attributes["QueueArn"])
    monkeypatch.setenv("REVIEW_TOPIC_ARN", topic)
    return lambda: [json.loads(m.body)["Message"] for m in queue.receive_messages(MaxNumberOfMessages=10)]


@pytest.fixture
def sent(ssm, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SUBMISSION_EMAIL_SENDER", "team@example.com")
    boto3.client("sesv2").create_email_identity(EmailIdentity="team@example.com")
    return ses_backends[DEFAULT_ACCOUNT_ID]["ap-east-2"].sent_messages


def decide(aws, action, **body):  # noqa: F811
    mine = submitted()
    status, result = review(action, mine["submission_id"], {"version": stored(aws, mine)["version"], **body})
    assert status == 200
    return mine, result


def test_reviewers_hear_about_each_submission_once(inbox):
    mine = create()
    assert inbox() == []  # 草稿不通知
    call("POST /submissions/{submission_id}/submit", **mine)
    call("POST /submissions/{submission_id}/submit", **mine)  # 連點
    (message,) = inbox()
    assert "https://web.example/review/" in message
    assert "職涯" not in message and "host@example.com" not in message


def test_submission_succeeds_when_notification_fails(aws, ssm, monkeypatch, caplog):  # noqa: F811
    monkeypatch.delenv("REVIEW_TOPIC_ARN", raising=False)
    mine = create()
    assert call("POST /submissions/{submission_id}/submit", **mine)[0] == 200
    assert stored(aws, mine)["state"] == "submitted"
    assert "Reviewer notification failed: KeyError" in caplog.text


def test_host_gets_the_result_by_email(aws, sent):  # noqa: F811
    assert decide(aws, "approve")[1]["email"] == "sent"
    assert decide(aws, "reject", reason="地點不完整")[1]["email"] == "sent"
    approved, rejected = sent
    assert approved.destinations["ToAddresses"] == ["host@example.com"]
    assert approved.subject == "活動已發布：AI 時代的職涯選擇"
    assert "https://web.example/events/#event/" in approved.body
    assert "職涯" not in rejected.subject + rejected.body  # 標題是外人寫的，不能借退回信寄給沒驗證過的地址
    assert "地點不完整" in rejected.body and "https://web.example/host-submission/" in rejected.body


def test_spam_is_rejected_without_email(aws, sent):  # noqa: F811
    mine, result = decide(aws, "reject", reason="廣告", spam=True)
    assert (stored(aws, mine)["state"], result["email"], sent) == ("rejected", "skipped", [])


@pytest.mark.parametrize("action,state", [("approve", "approved"), ("reject", "rejected")])
def test_email_failure_keeps_the_decision_and_is_reported(aws, sent, monkeypatch, caplog, action, state):  # noqa: F811
    real = notify.boto3.client

    def client(name, **kwargs):
        if name == "sesv2":
            raise EndpointConnectionError(endpoint_url="host@example.com")
        return real(name, **kwargs)

    monkeypatch.setattr(notify.boto3, "client", client)
    mine, result = decide(aws, action, reason="x")
    assert (stored(aws, mine)["state"], result["email"]) == (state, "failed")
    assert "host@example.com" not in caplog.text


def test_no_email_until_a_sender_is_configured(aws, ssm):  # noqa: F811
    assert decide(aws, "approve")[1]["email"] == "off"


def test_subject_stays_on_one_line(sent):
    notify.email_approved("host@example.com", "標題\n第二行", "https://web.example")
    assert sent[0].subject == "活動已發布：標題 第二行"
