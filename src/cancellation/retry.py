"""The retry: one SQS message per cancellation, tried again until its outcome is known.

The queue makes each message visible 5 minutes after it was sent, and again 5
minutes after each attempt that reports it as failed. After 288 receives it
moves the message to the dead-letter queue.

An attempt goes on only while the cancellation is unresolved: the record is
active and its marker is there. A confirmation sets the record cancelled, and
a refusal or an invalid key removes the marker, so any of them ends the attempts.
"""

from cancellation import retry_queue
from cancellation.api import Request
from cancellation.log import error_code
from cancellation.secret import VENDOR_API_KEY
from cancellation.settle import UNKNOWN, settle


def handle(event, request_id, runtime):
    """Try each message once and name the ones to try again, in Lambda's partial batch response."""
    failures = []
    for message in event["Records"]:
        if not _handle_one(message, request_id, runtime):
            failures.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failures}


def _handle_one(message, request_id, runtime):
    """Return True when the message is done with, and False to try it again."""
    request = Request(message, request_id, runtime)
    request.receive_count = _receive_count(message)
    try:
        request.subscription_id = retry_queue.parse(message["body"])
        return _attempt(request)
    except Exception as error:
        # A malformed message lands here too, and reaches the dead-letter queue in the end.
        request.error("retry_failed", error_code=error_code(error))
        return False


def _receive_count(message):
    try:
        return int(message["attributes"]["ApproximateReceiveCount"])
    except (KeyError, TypeError, ValueError):
        return None


def _unresolved(record):
    return record is not None and record.get("status") == "active" and "cancel_requested_at" in record


def _attempt(request):
    runtime = request.runtime

    # Switching the flag off stops these vendor calls too. The message comes
    # back after the queue's interval, and the attempts go on once it is on.
    if not runtime.cancellation_enabled:
        request.info("retry_paused")
        return False

    record = runtime.store.get(request.subscription_id)
    if not _unresolved(record):
        return True
    vendor_id = record.get("vendor_id")
    if not isinstance(vendor_id, str) or not vendor_id:
        # A failure of ours, like any other: tried again, and kept in the
        # dead-letter queue in the end if nobody repairs the record.
        request.error("missing_vendor_id")
        return False

    # A fresh marker before anything else can fail, so that the record keeps
    # reading pending between attempts.
    marker = request.now()
    refreshed = runtime.store.refresh_marker(request.subscription_id, marker)
    if not refreshed.written:
        # Settled since the read, or another request wrote a marker under
        # RETRY_AFTER_S ago and is calling the vendor now.
        return not _unresolved(refreshed.record)

    api_key = runtime.secret.key(VENDOR_API_KEY)
    return settle(request, vendor_id, api_key, marker) != UNKNOWN
