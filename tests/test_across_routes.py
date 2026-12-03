"""Tests that cross the routes: the brief's scenario, and what the logs may contain.

Both run the real vendor client against the local stub. Its pause is replaced
by a function that does nothing.
"""

import json

import pytest
from conftest import ACCESS_TOKEN, sign
from vendor_stub import SLOW, VendorStub

from cancellation.api import error_response, respond, state_response
from cancellation.vendor import VendorClient

RECEIVED = respond(200, {"received": True})
CANCELLED = state_response(200, "cancelled")
PENDING = state_response(202, "pending")


@pytest.fixture
def stub():
    with VendorStub() as stub:
        yield stub


@pytest.fixture
def vendor(stub):
    """The real vendor client, pointed at the stub, in place of the fake one."""
    return VendorClient(stub.url, timeout=2, sleep=lambda seconds: None)


def test_the_briefs_scenario(stub, vendor, cancel, deliver, get_state, put_record, put_secret, clock):
    put_record()
    put_secret({"vendor_api_key": "vendor-key-1", "webhook_signing_key": "signing-key-1"})
    stub.answer(SLOW, SLOW, SLOW)
    vendor.timeout = 0.1

    # The vendor is slower than the timeout on all three attempts.
    assert cancel() == PENDING
    assert len(stub.requests) == 3
    assert get_state() == state_response(200, "pending")

    # Then the vendor's webhook arrives.
    clock.advance(45)
    assert deliver() == RECEIVED

    # Then the state route is asked.
    assert get_state() == CANCELLED


# --- what the logs may contain

USER = "user-canary-1d4e"
OTHER_USER = "user-canary-8a77"
VENDOR_KEY = "vendor-key-canary-3e9f"
SIGNING_KEY = "signing-key-canary-c0d1"
WRONG_SIGNATURE = "signature-canary-91bd"
BODY_NOTE = "body-canary-55c2"
VENDOR_BODY = "vendor-body-canary-64aa"
FAILURE_MESSAGE = "simulated failure"

WEBHOOK_BODY = json.dumps({"vendorId": "ven-1", "note": BODY_NOTE})
CLAIMS = {"sub": USER}
INTERNAL_ERROR = error_response(500, "internal_error")


def signature_for(body):
    return sign(body.encode(), key=SIGNING_KEY)


class Captured:
    """Collects everything written to stdout, as text and as parsed log lines."""

    def __init__(self, capsys):
        self._capsys = capsys
        self.text = ""

    def take(self):
        out = self._capsys.readouterr().out
        self.text += out
        return [json.loads(line) for line in out.splitlines()]


def test_logs_captured_over_cancels_webhooks_and_state_reads(
    stub,
    cancel,
    deliver,
    get_state,
    put_record,
    put_secret,
    delete_secret,
    snapshot,
    store_hook,
    sent_events,
    clock,
    capsys,
):
    captured = Captured(capsys)
    stub.body = json.dumps({"detail": VENDOR_BODY}).encode()
    put_secret({"vendor_api_key": VENDOR_KEY, "webhook_signing_key": SIGNING_KEY})

    def record(**attributes):
        """Start again from a fresh record, so that no marker blocks the next cancel."""
        put_record(owner_user_id=USER, **attributes)

    def step(response, expected_response, expected_events):
        lines = captured.take()
        assert response == expected_response
        assert [line["event"] for line in lines] == expected_events
        return lines

    # Requests that succeed write nothing.
    record()
    stub.answer(200)
    step(cancel(claims=CLAIMS), CANCELLED, [])
    step(get_state(claims=CLAIMS), CANCELLED, [])
    step(deliver(body=WEBHOOK_BODY, signature=signature_for(WEBHOOK_BODY)), RECEIVED, [])

    # The vendor's other outcomes.
    record()
    stub.answer(400)
    step(cancel(claims=CLAIMS), error_response(502, "vendor_rejected"), ["vendor_refused"])
    record()
    stub.answer(503, 503, 503)
    step(cancel(claims=CLAIMS), PENDING, ["outcome_unknown"])
    record()
    stub.answer(401)
    step(cancel(claims=CLAIMS), INTERNAL_ERROR, ["vendor_key_invalid"])

    # Every other answer that is not a 2xx.
    record()
    flag_off = cancel(claims=CLAIMS, cancellation_enabled=False)
    step(flag_off, error_response(403, "feature_disabled"), ["feature_disabled"])
    step(cancel(claims={}), error_response(401, "unauthorized"), ["unauthorized"])
    step(get_state(claims={"sub": OTHER_USER}), error_response(404, "not_found"), ["not_found"])
    record(status="suspended")
    step(cancel(claims=CLAIMS), error_response(409, "not_cancellable"), ["not_cancellable"])
    wrongly_signed = deliver(body=WEBHOOK_BODY, signature=WRONG_SIGNATURE)
    lines = step(wrongly_signed, error_response(401, "invalid_signature"), ["invalid_signature"])
    assert "vendor_id" not in lines[0]
    not_json = "not json " + BODY_NOTE
    unparsable = deliver(body=not_json, signature=signature_for(not_json))
    step(unparsable, error_response(400, "bad_request"), ["bad_request"])
    unknown = json.dumps({"vendorId": "ven-unknown", "note": BODY_NOTE})
    lines = step(deliver(body=unknown, signature=signature_for(unknown)), RECEIVED, ["unknown_vendor_id"])
    assert lines[0]["vendor_id"] == "ven-unknown"

    # Failures of ours.
    record()
    store_hook.fail("GetItem")
    step(cancel(claims=CLAIMS), INTERNAL_ERROR, ["store_error"])
    store_hook.fail("UpdateItem")
    step(cancel(claims=CLAIMS), INTERNAL_ERROR, ["store_error"])
    record()
    stub.answer(200)
    store_hook.fail("UpdateItem", nth=2)
    step(cancel(claims=CLAIMS), PENDING, ["error_after_marker"])
    record(vendor_id=None)
    step(cancel(claims=CLAIMS), INTERNAL_ERROR, ["missing_vendor_id"])
    record()
    delete_secret()
    # The secret that was read is kept for 5 minutes; after that it has to be read again.
    clock.advance(300)
    step(cancel(claims=CLAIMS), INTERNAL_ERROR, ["secret_error"])

    # Each thing that must not be logged did reach the system.
    everything_sent = json.dumps(sent_events)
    for sent in (ACCESS_TOKEN, USER, OTHER_USER, WRONG_SIGNATURE, signature_for(WEBHOOK_BODY), BODY_NOTE):
        assert sent in everything_sent
    assert snapshot()["owner_user_id"] == {"S": USER}
    # The vendor's key was read from the secret and sent, and the stub answered with its body.
    assert {request.headers["authorization"] for request in stub.requests} == {f"Bearer {VENDOR_KEY}"}
    assert len(stub.requests) == 7 and VENDOR_BODY.encode() in stub.body
    # The signing key was read and used: the first webhook above was accepted with it.

    # None of it is in the log.
    for forbidden in (
        ACCESS_TOKEN,
        USER,
        OTHER_USER,
        VENDOR_KEY,
        SIGNING_KEY,
        WRONG_SIGNATURE,
        signature_for(WEBHOOK_BODY),
        BODY_NOTE,
        VENDOR_BODY,
        FAILURE_MESSAGE,
    ):
        assert forbidden not in captured.text

    # Every line has an event and a request ID.
    all_lines = [json.loads(line) for line in captured.text.splitlines()]
    assert len(all_lines) == 15
    assert all(line["event"] and line["request_id"] == "req-1" for line in all_lines)
