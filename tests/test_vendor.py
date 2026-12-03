import socket

import pytest
from vendor_stub import CLOSE, GARBAGE, SLOW, VendorStub

from cancellation.vendor import CONFIRMED, KEY_INVALID, REFUSED, UNKNOWN, Outcome, VendorClient

PATH = "/v1/subscriptions/ven-1/cancel"
REDIRECT = (302, "/elsewhere")


class Pauses:
    """Stands in for random.uniform and time.sleep and records how they were called."""

    def __init__(self):
        self.limits = []
        self.sleeps = []

    def uniform(self, low, high):
        self.limits.append((low, high))
        return high / 2

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def cancel(steps, vendor_id="ven-1"):
    """Run one cancel call against a stub that follows the given script."""
    pauses = Pauses()
    # A short timeout only where the script has a slow answer to wait for.
    timeout = 0.1 if SLOW in steps else 2
    with VendorStub(*steps) as stub:
        client = VendorClient(stub.url, timeout=timeout, sleep=pauses.sleep, uniform=pauses.uniform)
        outcome = client.cancel(vendor_id, "key-1")
    return outcome, stub.requests, pauses


@pytest.mark.parametrize(
    "steps, expected, request_count",
    [
        pytest.param([200], Outcome(CONFIRMED, 200), 1, id="200"),
        pytest.param([500, 500, 200], Outcome(CONFIRMED, 200), 3, id="500, 500, 200"),
        pytest.param([503, 503, 503], Outcome(UNKNOWN, 503), 3, id="503 on every attempt"),
        pytest.param([SLOW, SLOW, SLOW], Outcome(UNKNOWN, None), 3, id="slower than the timeout on every attempt"),
        pytest.param([429, 200], Outcome(CONFIRMED, 200), 2, id="429, then 200"),
        pytest.param([408, 200], Outcome(CONFIRMED, 200), 2, id="408, then 200"),
        pytest.param(
            [CLOSE, 200],
            Outcome(CONFIRMED, 200),
            2,
            id="the connection is closed before a status line arrives, then 200",
        ),
        pytest.param([GARBAGE, 200], Outcome(CONFIRMED, 200), 2, id="a malformed status line, then 200"),
        pytest.param([400], Outcome(REFUSED, 400), 1, id="400"),
        pytest.param([401], Outcome(KEY_INVALID, 401), 1, id="401"),
        pytest.param([403], Outcome(KEY_INVALID, 403), 1, id="403"),
        pytest.param([SLOW, 400], Outcome(UNKNOWN, 400), 2, id="slower than the timeout, then 400"),
        pytest.param([503, 401], Outcome(UNKNOWN, 401), 2, id="503, then 401"),
        pytest.param(
            [REDIRECT, REDIRECT, REDIRECT],
            Outcome(UNKNOWN, 302),
            3,
            id="302 pointing at another path, on every attempt",
        ),
    ],
)
def test_outcome_and_requests(steps, expected, request_count):
    outcome, requests, _ = cancel(steps)

    assert outcome == expected
    assert len(requests) == request_count
    # Every request is the cancel call itself: a redirect target is never requested.
    assert [(r.method, r.path) for r in requests] == [("POST", PATH)] * request_count


def test_200_the_request_carries_the_bearer_key_and_no_body():
    _, requests, _ = cancel([200])

    assert requests[0].headers["authorization"] == "Bearer key-1"
    assert requests[0].body == b""
    assert requests[0].headers.get("content-length", "0") == "0"


def test_500_500_200_two_sleeps_at_most_half_a_second_and_at_most_one_second():
    _, _, pauses = cancel([500, 500, 200])

    assert pauses.limits == [(0, 0.5), (0, 1.0)]
    assert pauses.sleeps == [0.25, 0.5]


def test_503_on_every_attempt_no_sleep_after_the_last_attempt():
    _, requests, pauses = cancel([503, 503, 503])

    assert len(requests) == 3
    assert len(pauses.sleeps) == 2


def test_connection_refused_on_every_attempt():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # The probe is closed, so nothing listens on this port any more.
    pauses = Pauses()
    client = VendorClient(f"http://127.0.0.1:{port}", timeout=2, sleep=pauses.sleep, uniform=pauses.uniform)

    outcome = client.cancel("ven-1", "key-1")

    assert outcome == Outcome(UNKNOWN, None)
    assert len(pauses.sleeps) == 2


def test_a_vendor_id_containing_a_slash_a_question_mark_and_a_space():
    outcome, requests, _ = cancel([200], vendor_id="a/b?c d")

    assert outcome == Outcome(CONFIRMED, 200)
    assert [r.path for r in requests] == ["/v1/subscriptions/a%2Fb%3Fc%20d/cancel"]
