import json
import random
import time
from types import SimpleNamespace

import boto3
import handler
import pytest
from conftest import CANCEL, REGION, SECRET_ID, SIGNING_KEY, STATE, TABLE, VENDOR_INDEX, WEBHOOK, WEBHOOK_BODY, sign
from vendor_stub import VendorStub

from cancellation import retry_queue, vendor
from cancellation.api import error_response, respond, state_response

CONTEXT = SimpleNamespace(aws_request_id="lambda-request-1")
RETRY_QUEUE = "subscription-cancellation-test-retry"
# The URL moto gives a queue of that name.
RETRY_QUEUE_URL = f"https://sqs.{REGION}.amazonaws.com/123456789012/{RETRY_QUEUE}"
ENVIRONMENT = {
    "CANCELLATION_ENABLED": "true",
    "TABLE_NAME": TABLE,
    "VENDOR_INDEX_NAME": VENDOR_INDEX,
    "SECRET_ID": SECRET_ID,
    "VENDOR_BASE_URL": "https://billing-vendor.invalid",
    "RETRY_QUEUE_URL": RETRY_QUEUE_URL,
}


@pytest.fixture
def environment(aws, rig_client, monkeypatch):
    """Set the function's six environment variables, with the table and the retry queue in place.

    The test queue has no delay, so that a message sent to it can be received at once.
    """
    boto3.client("sqs", region_name=REGION).create_queue(QueueName=RETRY_QUEUE)

    def set_variables(**overrides):
        for name, value in {**ENVIRONMENT, **overrides}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

    set_variables()
    return set_variables


@pytest.fixture
def secret_reads_by_any_client(aws):
    """Count GetSecretValue calls made by clients that are created from now on.

    The entry point creates its own client, so the count is taken on the
    default session that new clients are made from.
    """
    reads = []
    boto3.setup_default_session(region_name=REGION)
    boto3.DEFAULT_SESSION.events.register(
        "before-call.secrets-manager.GetSecretValue", lambda **_: reads.append("GetSecretValue")
    )
    yield reads
    boto3.DEFAULT_SESSION = None


def state_event(make_event):
    return make_event(STATE, path_parameters={"subscriptionId": "sub-1"})


def webhook_event(make_event):
    raw = WEBHOOK_BODY.encode()
    return make_event(WEBHOOK, claims=None, headers={"x-signature": sign(raw)}, body=WEBHOOK_BODY)


# --- a request through the entry point


def test_the_handler_answers_a_request(environment, make_event, put_record):
    put_record(cancel_requested_at=int(time.time()) - 10)

    assert handler.handler(state_event(make_event), CONTEXT) == state_response(200, "pending")


def test_log_lines_carry_the_lambda_request_id(environment, make_event, logged):
    assert handler.handler(state_event(make_event), CONTEXT) == error_response(404, "not_found")
    assert [(line["event"], line["request_id"]) for line in logged()] == [("not_found", "lambda-request-1")]


def test_a_cancellation_through_the_entry_point_calls_the_vendor(
    environment, make_event, put_record, put_secret, snapshot
):
    put_record()
    put_secret({"vendor_api_key": "vendor-key-1"})
    started = int(time.time())

    with VendorStub(200) as stub:
        environment(VENDOR_BASE_URL=stub.url)
        event = make_event(CANCEL, path_parameters={"subscriptionId": "sub-1"})
        response = handler.handler(event, CONTEXT)

    assert response == state_response(200, "cancelled")
    assert [(request.method, request.path) for request in stub.requests] == [
        ("POST", "/v1/subscriptions/ven-1/cancel")
    ]
    assert stub.requests[0].headers["authorization"] == "Bearer vendor-key-1"
    assert snapshot()["status"] == {"S": "cancelled"}
    assert started <= int(snapshot()["cancelled_at"]["N"]) <= int(time.time())


# --- a retry message through the entry point


def test_a_retry_message_through_the_entry_point(
    environment, make_sqs_event, put_record, put_secret, snapshot, logged
):
    put_record(cancel_requested_at=int(time.time()) - 300)
    put_secret({"vendor_api_key": "vendor-key-1"})

    with VendorStub(200) as stub:
        environment(VENDOR_BASE_URL=stub.url)
        response = handler.handler(make_sqs_event(retry_queue.body("sub-1")), CONTEXT)

    assert response == {"batchItemFailures": []}
    assert [(request.method, request.path) for request in stub.requests] == [
        ("POST", "/v1/subscriptions/ven-1/cancel")
    ]
    assert snapshot()["status"] == {"S": "cancelled"}
    assert logged() == []


def test_a_retry_message_to_try_again_is_named_by_its_message_id(environment, make_sqs_event, put_record, logged):
    put_record(cancel_requested_at=int(time.time()) - 300)
    environment(CANCELLATION_ENABLED="false")
    event = make_sqs_event(retry_queue.body("sub-1"), receive_count=3)

    response = handler.handler(event, CONTEXT)

    assert response == {"batchItemFailures": [{"itemIdentifier": event["Records"][0]["messageId"]}]}
    # Handled as a retry, not as an HTTP request that found no route.
    assert [(line["event"], line["request_id"], line["receive_count"]) for line in logged()] == [
        ("retry_paused", "lambda-request-1", 3)
    ]


def test_records_from_another_source_are_not_taken_for_retry_messages(environment):
    event = {"Records": [{"eventSource": "aws:sns", "messageId": "message-1"}]}

    assert handler.handler(event, CONTEXT) == error_response(404, "not_found")


def test_without_the_queue_url_every_route_still_answers(
    environment, make_event, put_record, put_secret, logged
):
    put_record()
    put_secret({"vendor_api_key": "vendor-key-1"})

    with VendorStub(200) as stub:
        environment(VENDOR_BASE_URL=stub.url, RETRY_QUEUE_URL=None)
        response = handler.handler(make_event(CANCEL, path_parameters={"subscriptionId": "sub-1"}), CONTEXT)

    assert response == state_response(200, "cancelled")
    assert [(line["event"], line["level"], line["error_code"]) for line in logged()] == [
        ("retry_not_scheduled", "error", "RetryQueueMissing")
    ]


def test_the_retry_queue_sends_the_subscription_without_a_delay_of_its_own(environment):
    runtime = handler.build_runtime(ENVIRONMENT)
    sent = []
    runtime.retry_queue._client.meta.events.register(
        "before-parameter-build.sqs.SendMessage", lambda params, **_: sent.append(dict(params))
    )

    runtime.retry_queue.send("sub-1")

    # The wait is the queue's own setting, so the message carries no DelaySeconds.
    assert sent == [{"QueueUrl": RETRY_QUEUE_URL, "MessageBody": '{"subscription_id": "sub-1"}'}]
    received = boto3.client("sqs", region_name=REGION).receive_message(QueueUrl=RETRY_QUEUE_URL)["Messages"]
    assert [retry_queue.parse(message["Body"]) for message in received] == ["sub-1"]


# --- the runtime is built once and kept


def test_the_runtime_is_built_on_the_first_request_and_kept(environment, make_event):
    assert handler._runtime is None

    handler.handler(state_event(make_event), CONTEXT)
    first = handler._runtime
    handler.handler(state_event(make_event), CONTEXT)

    assert first is not None
    assert handler._runtime is first


def test_two_invocations_read_the_secret_once(
    environment, make_event, put_record, put_secret, secret_reads_by_any_client
):
    put_record("sub-1", vendor_id="ven-1")
    put_secret({"webhook_signing_key": SIGNING_KEY})
    received = respond(200, {"received": True})

    first = handler.handler(webhook_event(make_event), CONTEXT)
    # A new key in the secret. The second invocation must not see it yet,
    # because it reuses what the first one read.
    put_secret({"webhook_signing_key": "another-signing-key"})
    second = handler.handler(webhook_event(make_event), CONTEXT)

    assert (first, second) == (received, received)
    assert secret_reads_by_any_client == ["GetSecretValue"]


# --- the settings the runtime is built with


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("true", True, id="true"),
        pytest.param("false", False, id="false"),
        pytest.param("TRUE", False, id="TRUE"),
        pytest.param("1", False, id="1"),
        pytest.param("", False, id="empty"),
        pytest.param(None, False, id="not set"),
    ],
)
def test_only_the_exact_value_true_turns_the_feature_on(value, expected, environment, make_event, put_record):
    put_record(status="cancelled")
    environment(CANCELLATION_ENABLED=value)
    event = make_event(CANCEL, path_parameters={"subscriptionId": "sub-1"})

    response = handler.handler(event, CONTEXT)

    assert handler._runtime.cancellation_enabled is expected
    # A cancelled record is answered from the store, so the vendor is not needed here.
    assert response == (state_response(200, "cancelled") if expected else error_response(403, "feature_disabled"))


def test_the_aws_clients_have_the_documented_timeouts_and_retries(environment):
    runtime = handler.build_runtime(ENVIRONMENT)

    for client in (runtime.store._client, runtime.secret._client, runtime.retry_queue._client):
        config = client.meta.config
        assert config.connect_timeout == 2
        assert config.read_timeout == 2
        assert config.retries["total_max_attempts"] == 2
    assert runtime.store._client.meta.service_model.service_name == "dynamodb"
    assert runtime.secret._client.meta.service_model.service_name == "secretsmanager"
    assert runtime.retry_queue._client.meta.service_model.service_name == "sqs"


def test_the_vendor_client_has_the_documented_timeout_attempts_and_pauses(environment):
    runtime = handler.build_runtime(ENVIRONMENT)

    assert runtime.vendor.timeout == 5
    assert vendor.MAX_ATTEMPTS == 3
    assert vendor.PAUSE_CAPS_S == (0.5, 1.0)
    # The real pause and the real random source, not test doubles.
    assert runtime.vendor._sleep is time.sleep
    assert runtime.vendor._uniform is random.uniform
    assert runtime.vendor._base_url == "https://billing-vendor.invalid"


def test_the_runtime_uses_the_real_clock_and_the_named_resources(environment):
    runtime = handler.build_runtime(ENVIRONMENT)

    assert runtime.clock is time.time
    assert (runtime.store._table_name, runtime.store._vendor_index_name) == (TABLE, VENDOR_INDEX)
    assert runtime.secret._secret_id == SECRET_ID
    assert runtime.retry_queue._queue_url == RETRY_QUEUE_URL


def test_the_response_body_is_json_text(environment, make_event):
    response = handler.handler(state_event(make_event), CONTEXT)

    assert isinstance(response["body"], str)
    assert json.loads(response["body"]) == {"error": "not_found"}
