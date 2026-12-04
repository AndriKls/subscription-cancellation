"""The retry: one delivery of a retry message, as the queue makes it every 5 minutes."""

import json

import pytest
from conftest import NOW

from cancellation import retry
from cancellation.api import state_response
from cancellation.retry_queue import body
from cancellation.vendor import CONFIRMED, KEY_INVALID, REFUSED, UNKNOWN, Outcome

VENDOR_KEY = "vendor-key-1"
# The marker the cancel request wrote, one interval before this attempt.
MARKER = NOW - 300

DONE = {"batchItemFailures": []}
AGAIN = {"batchItemFailures": [{"itemIdentifier": "message-1"}]}


def number(value):
    return {"N": str(value)}


@pytest.fixture(autouse=True)
def the_secret(put_secret):
    put_secret({"vendor_api_key": VENDOR_KEY})


# --- the vendor's outcomes


def test_vendor_confirms(run_retry, vendor, put_record, snapshot, logged):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()

    assert run_retry() == DONE
    assert vendor.calls == [("ven-1", VENDOR_KEY)]
    assert snapshot() == {
        **before,
        "status": {"S": "cancelled"},
        "cancelled_at": number(NOW),
        "cancel_requested_at": number(NOW),
    }
    assert logged() == []


def test_vendor_refuses(run_retry, vendor, put_record, snapshot, logged):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()
    del before["cancel_requested_at"]
    vendor.outcome = Outcome(REFUSED, 400)

    assert run_retry(receive_count=7) == DONE
    # The refusal removed the marker this attempt wrote, so the attempt passed on its own marker.
    assert snapshot() == {**before, "cancel_refused_at": number(NOW)}
    assert logged() == [
        {
            "event": "vendor_refused",
            "request_id": "req-1",
            "level": "info",
            "time": NOW,
            "subscription_id": "sub-1",
            "status_code": 400,
            "receive_count": 7,
        }
    ]


def test_vendor_key_invalid(run_retry, vendor, put_record, snapshot, logged):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()
    del before["cancel_requested_at"]
    vendor.outcome = Outcome(KEY_INVALID, 401)

    assert run_retry() == DONE
    # Active, the marker removed, and no cancel_refused_at.
    assert snapshot() == before
    assert [(line["event"], line["level"], line["status_code"]) for line in logged()] == [
        ("vendor_key_invalid", "error", 401)
    ]


def test_vendor_outcome_unknown(run_retry, get_state, vendor, put_record, snapshot, logged):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()
    vendor.outcome = Outcome(UNKNOWN, 503)

    assert run_retry(receive_count=2) == AGAIN
    assert len(vendor.calls) == 1
    # A fresh marker, so the record keeps reading pending until the next attempt.
    assert snapshot() == {**before, "cancel_requested_at": number(NOW)}
    assert get_state() == state_response(200, "pending")
    assert [(line["event"], line["status_code"], line["receive_count"]) for line in logged()] == [
        ("outcome_unknown", 503, 2)
    ]


# --- ended without a vendor call


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"status": "cancelled", "cancelled_at": NOW - 100, "cancel_requested_at": MARKER},
        {"status": "suspended", "cancel_requested_at": MARKER},
        {"cancel_refused_at": NOW - 100},
    ],
    ids=["record missing", "cancelled", "not active", "no marker, as after a refusal or an invalid key"],
)
def test_a_settled_cancellation_ends_without_a_vendor_call(
    record, run_retry, vendor, put_record, snapshot, store_hook, logged
):
    if record is not None:
        put_record(**record)
    before = snapshot()

    assert run_retry() == DONE
    assert vendor.calls == []
    assert store_hook.calls == ["GetItem"]
    assert snapshot() == before
    assert logged() == []


def test_a_webhook_between_the_read_and_the_marker_refresh_ends_it(
    run_retry, vendor, put_record, snapshot, store_hook
):
    put_record(cancel_requested_at=MARKER)
    cancelled = {"status": "cancelled", "cancelled_at": NOW - 1, "cancel_requested_at": MARKER}
    store_hook.before("UpdateItem", lambda: put_record(**cancelled))

    assert run_retry() == DONE
    assert vendor.calls == []
    # The refresh failed its condition on status: the marker is the old one.
    assert snapshot()["status"] == {"S": "cancelled"}
    assert snapshot()["cancel_requested_at"] == number(MARKER)


def test_a_refusal_between_the_read_and_the_marker_refresh_ends_it(
    run_retry, vendor, put_record, snapshot, store_hook
):
    put_record(cancel_requested_at=MARKER)
    # Another request's refusal replaces the record with one that has no marker.
    store_hook.before("UpdateItem", lambda: put_record(cancel_refused_at=NOW - 1))

    assert run_retry() == DONE
    assert vendor.calls == []
    assert "cancel_requested_at" not in snapshot()


def test_a_record_without_vendor_id_is_tried_again(
    run_retry, vendor, put_record, snapshot, store_hook, secret_reads, logged
):
    put_record(vendor_id=None, cancel_requested_at=MARKER)
    before = snapshot()

    assert run_retry() == AGAIN
    assert vendor.calls == []
    assert store_hook.calls == ["GetItem"]
    assert secret_reads == []
    assert snapshot() == before
    assert [(line["event"], line["level"]) for line in logged()] == [("missing_vendor_id", "error")]


# --- tried again later without a vendor call


def test_a_marker_29_s_old_is_left_to_the_request_that_wrote_it(run_retry, vendor, put_record, snapshot, logged):
    put_record(cancel_requested_at=NOW - 29)
    before = snapshot()

    assert run_retry() == AGAIN
    assert vendor.calls == []
    assert snapshot() == before
    assert logged() == []


def test_flag_off_pauses_the_retry_until_the_flag_is_on(
    run_retry, vendor, put_record, snapshot, store_hook, clock, logged
):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()

    assert run_retry(cancellation_enabled=False) == AGAIN
    assert vendor.calls == []
    assert store_hook.calls == []
    assert snapshot() == before
    assert [(line["event"], line["level"]) for line in logged()] == [("retry_paused", "info")]

    clock.advance(300)
    assert run_retry(receive_count=2) == DONE
    assert len(vendor.calls) == 1
    assert snapshot()["status"] == {"S": "cancelled"}


def test_a_marker_a_day_old_still_counts(run_retry, vendor, put_record, snapshot):
    # A message moved back from the dead-letter queue finds its chain's last marker.
    put_record(cancel_requested_at=NOW - 90_000)

    assert run_retry() == DONE
    assert len(vendor.calls) == 1
    assert snapshot()["status"] == {"S": "cancelled"}


# --- failures: tried again, and logged with the error code only


@pytest.mark.parametrize(
    "operation, nth, outcome",
    [
        ("GetItem", 1, Outcome(CONFIRMED, 200)),
        ("UpdateItem", 1, Outcome(CONFIRMED, 200)),
        ("UpdateItem", 2, Outcome(CONFIRMED, 200)),
        ("UpdateItem", 2, Outcome(REFUSED, 400)),
        ("UpdateItem", 2, Outcome(KEY_INVALID, 401)),
    ],
    ids=[
        "the read",
        "the marker refresh",
        "the write after a confirmation",
        "the write after a refusal",
        "the marker removal after an invalid key",
    ],
)
def test_a_store_failure_tries_again(operation, nth, outcome, run_retry, vendor, put_record, store_hook, logged):
    put_record(cancel_requested_at=MARKER)
    vendor.outcome = outcome
    store_hook.fail(operation, nth=nth)

    assert run_retry() == AGAIN
    last = logged()[-1]
    assert (last["event"], last["level"], last["error_code"]) == ("retry_failed", "error", "InternalServerError")


def test_a_confirmation_whose_write_failed_is_completed_by_the_next_attempt(
    run_retry, vendor, put_record, snapshot, store_hook, clock
):
    put_record(cancel_requested_at=MARKER)
    store_hook.fail("UpdateItem", nth=2)

    assert run_retry() == AGAIN
    assert snapshot()["status"] == {"S": "active"}

    clock.advance(300)
    assert run_retry(receive_count=2) == DONE
    assert len(vendor.calls) == 2
    assert snapshot()["status"] == {"S": "cancelled"}


def test_a_secret_failure_tries_again_and_the_record_stays_pending(
    run_retry, get_state, vendor, put_record, delete_secret, snapshot, logged
):
    put_record(cancel_requested_at=MARKER)
    delete_secret()

    assert run_retry() == AGAIN
    assert vendor.calls == []
    # The marker was refreshed before the secret was read.
    assert snapshot()["cancel_requested_at"] == number(NOW)
    assert get_state() == state_response(200, "pending")
    assert [(line["event"], line["error_code"]) for line in logged()] == [("retry_failed", "ResourceNotFoundException")]


def test_an_unexpected_error_tries_again_and_logs_only_its_class(run_retry, vendor, put_record, logged):
    put_record(cancel_requested_at=MARKER)
    vendor.error = RuntimeError("user-1 could not be cancelled")

    assert run_retry() == AGAIN
    lines = logged()
    assert [(line["event"], line["level"], line["error_code"]) for line in lines] == [
        ("retry_failed", "error", "RuntimeError")
    ]
    assert "user-1" not in json.dumps(lines)


@pytest.mark.parametrize(
    "message_body, code",
    [
        ("not json", "JSONDecodeError"),
        ('["sub-1"]', "ValueError"),
        ('{"subscriptionId": "sub-1"}', "ValueError"),
        ('{"subscription_id": ""}', "ValueError"),
    ],
    ids=["not json", "not an object", "another field name", "empty"],
)
def test_a_malformed_message_is_tried_again_until_the_dead_letter_queue(
    message_body, code, run_retry, vendor, store_hook, logged
):
    assert run_retry(body=message_body) == AGAIN
    assert vendor.calls == []
    assert store_hook.calls == []
    lines = logged()
    assert [(line["event"], line["error_code"]) for line in lines] == [("retry_failed", code)]
    assert "subscription_id" not in lines[0]


# --- a batch


def test_each_message_in_a_batch_is_judged_on_its_own(make_sqs_event, make_runtime, vendor, put_record):
    put_record("sub-1", cancel_requested_at=MARKER)
    put_record("sub-2", vendor_id="ven-2", status="cancelled")
    vendor.outcome = Outcome(UNKNOWN, None)
    event = make_sqs_event(body("sub-2"), body("sub-1"))

    # Only the second message, for the subscription still unresolved, is to be tried again.
    assert retry.handle(event, "req-1", make_runtime()) == {"batchItemFailures": [{"itemIdentifier": "message-2"}]}
    assert vendor.calls == [("ven-1", VENDOR_KEY)]
