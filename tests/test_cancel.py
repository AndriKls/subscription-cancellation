import json

import pytest
from conftest import DEFAULT_CLAIMS, NOW

from cancellation.api import error_response, state_response
from cancellation.vendor import CONFIRMED, KEY_INVALID, REFUSED, UNKNOWN, Outcome

VENDOR_KEY = "vendor-key-1"

CANCELLED = state_response(200, "cancelled")
PENDING = state_response(202, "pending")
NOT_FOUND = error_response(404, "not_found")
INTERNAL_ERROR = error_response(500, "internal_error")


def number(value):
    return {"N": str(value)}


@pytest.fixture(autouse=True)
def the_secret(put_secret):
    # Only the key this route asks for; the webhook's key is deliberately absent.
    put_secret({"vendor_api_key": VENDOR_KEY})


def events(lines):
    return [line["event"] for line in lines]


# --- the vendor's outcomes


def test_active_record_vendor_confirms(cancel, vendor, put_record, snapshot, logged):
    put_record()
    before = snapshot()

    assert cancel() == CANCELLED
    assert vendor.calls == [("ven-1", VENDOR_KEY)]
    assert snapshot() == {
        **before,
        "status": {"S": "cancelled"},
        "cancelled_at": number(NOW),
        "cancel_requested_at": number(NOW),
    }
    assert logged() == []


def test_active_record_vendor_outcome_unknown(cancel, vendor, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(UNKNOWN, 503)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == {**before, "cancel_requested_at": number(NOW)}
    assert [(line["event"], line["status_code"]) for line in logged()] == [("outcome_unknown", 503)]


def test_active_record_vendor_refuses(cancel, vendor, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(REFUSED, 400)

    assert cancel() == error_response(502, "vendor_rejected")
    assert len(vendor.calls) == 1
    assert snapshot() == {**before, "cancel_refused_at": number(NOW)}
    # One line with the subscription, the vendor's status code and the time.
    assert logged() == [
        {
            "event": "vendor_refused",
            "request_id": "req-1",
            "level": "info",
            "time": NOW,
            "subscription_id": "sub-1",
            "status_code": 400,
        }
    ]


def test_vendor_refuses_then_a_second_cancel_that_the_vendor_confirms(cancel, vendor, put_record, snapshot, clock):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(REFUSED, 400)
    first = cancel()
    clock.advance(5)
    vendor.outcome = Outcome(CONFIRMED, 200)

    second = cancel()

    assert (first, second) == (error_response(502, "vendor_rejected"), CANCELLED)
    assert len(vendor.calls) == 2
    assert snapshot() == {
        **before,
        "status": {"S": "cancelled"},
        "cancel_refused_at": number(NOW),
        "cancel_requested_at": number(NOW + 5),
        "cancelled_at": number(NOW + 5),
    }


def test_active_record_vendor_key_invalid(cancel, vendor, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(KEY_INVALID, 401)

    assert cancel() == INTERNAL_ERROR
    assert len(vendor.calls) == 1
    # Active, the marker removed, and no cancel_refused_at.
    assert snapshot() == before
    assert [(line["event"], line["level"], line["status_code"]) for line in logged()] == [
        ("vendor_key_invalid", "error", 401)
    ]


# --- answered from the record, without a vendor call


def test_already_cancelled_marker_still_present(cancel, vendor, retry_queue, put_record, snapshot, logged):
    put_record(status="cancelled", cancelled_at=NOW - 60, cancel_requested_at=NOW - 61)
    before = snapshot()

    assert cancel() == CANCELLED
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert snapshot() == before
    assert logged() == []


def test_marker_29_s_old(cancel, vendor, retry_queue, put_record, snapshot, logged):
    put_record(cancel_requested_at=NOW - 29)
    before = snapshot()

    assert cancel() == PENDING
    assert vendor.calls == []
    # The marker may be this request's own, written by a retried call whose
    # reply was lost, so the retry is scheduled here too.
    assert retry_queue.calls == ["sub-1"]
    assert snapshot() == before
    assert logged() == []


def test_marker_30_s_old_vendor_outcome_unknown(cancel, vendor, put_record, snapshot):
    put_record(cancel_requested_at=NOW - 30)
    before = snapshot()
    vendor.outcome = Outcome(UNKNOWN, None)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == {**before, "cancel_requested_at": number(NOW)}


# --- the retry message


@pytest.mark.parametrize(
    "outcome",
    [Outcome(CONFIRMED, 200), Outcome(REFUSED, 400), Outcome(KEY_INVALID, 401), Outcome(UNKNOWN, 503)],
    ids=["confirmed", "refused", "key invalid", "unknown"],
)
def test_the_retry_is_scheduled_before_the_vendor_call(outcome, cancel, vendor, retry_queue, put_record):
    put_record()
    vendor.outcome = outcome
    scheduled_during_the_call = []
    vendor.during_call = lambda: scheduled_during_the_call.append(list(retry_queue.calls))

    cancel()

    # Already in the queue while the vendor is being called, and sent once.
    assert scheduled_during_the_call == [["sub-1"]]
    assert retry_queue.calls == ["sub-1"]


def test_a_failed_send_is_logged_and_the_vendor_is_still_called(cancel, vendor, retry_queue, put_record, logged):
    put_record()
    retry_queue.error = RuntimeError("user-1 could not be scheduled")

    assert cancel() == CANCELLED
    assert len(vendor.calls) == 1
    lines = logged()
    assert [(line["event"], line["level"], line["error_code"]) for line in lines] == [
        ("retry_not_scheduled", "error", "RuntimeError")
    ]
    assert "user-1" not in json.dumps(lines)


def test_a_failed_send_then_an_unknown_outcome(cancel, vendor, retry_queue, put_record, logged):
    put_record()
    retry_queue.error = RuntimeError("simulated failure")
    vendor.outcome = Outcome(UNKNOWN, 503)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert events(logged()) == ["retry_not_scheduled", "outcome_unknown"]


def test_a_failed_send_with_a_marker_29_s_old(cancel, vendor, retry_queue, put_record, logged):
    put_record(cancel_requested_at=NOW - 29)
    retry_queue.error = RuntimeError("simulated failure")

    assert cancel() == PENDING
    assert vendor.calls == []
    assert events(logged()) == ["retry_not_scheduled"]


# --- a record the caller may not cancel


@pytest.mark.parametrize(
    "record, reason",
    [
        pytest.param(None, "missing", id="record missing"),
        pytest.param({"owner_user_id": "user-2"}, "not_owner", id="record owned by someone else"),
        pytest.param(
            {"owner_user_id": "user-2", "vendor_id": None},
            "not_owner",
            id="record without vendor_id owned by someone else",
        ),
    ],
)
def test_not_found(record, reason, cancel, vendor, retry_queue, put_record, snapshot, logged):
    if record is not None:
        put_record(**record)
    before = snapshot()

    # The whole answer is the same in each case: status, headers and body.
    assert cancel() == NOT_FOUND
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert snapshot() == before
    lines = logged()
    assert [(line["event"], line["reason"]) for line in lines] == [("not_found", reason)]
    assert "user-1" not in json.dumps(lines) and "user-2" not in json.dumps(lines)


def test_a_cancelled_record_without_vendor_id(cancel, vendor, put_record, snapshot):
    put_record(status="cancelled", vendor_id=None)
    before = snapshot()

    assert cancel() == CANCELLED
    assert vendor.calls == []
    assert snapshot() == before


@pytest.mark.parametrize("claims", [{}, {"sub": ""}], ids=["no sub claim", "empty sub claim"])
def test_no_sub_claim(claims, cancel, vendor, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()

    assert cancel(claims=claims) == error_response(401, "unauthorized")
    assert vendor.calls == []
    assert snapshot() == before
    assert store_hook.calls == []
    assert events(logged()) == ["unauthorized"]


@pytest.mark.parametrize("claims", [DEFAULT_CLAIMS, {}], ids=["with a sub claim", "without a sub claim"])
def test_flag_off(claims, cancel, vendor, put_record, snapshot, store_hook, secret_reads, logged):
    put_record()
    before = snapshot()

    # The flag is judged first, so a request without sub also gets 403, not 401.
    assert cancel(claims=claims, cancellation_enabled=False) == error_response(403, "feature_disabled")
    assert vendor.calls == []
    assert snapshot() == before
    assert store_hook.calls == []
    assert secret_reads == []
    assert events(logged()) == ["feature_disabled"]


def test_status_is_an_unknown_value(cancel, vendor, retry_queue, put_record, snapshot, logged):
    put_record(status="suspended")
    before = snapshot()

    assert cancel() == error_response(409, "not_cancellable")
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert snapshot() == before
    assert [(line["event"], line["record_status"]) for line in logged()] == [("not_cancellable", "suspended")]


# --- failures of ours before the marker: 500, and the record untouched


def test_the_record_read_fails(cancel, vendor, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    store_hook.fail("GetItem")

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert snapshot() == before
    assert [(line["event"], line["error_code"]) for line in logged()] == [("store_error", "InternalServerError")]


def test_active_record_without_vendor_id(cancel, vendor, put_record, snapshot, store_hook, secret_reads, logged):
    put_record(vendor_id=None)
    before = snapshot()

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert snapshot() == before
    # Judged after ownership and status, and before the secret is read or the marker written.
    assert store_hook.calls == ["GetItem"]
    assert secret_reads == []
    assert [(line["event"], line["level"]) for line in logged()] == [("missing_vendor_id", "error")]


def test_active_record_with_an_empty_vendor_id(
    cancel, vendor, store, put_record, snapshot, store_hook, secret_reads, logged, monkeypatch
):
    # The table refuses an empty string in an attribute its index is keyed on,
    # so no such record can be stored. The read is replaced here to show what
    # cancel does if it is ever handed one.
    put_record()
    before = snapshot()
    read = store.get
    monkeypatch.setattr(store, "get", lambda subscription_id: {**read(subscription_id), "vendor_id": ""})

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert snapshot() == before
    assert store_hook.calls == ["GetItem"]
    assert secret_reads == []
    assert [(line["event"], line["level"]) for line in logged()] == [("missing_vendor_id", "error")]


def test_secret_unreadable(cancel, vendor, delete_secret, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    delete_secret()

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert snapshot() == before
    assert [(line["event"], line["error_code"]) for line in logged()] == [
        ("secret_error", "ResourceNotFoundException")
    ]


def test_vendor_api_key_empty(cancel, vendor, put_secret, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    put_secret({"vendor_api_key": "", "webhook_signing_key": "signing-key-1"})

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert snapshot() == before
    assert [(line["event"], line["error_code"]) for line in logged()] == [("secret_error", "SecretKeyEmpty")]


def test_the_marker_write_fails(cancel, vendor, retry_queue, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    store_hook.fail("UpdateItem")

    assert cancel() == INTERNAL_ERROR
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert snapshot() == before
    assert [(line["event"], line["error_code"]) for line in logged()] == [("store_error", "InternalServerError")]


# --- the marker write finds the record changed since it was read


def test_record_deleted_between_the_read_and_the_marker_write(
    cancel, vendor, retry_queue, put_record, delete_record, snapshot, store_hook, logged
):
    put_record()
    store_hook.before("UpdateItem", delete_record)

    assert cancel() == NOT_FOUND
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert snapshot() is None
    assert [(line["event"], line["reason"]) for line in logged()] == [("not_found", "missing")]


def test_status_changed_between_the_read_and_the_marker_write(
    cancel, vendor, retry_queue, put_record, store_hook, logged
):
    put_record()
    store_hook.before("UpdateItem", lambda: put_record(status="suspended"))

    assert cancel() == error_response(409, "not_cancellable")
    assert vendor.calls == []
    assert retry_queue.calls == []
    assert [(line["event"], line["record_status"]) for line in logged()] == [("not_cancellable", "suspended")]


# --- failures after the marker: 202, never 500


def marker_kept(before):
    return {**before, "cancel_requested_at": number(NOW)}


def test_vendor_confirms_then_our_write_fails(cancel, vendor, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    store_hook.fail("UpdateItem", nth=2)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == marker_kept(before)
    assert [(line["event"], line["level"], line["error_code"]) for line in logged()] == [
        ("error_after_marker", "error", "InternalServerError")
    ]


def test_vendor_refuses_then_the_refusal_write_fails(cancel, vendor, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(REFUSED, 400)
    store_hook.fail("UpdateItem", nth=2)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == marker_kept(before)
    assert events(logged()) == ["vendor_refused", "error_after_marker"]


def test_vendor_key_invalid_then_the_marker_removal_fails(cancel, vendor, put_record, snapshot, store_hook, logged):
    put_record()
    before = snapshot()
    vendor.outcome = Outcome(KEY_INVALID, 403)
    store_hook.fail("UpdateItem", nth=2)

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == marker_kept(before)
    assert events(logged()) == ["vendor_key_invalid", "error_after_marker"]


def test_the_vendor_call_raises_an_unexpected_error(cancel, vendor, put_record, snapshot, logged):
    put_record()
    before = snapshot()
    vendor.error = RuntimeError("user-1 could not be cancelled")

    assert cancel() == PENDING
    assert len(vendor.calls) == 1
    assert snapshot() == marker_kept(before)
    lines = logged()
    assert [(line["event"], line["error_code"]) for line in lines] == [("error_after_marker", "RuntimeError")]
    assert "user-1" not in json.dumps(lines)


# --- the write after the vendor call finds the record changed


def test_vendor_confirms_but_the_record_is_no_longer_active_or_cancelled(
    cancel, vendor, put_record, store_hook, logged
):
    put_record()
    store_hook.before("UpdateItem", lambda: put_record(status="suspended"), nth=2)

    # The vendor has confirmed, so the answer is 200 whatever the write found.
    assert cancel() == CANCELLED
    assert [(line["event"], line["level"], line["record_status"]) for line in logged()] == [
        ("unexpected_status", "error", "suspended")
    ]


def test_vendor_confirms_but_the_record_is_gone(
    cancel, vendor, put_record, delete_record, snapshot, store_hook, logged
):
    put_record()
    store_hook.before("UpdateItem", delete_record, nth=2)

    assert cancel() == CANCELLED
    assert snapshot() is None
    assert [(line["event"], line["level"]) for line in logged()] == [("unexpected_status", "error")]


def test_vendor_refuses_but_a_later_request_has_replaced_the_marker(cancel, vendor, put_record, snapshot, store_hook):
    put_record()
    vendor.outcome = Outcome(REFUSED, 400)
    store_hook.before("UpdateItem", lambda: put_record(cancel_requested_at=NOW + 1), nth=2)

    # The refusal stands, but the other request's marker is not this request's to remove.
    assert cancel() == error_response(502, "vendor_rejected")
    after = snapshot()
    assert after["cancel_requested_at"] == number(NOW + 1)
    assert "cancel_refused_at" not in after
