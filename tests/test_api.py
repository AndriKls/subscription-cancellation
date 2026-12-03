import json
from decimal import Decimal

import pytest

from cancellation.api import (
    Request,
    caller_sub,
    dispatch,
    error_response,
    path_parameter,
    state_response,
)
from cancellation.secret import SecretKeyEmpty
from cancellation.store import StoreError

TRIAL = "GET /trial/{subscriptionId}"

# --- the response shape


def test_a_state_response_is_json_with_its_content_type():
    response = state_response(202, "pending")

    assert response == {
        "statusCode": 202,
        "headers": {"content-type": "application/json"},
        "body": '{"state": "pending"}',
    }
    assert json.loads(response["body"]) == {"state": "pending"}


def test_an_error_response_carries_the_error_code():
    response = error_response(404, "not_found")

    assert response["statusCode"] == 404
    assert response["headers"] == {"content-type": "application/json"}
    assert json.loads(response["body"]) == {"error": "not_found"}


# --- reading the caller and the path


def test_caller_sub_reads_the_sub_claim(make_event):
    assert caller_sub(make_event(TRIAL, claims={"sub": "user-1"})) == "user-1"


@pytest.mark.parametrize(
    "claims",
    [None, {}, {"sub": ""}, {"sub": None}, {"sub": 42}],
    ids=["no authorizer", "no sub claim", "empty sub", "null sub", "sub is not a string"],
)
def test_caller_sub_is_none_when_the_token_has_no_usable_sub(make_event, claims):
    assert caller_sub(make_event(TRIAL, claims=claims)) is None


def test_path_parameter_reads_the_named_parameter(make_event):
    event = make_event(TRIAL, path_parameters={"subscriptionId": "sub-1"})

    assert path_parameter(event, "subscriptionId") == "sub-1"


# --- dispatch


def run(make_event, make_runtime, route, route_key=TRIAL, **event_arguments):
    event = make_event(route_key, path_parameters={"subscriptionId": "sub-1"}, **event_arguments)
    return dispatch(event, "req-1", make_runtime(), {TRIAL: route})


def test_dispatch_runs_the_route_the_event_names_and_returns_its_answer(make_event, make_runtime):
    seen = []

    def route(request):
        seen.append(request)
        return state_response(200, "active")

    response = run(make_event, make_runtime, route)

    assert response == state_response(200, "active")
    assert len(seen) == 1
    assert isinstance(seen[0], Request)
    assert seen[0].event["routeKey"] == TRIAL
    assert seen[0].runtime.cancellation_enabled is True


def test_dispatch_does_not_check_the_caller(make_event, make_runtime):
    # Each user route reads sub itself, so that cancel can answer 403 for the flag first.
    response = run(make_event, make_runtime, lambda request: state_response(200, "active"), claims=None)

    assert response["statusCode"] == 200


def test_a_request_that_succeeds_logs_nothing(make_event, make_runtime, logged):
    run(make_event, make_runtime, lambda request: state_response(200, "active"))

    assert logged() == []


def test_an_unknown_route_key_is_answered_404_and_logged(make_event, make_runtime, logged):
    response = run(make_event, make_runtime, lambda request: None, route_key="GET /elsewhere")

    assert response == error_response(404, "not_found")
    assert [(line["event"], line["reason"], line["request_id"]) for line in logged()] == [
        ("not_found", "no_route", "req-1")
    ]


def failing_route(error):
    def route(request):
        request.subscription_id = "sub-1"
        raise error

    return route


@pytest.mark.parametrize(
    "error, event, code",
    [
        pytest.param(StoreError("ThrottlingException"), "store_error", "ThrottlingException", id="store error"),
        pytest.param(SecretKeyEmpty(), "secret_error", "SecretKeyEmpty", id="secret error"),
        pytest.param(ValueError("user-42 failed"), "unexpected_error", "ValueError", id="any other error"),
    ],
)
def test_a_failure_in_a_route_is_answered_500_and_logged_with_its_error_code(
    error, event, code, make_event, make_runtime, logged, capsys
):
    response = run(make_event, make_runtime, failing_route(error))

    assert response == error_response(500, "internal_error")
    lines = logged()
    assert lines == [
        {
            "event": event,
            "request_id": "req-1",
            "level": "error",
            "time": 1_800_000_000,
            "subscription_id": "sub-1",
            "error_code": code,
        }
    ]
    # The message of the error is never logged.
    assert "user-42" not in json.dumps(lines)


def test_request_now_is_the_clock_in_whole_seconds(make_event, make_runtime, clock):
    request = Request(make_event(TRIAL), "req-1", make_runtime())
    assert isinstance(clock(), float) and clock() != int(clock())

    now = request.now()

    assert type(now) is int
    assert now == 1_800_000_000
    # A time read from the store is a Decimal; whole seconds can be compared with it.
    assert now - Decimal(1_799_999_990) == 10


def test_lines_logged_through_the_request_carry_the_identifiers_known_so_far(make_event, make_runtime, logged):
    def route(request):
        request.info("bad_request")
        request.subscription_id = "sub-1"
        request.info("not_found", reason="missing")
        request.vendor_id = "ven-1"
        request.error("unexpected_status", record_status="suspended")
        return state_response(200, "active")

    run(make_event, make_runtime, route)

    lines = logged()
    assert [(line["event"], line.get("subscription_id"), line.get("vendor_id")) for line in lines] == [
        ("bad_request", None, None),
        ("not_found", "sub-1", None),
        ("unexpected_status", "sub-1", "ven-1"),
    ]
    assert [line["level"] for line in lines] == ["info", "info", "error"]
