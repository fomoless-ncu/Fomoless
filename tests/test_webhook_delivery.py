"""webhook 的背景執行與重送處理（#132）：等 AI 的訊息先回 200，同一個事件只回覆一次。"""

import json
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws
from test_lambda_local import AI_QUESTION, USER_ID, line_calls, local_services, reply_text, signed_event  # noqa: F401

import app
import delivery


@pytest.fixture
def lambda_client(monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fomoless-dev-line-webhook")
    with patch.object(delivery.boto3, "client") as client:
        yield client.return_value


@pytest.fixture
def deliveries(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="deliveries",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
        )
        monkeypatch.setattr(delivery, "DELIVERIES_TABLE", "deliveries")
        yield table


def test_ai_question_is_answered_in_background(local_services, lambda_client):  # noqa: F811
    assert app.handler(signed_event(AI_QUESTION), None)["statusCode"] == 200
    assert line_calls(local_services) == []  # 這次請求只負責回 200

    call = lambda_client.invoke.call_args.kwargs
    assert (call["FunctionName"], call["InvocationType"]) == ("fomoless-dev-line-webhook", "Event")
    app.handler(json.loads(call["Payload"]), None)
    assert "文學院講座" in reply_text(local_services)
    assert lambda_client.invoke.call_count == 1  # 背景執行不會再呼叫自己


@pytest.mark.parametrize("text", ["本週活動", "你好", "所有活動"])
def test_instant_reply_stays_in_the_request(local_services, lambda_client, text):  # noqa: F811
    app.handler(signed_event(text), None)
    assert line_calls(local_services) == ["reply_message"]
    lambda_client.invoke.assert_not_called()


def test_dispatch_failure_answers_in_the_request(local_services, lambda_client, caplog):  # noqa: F811
    lambda_client.invoke.side_effect = RuntimeError(f"denied {USER_ID}")
    app.handler(signed_event(AI_QUESTION), None)
    assert "文學院講座" in reply_text(local_services)
    assert "RuntimeError" in caplog.text
    assert USER_ID not in caplog.text


def test_background_request_still_needs_a_valid_signature(local_services):  # noqa: F811
    event = {**signed_event(AI_QUESTION), "background": True}
    event["headers"] = {"X-Line-Signature": "wrong"}
    assert app.handler(event, None)["statusCode"] == 400
    assert line_calls(local_services) == []


def test_event_is_handled_once(deliveries):
    assert delivery.first_delivery("01EVENT")
    assert not delivery.first_delivery("01EVENT")
    assert delivery.first_delivery("01OTHER")
    [item, _] = deliveries.scan()["Items"]
    assert set(item) == {"event_id", "expires_at"}


def test_redelivered_event_gets_no_second_reply(local_services, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(app, "first_delivery", lambda event_id: event_id not in seen and not seen.append(event_id))
    for _ in range(2):
        assert app.handler(signed_event("本週活動"), None)["statusCode"] == 200
    assert line_calls(local_services) == ["reply_message"]


def test_delivery_check_failure_still_replies(deliveries, caplog):
    deliveries.delete()
    assert delivery.first_delivery("01EVENT")
    assert "Delivery check failed" in caplog.text
