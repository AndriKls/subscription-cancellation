import base64
import hashlib
import hmac
import json

import pytest
from conftest import NOW
from handler import ROUTES

from cancellation.api import dispatch, error_response, respond

WEBHOOK = "POST /webhooks/billing/cancellation"
SIGNING_KEY = "signing-key-1"
BODY = '{"vendorId": "ven-1"}'
RECEIVED = respond(200, {"received": True})
INVALID_SIGNATURE = error_response(401, "invalid_signature")
BAD_REQUEST = error_response(400, "bad_request")
INTERNAL_ERROR = error_response(500, "internal_error")


def sign(raw, key=SIGNING_KEY):
    return hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def the_secret(put_secret):
    # Only the key this route asks for; the vendor's key is deliberately absent.
    put_secret({"webhook_signing_key": SIGNING_KEY})


@pytest.fixture
def deliver(make_event, make_runtime):
    """Deliver a webhook through dispatch and the function's own route table.

    signature is the header's value. By default it is the correct one for the
    body, and None leaves the header out.
    """

    def call(body=BODY, signature="correct", base64_encoded=False, cancellation_enabled=True):
        raw = body.encode()
        headers = {}
        if signature is not None:
            headers["x-signature"] = sign(raw) if signature == "correct" else signature
        event = make_event(
            WEBHOOK,
            claims=None,
            headers=headers,
            body=base64.b64encode(raw).decode() if base64_encoded else body,
            is_base64_encoded=base64_encoded,
        )
        return dispatch(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled), ROUTES)

    return call


# --- a valid delivery


def test_valid_signature_active_record(deliver, put_record, snapshot, logged):
    put_record()
    before = snapshot()

    assert deliver() == RECEIVED
    assert snapshot() == {**before, "status": {"S": "cancelled"}, "cancelled_at": {"N": str(NOW)}}
    assert logged() == []


def test_the_same_delivery_again(deliver, put_record, snapshot, clock, logged):
    put_record()
    deliver()
    after_the_first = snapshot()
    clock.advance(60)

    assert deliver() == RECEIVED
    assert snapshot() == after_the_first
    assert logged() == []


def test_flag_off(deliver, put_record, snapshot):
    put_record()

    assert deliver(cancellation_enabled=False) == RECEIVED
    assert snapshot()["status"] == {"S": "cancelled"}


def test_base64_encoded_body_whose_json_contains_extra_spaces_and_newlines(deliver, put_record, snapshot):
    put_record()
    body = '{\n  "vendorId" :   "ven-1"\n}\n'

    assert deliver(body=body, base64_encoded=True) == RECEIVED
    assert snapshot()["status"] == {"S": "cancelled"}


def test_base64_encoded_body_the_signature_is_checked_over_the_decoded_bytes(deliver, put_record, snapshot):
    put_record()
    before = snapshot()
    signature_of_the_encoded_text = sign(base64.b64encode(BODY.encode()))

    assert deliver(signature=signature_of_the_encoded_text, base64_encoded=True) == INVALID_SIGNATURE
    assert snapshot() == before


# --- the signature


@pytest.mark.parametrize(
    "signature",
    [
        pytest.param(None, id="signature header missing"),
        pytest.param("", id="signature header empty"),
        pytest.param(sign(BODY.encode(), key="another-key"), id="signature wrong: made with another key"),
        pytest.param(sign(b'{"vendorId": "ven-2"}'), id="signature wrong: made for another body"),
        pytest.param(sign(BODY.encode()).upper(), id="correct HMAC in upper-case hex"),
        pytest.param(sign(BODY.encode())[:-1] + "é", id="signature header with a non-ASCII character"),
    ],
)
def test_a_signature_that_does_not_match(signature, deliver, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()

    assert deliver(signature=signature) == INVALID_SIGNATURE
    assert snapshot() == before
    assert store_hook.calls == []
    # The body is not trusted yet, so its vendorId is not logged.
    assert logged() == [{"event": "invalid_signature", "request_id": "req-1", "level": "info", "time": NOW}]


def test_a_body_that_is_not_valid_base64_cannot_be_signed_for(make_event, make_runtime, put_record, store_hook):
    put_record()
    event = make_event(
        WEBHOOK, claims=None, headers={"x-signature": sign(BODY.encode())}, body="not base64!", is_base64_encoded=True
    )

    assert dispatch(event, "req-1", make_runtime(), ROUTES) == INVALID_SIGNATURE
    assert store_hook.calls == []


# --- the body


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("not json", id="body not JSON"),
        pytest.param('["ven-1"]', id="body JSON but not an object"),
        pytest.param('{"other": "ven-1"}', id="vendorId missing"),
        pytest.param('{"vendorId": ""}', id="vendorId empty"),
        pytest.param('{"vendorId": 42}', id="vendorId not a string"),
        pytest.param("", id="no body"),
    ],
)
def test_valid_signature_and_a_body_without_a_usable_vendor_id(body, deliver, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()

    assert deliver(body=body) == BAD_REQUEST
    assert snapshot() == before
    assert store_hook.calls == []
    assert [line["event"] for line in logged()] == ["bad_request"]


# --- finding the record


def test_valid_signature_unknown_vendor_id(deliver, put_record, snapshot, store_hook, logged):
    put_record(vendor_id="ven-other")
    before = snapshot()

    assert deliver() == RECEIVED
    assert snapshot() == before
    assert "UpdateItem" not in store_hook.calls
    assert [(line["event"], line["vendor_id"], line["level"]) for line in logged()] == [
        ("unknown_vendor_id", "ven-1", "info")
    ]


def test_valid_signature_two_records_with_this_vendor_id(deliver, put_record, snapshot, store_hook, logged):
    put_record("sub-1")
    put_record("sub-2")
    before = snapshot("sub-1"), snapshot("sub-2")

    assert deliver() == INTERNAL_ERROR
    assert (snapshot("sub-1"), snapshot("sub-2")) == before
    assert "UpdateItem" not in store_hook.calls
    assert [(line["event"], line["vendor_id"], line["level"]) for line in logged()] == [
        ("ambiguous_vendor_id", "ven-1", "error")
    ]


# --- a record the write cannot change


def test_valid_signature_record_with_an_unknown_status(deliver, put_record, snapshot, logged):
    put_record(status="suspended")
    before = snapshot()

    assert deliver() == RECEIVED
    assert snapshot() == before
    assert logged() == [
        {
            "event": "unexpected_status",
            "request_id": "req-1",
            "level": "error",
            "time": NOW,
            "subscription_id": "sub-1",
            "vendor_id": "ven-1",
            "record_status": "suspended",
        }
    ]


def test_record_deleted_between_the_index_query_and_the_write(
    deliver, put_record, delete_record, snapshot, store_hook, logged
):
    put_record()
    store_hook.before("UpdateItem", delete_record)

    assert deliver() == RECEIVED
    assert snapshot() is None
    assert store_hook.calls == ["Query", "UpdateItem"]
    assert [(line["event"], line["subscription_id"], line["level"]) for line in logged()] == [
        ("unexpected_status", "sub-1", "error")
    ]


# --- failures of ours


def test_secret_unreadable(deliver, delete_secret, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    delete_secret()

    assert deliver() == INTERNAL_ERROR
    assert snapshot() == before
    assert store_hook.calls == []
    assert [(line["event"], line["error_code"]) for line in logged()] == [
        ("secret_error", "ResourceNotFoundException")
    ]


def test_signing_key_empty(deliver, put_secret, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    put_secret({"vendor_api_key": "vendor-key-1", "webhook_signing_key": ""})

    assert deliver() == INTERNAL_ERROR
    assert snapshot() == before
    assert store_hook.calls == []
    assert [(line["event"], line["error_code"]) for line in logged()] == [("secret_error", "SecretKeyEmpty")]


@pytest.mark.parametrize(
    "operation",
    [pytest.param("Query", id="the index query fails"), pytest.param("UpdateItem", id="the store write fails")],
)
def test_a_store_failure(operation, deliver, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    store_hook.fail(operation)

    assert deliver() == INTERNAL_ERROR
    assert snapshot() == before
    lines = logged()
    assert [(line["event"], line["error_code"], line["vendor_id"]) for line in lines] == [
        ("store_error", "InternalServerError", "ven-1")
    ]
    assert "simulated failure" not in json.dumps(lines)
