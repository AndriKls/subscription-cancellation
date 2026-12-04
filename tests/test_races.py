"""Races between a cancel request and another request for the same subscription.

Each test sends the second request in the middle of the first: either during
the first one's vendor call, through the fake vendor, or between its read and
its marker write, through the store hook. Each test also checks that the
second request really ran, exactly once.
"""

import pytest
from conftest import NOW, SIGNING_KEY

from cancellation.api import respond, state_response
from cancellation.vendor import CONFIRMED, KEY_INVALID, REFUSED, UNKNOWN, Outcome

CANCELLED = state_response(200, "cancelled")
PENDING = state_response(202, "pending")
RECEIVED = respond(200, {"received": True})
# The clock moves 3 seconds before a webhook sent in the middle, and 3 after.
WEBHOOK_TIME = NOW + 3


def number(value):
    return {"N": str(value)}


@pytest.fixture(autouse=True)
def the_secret(put_secret):
    put_secret({"vendor_api_key": "vendor-key-1", "webhook_signing_key": SIGNING_KEY})


class WebhookInTheMiddle:
    """Delivers the webhook when called, and keeps what it answered and left behind.

    The clock moves on before and after the delivery. The webhook's time then
    differs from any time the cancel request around it could write, so a write
    by that request that should have failed its condition would show.
    """

    def __init__(self, deliver, clock, snapshot):
        self._deliver = deliver
        self._clock = clock
        self._snapshot = snapshot
        self.responses = []
        self.record_after = None

    def __call__(self):
        self._clock.advance(3)
        self.responses.append(self._deliver())
        self.record_after = self._snapshot()
        self._clock.advance(3)


@pytest.fixture
def webhook(deliver, clock, snapshot):
    return WebhookInTheMiddle(deliver, clock, snapshot)


def test_a_second_cancel_issued_during_the_first_ones_vendor_call(
    cancel, vendor, retry_queue, put_record, snapshot, clock
):
    put_record()
    before = snapshot()
    second_responses = []

    def second_cancel():
        clock.advance(3)
        second_responses.append(cancel())

    vendor.during_call = second_cancel
    vendor.outcome = Outcome(UNKNOWN, 503)

    first_response = cancel()

    assert second_responses == [PENDING]
    assert first_response == PENDING
    # Only the first request reached the vendor, and the marker is the one it wrote.
    assert len(vendor.calls) == 1
    assert snapshot() == {**before, "cancel_requested_at": number(NOW)}
    # Each request left the record active with a marker, so each scheduled a retry.
    assert retry_queue.calls == ["sub-1", "sub-1"]


def test_webhook_handled_between_the_read_and_the_marker_write(
    cancel, vendor, webhook, put_record, snapshot, store_hook
):
    put_record()
    store_hook.before("UpdateItem", webhook)

    response = cancel()

    assert webhook.responses == [RECEIVED]
    assert response == CANCELLED
    # The marker write failed its condition: the vendor was not called and no marker was written.
    assert vendor.calls == []
    assert snapshot() == webhook.record_after
    assert snapshot()["cancelled_at"] == number(WEBHOOK_TIME)
    assert "cancel_requested_at" not in snapshot()


def test_webhook_handled_during_the_vendor_call_vendor_then_confirms(
    cancel, vendor, webhook, put_record, snapshot, logged
):
    put_record()
    vendor.during_call = webhook
    vendor.outcome = Outcome(CONFIRMED, 200)

    response = cancel()

    assert webhook.responses == [RECEIVED]
    assert response == CANCELLED
    assert len(vendor.calls) == 1
    # The cancel request's own write failed its condition: cancelled_at is still the webhook's.
    assert snapshot() == webhook.record_after
    assert snapshot()["cancelled_at"] == number(WEBHOOK_TIME)
    assert logged() == []


def test_webhook_handled_during_the_vendor_call_vendor_then_refuses(cancel, vendor, webhook, put_record, snapshot):
    put_record()
    vendor.during_call = webhook
    vendor.outcome = Outcome(REFUSED, 400)

    response = cancel()

    assert webhook.responses == [RECEIVED]
    # The refusal write failed its condition: the answer is 200 and no refusal is recorded.
    assert response == CANCELLED
    assert len(vendor.calls) == 1
    assert snapshot() == webhook.record_after
    assert snapshot()["status"] == {"S": "cancelled"}
    assert "cancel_refused_at" not in snapshot()


def test_webhook_handled_during_the_vendor_call_vendor_outcome_unknown(
    cancel, get_state, vendor, webhook, put_record, snapshot, store_hook
):
    put_record()
    vendor.during_call = webhook
    vendor.outcome = Outcome(UNKNOWN, None)

    response = cancel()

    assert webhook.responses == [RECEIVED]
    # Cancel does not read the record again, so it still answers pending and writes nothing.
    assert response == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == webhook.record_after
    assert store_hook.calls.count("UpdateItem") == 2
    assert get_state() == CANCELLED


def test_webhook_handled_during_the_vendor_call_vendor_key_then_invalid(cancel, vendor, webhook, put_record, snapshot):
    put_record()
    vendor.during_call = webhook
    vendor.outcome = Outcome(KEY_INVALID, 401)

    response = cancel()

    assert webhook.responses == [RECEIVED]
    # The marker removal failed its condition: the answer is 200 and the record is as the webhook left it.
    assert response == CANCELLED
    assert len(vendor.calls) == 1
    assert snapshot() == webhook.record_after
