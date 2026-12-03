import json

import pytest
from conftest import DEFAULT_CLAIMS, NOW
from handler import ROUTES

from cancellation.api import dispatch, error_response, state_response

STATE = "GET /subscriptions/{subscriptionId}/cancellation"
NOT_FOUND = error_response(404, "not_found")


@pytest.fixture
def get_state(make_event, make_runtime):
    """Ask the state route about sub-1, through dispatch and the function's own route table."""

    def call(claims=DEFAULT_CLAIMS, cancellation_enabled=True):
        event = make_event(STATE, path_parameters={"subscriptionId": "sub-1"}, claims=claims)
        return dispatch(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled), ROUTES)

    return call


# One entry for each case of the state route's table that needs no failure of
# the store: the record to start from (None for no record), and the answer.
CASES = [
    pytest.param({}, state_response(200, "active"), id="active, no marker"),
    pytest.param(
        {"cancel_refused_at": NOW - 5},
        state_response(200, "active"),
        id="active, no marker, with cancel_refused_at set",
    ),
    pytest.param({"cancel_requested_at": NOW - 599}, state_response(200, "pending"), id="marker 599 s old"),
    pytest.param({"cancel_requested_at": NOW - 600}, state_response(200, "active"), id="marker 600 s old"),
    pytest.param({"status": "cancelled", "cancelled_at": NOW - 5}, state_response(200, "cancelled"), id="cancelled"),
    pytest.param(
        {"status": "cancelled", "cancelled_at": NOW - 5, "cancel_requested_at": NOW - 1},
        state_response(200, "cancelled"),
        id="cancelled with a fresh marker",
    ),
    pytest.param(None, NOT_FOUND, id="record missing"),
    pytest.param({"owner_user_id": "user-2"}, NOT_FOUND, id="owned by someone else"),
    pytest.param({"status": "suspended"}, error_response(409, "not_cancellable"), id="status is an unknown value"),
    pytest.param({"vendor_id": None}, state_response(200, "active"), id="active record without vendor_id"),
]


@pytest.mark.parametrize("record, expected", CASES)
def test_state(record, expected, get_state, put_record):
    if record is not None:
        put_record(**record)

    assert get_state() == expected


@pytest.mark.parametrize("record, expected", CASES)
def test_flag_off_answers_as_above(record, expected, get_state, put_record):
    if record is not None:
        put_record(**record)

    assert get_state(cancellation_enabled=False) == expected


def test_record_missing_and_owned_by_someone_else_are_answered_identically(get_state, put_record):
    missing = get_state()
    put_record(owner_user_id="user-2")
    someone_elses = get_state()

    # The whole answer is the same: status, headers and body.
    assert someone_elses == missing == NOT_FOUND


@pytest.mark.parametrize("claims", [{}, {"sub": ""}], ids=["no sub claim", "empty sub claim"])
@pytest.mark.parametrize("cancellation_enabled", [True, False], ids=["flag on", "flag off"])
def test_no_sub_claim(claims, cancellation_enabled, get_state, put_record, store_hook, logged):
    put_record()

    response = get_state(claims=claims, cancellation_enabled=cancellation_enabled)

    assert response == error_response(401, "unauthorized")
    assert store_hook.calls == []
    assert [(line["event"], line["subscription_id"]) for line in logged()] == [("unauthorized", "sub-1")]


@pytest.mark.parametrize("cancellation_enabled", [True, False], ids=["flag on", "flag off"])
def test_the_record_read_fails(cancellation_enabled, get_state, put_record, store_hook, logged):
    put_record()
    store_hook.fail("GetItem")

    response = get_state(cancellation_enabled=cancellation_enabled)

    assert response == error_response(500, "internal_error")
    assert [(line["event"], line["error_code"]) for line in logged()] == [("store_error", "InternalServerError")]


# --- what the route logs


def test_an_answered_state_logs_nothing(get_state, put_record, logged):
    put_record(cancel_requested_at=NOW - 10)

    assert get_state() == state_response(200, "pending")
    assert logged() == []


@pytest.mark.parametrize(
    "record, reason",
    [
        pytest.param(None, "missing", id="record missing"),
        pytest.param({"owner_user_id": "user-2"}, "not_owner", id="owned by someone else"),
    ],
)
def test_not_found_is_logged_with_its_reason(record, reason, get_state, put_record, logged):
    if record is not None:
        put_record(**record)

    get_state()

    lines = logged()
    assert [(line["event"], line["reason"], line["subscription_id"]) for line in lines] == [
        ("not_found", reason, "sub-1")
    ]
    # Neither the caller's nor the owner's user ID is logged.
    assert "user-1" not in json.dumps(lines)
    assert "user-2" not in json.dumps(lines)


def test_not_cancellable_is_logged_with_the_record_status(get_state, put_record, logged):
    put_record(status="suspended")

    get_state()

    assert [(line["event"], line["record_status"]) for line in logged()] == [("not_cancellable", "suspended")]
