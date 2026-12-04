import json

import pytest

from cancellation.log import Logger, error_code

NOW = 1_800_000_000


def make_logger():
    return Logger("req-1", clock=lambda: NOW + 0.9)


def test_each_call_writes_one_line_that_is_a_json_object(capsys):
    logger = make_logger()
    logger.info("outcome_unknown", subscription_id="sub-1")
    logger.info("unknown_vendor_id", vendor_id="ven-1")

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert out.endswith("\n")
    assert len(lines) == 2
    assert [type(json.loads(line)) for line in lines] == [dict, dict]


def test_a_line_always_has_event_request_id_level_and_time(capsys):
    make_logger().info("outcome_unknown")

    assert json.loads(capsys.readouterr().out) == {
        "event": "outcome_unknown",
        "request_id": "req-1",
        "level": "info",
        "time": NOW,
    }


def test_error_writes_the_error_level(capsys):
    make_logger().error("vendor_key_invalid", subscription_id="sub-1")

    assert json.loads(capsys.readouterr().out)["level"] == "error"


def test_every_named_field_can_be_logged(capsys):
    make_logger().error(
        "store_error",
        subscription_id="sub-1",
        vendor_id="ven-1",
        status_code=400,
        error_code="ProvisionedThroughputExceededException",
        reason="not_owner",
        record_status="suspended",
        receive_count=288,
    )

    assert json.loads(capsys.readouterr().out) == {
        "event": "store_error",
        "request_id": "req-1",
        "level": "error",
        "time": NOW,
        "subscription_id": "sub-1",
        "vendor_id": "ven-1",
        "status_code": 400,
        "error_code": "ProvisionedThroughputExceededException",
        "reason": "not_owner",
        "record_status": "suspended",
        "receive_count": 288,
    }


def test_a_field_that_is_not_given_or_is_none_is_left_out(capsys):
    make_logger().info("not_found", subscription_id="sub-1", vendor_id=None)

    line = json.loads(capsys.readouterr().out)
    assert "subscription_id" in line
    assert "vendor_id" not in line
    assert "status_code" not in line


@pytest.mark.parametrize("name", ["message", "error", "user_id", "body"])
def test_an_unknown_field_is_rejected_and_nothing_is_written(capsys, name):
    with pytest.raises(TypeError):
        make_logger().error("unexpected_error", **{name: "user-42 could not be read"})

    assert capsys.readouterr().out == ""


class WithAwsCode(Exception):
    response = {"Error": {"Code": "AccessDeniedException", "Message": "user-42 is not allowed"}}


class WithItsOwnCode(Exception):
    error_code = "ThrottlingException"


@pytest.mark.parametrize(
    "error, expected",
    [
        pytest.param(WithItsOwnCode("user-42 was throttled"), "ThrottlingException", id="code the error carries"),
        pytest.param(WithAwsCode("user-42 is not allowed"), "AccessDeniedException", id="AWS error code"),
        pytest.param(ValueError("user-42 could not be read"), "ValueError", id="exception class name"),
    ],
)
def test_error_code_never_uses_the_message(error, expected):
    assert error_code(error) == expected
