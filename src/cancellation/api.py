"""What every route shares: the response shape, the runtime, the request and dispatch."""

import json
from collections.abc import Callable
from dataclasses import dataclass

from cancellation.log import Logger, error_code
from cancellation.retry_queue import RetryQueue
from cancellation.secret import Secret, SecretError
from cancellation.store import MISSING, NOT_CANCELLABLE, NOT_OWNER, Store, StoreError
from cancellation.vendor import VendorClient


@dataclass(frozen=True)
class Runtime:
    """What lives as long as the execution environment.

    It is built once, on the first request, and reused by every later request
    in the same environment. That reuse is what makes the secret's cache work.
    """

    cancellation_enabled: bool
    store: Store
    secret: Secret
    vendor: VendorClient
    retry_queue: RetryQueue
    clock: Callable[[], float]


class Request:
    """One request: its event, the runtime, and the identifiers known so far.

    A route sets subscription_id, and the webhook sets vendor_id once the
    signature has been checked. A retry attempt sets receive_count, the number
    of times the queue has delivered its message. Every line logged after that
    carries them.
    """

    def __init__(self, event, request_id, runtime):
        self.event = event
        self.runtime = runtime
        self.subscription_id = None
        self.vendor_id = None
        self.receive_count = None
        self._logger = Logger(request_id, runtime.clock)

    def now(self):
        """Return the current time in whole epoch seconds.

        Every time on the record is in that unit, and the store returns those
        as Decimal, which cannot be mixed with the float the clock returns.
        """
        return int(self.runtime.clock())

    def info(self, event, **fields):
        self._logger.info(event, **self._known(), **fields)

    def error(self, event, **fields):
        self._logger.error(event, **self._known(), **fields)

    def _known(self):
        return {
            "subscription_id": self.subscription_id,
            "vendor_id": self.vendor_id,
            "receive_count": self.receive_count,
        }


def respond(status_code, body):
    """Build the function's answer in the shape the HTTP API expects."""
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body),
    }


def state_response(status_code, state):
    return respond(status_code, {"state": state})


def error_response(status_code, code):
    return respond(status_code, {"error": code})


def caller_sub(event):
    """Return the caller's user ID from the token the gateway verified, or None."""
    try:
        sub = event["requestContext"]["authorizer"]["jwt"]["claims"]["sub"]
    except (KeyError, TypeError):
        return None
    return sub if isinstance(sub, str) and sub else None


def path_parameter(event, name):
    return event["pathParameters"][name]


def unauthorized(request):
    """Log and build the answer for a token without a usable sub."""
    request.info("unauthorized")
    return error_response(401, "unauthorized")


def refusal_for_record(request, verdict, record):
    """Log and build the answer when the caller may not act on the record; otherwise return None.

    verdict is what store.evaluate() said about the record. A missing record
    and someone else's get the same answer, so that a caller cannot learn
    whether another user's subscription exists. Only the log tells them apart.
    """
    if verdict in (MISSING, NOT_OWNER):
        request.info("not_found", reason=verdict)
        return error_response(404, "not_found")
    if verdict == NOT_CANCELLABLE:
        request.info("not_cancellable", record_status=record.get("status"))
        return error_response(409, "not_cancellable")
    return None


def dispatch(event, request_id, runtime, routes):
    """Run the route the event names and turn any failure it lets through into a 500.

    routes maps a route key, such as "GET /subscriptions/{subscriptionId}/cancellation",
    to a function that takes a Request and returns a response. A route answers
    its own expected cases; what reaches this function is a failure of ours.
    """
    request = Request(event, request_id, runtime)
    route = routes.get(event.get("routeKey"))
    if route is None:
        request.info("not_found", reason="no_route")
        return error_response(404, "not_found")
    try:
        return route(request)
    except StoreError as error:
        request.error("store_error", error_code=error.error_code)
    except SecretError as error:
        request.error("secret_error", error_code=error.error_code)
    except Exception as error:
        request.error("unexpected_error", error_code=error_code(error))
    return error_response(500, "internal_error")
