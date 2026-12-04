"""The cancel route: a user cancels their own subscription."""

from cancellation import settle, store
from cancellation.api import (
    caller_sub,
    error_response,
    path_parameter,
    refusal_for_record,
    state_response,
    unauthorized,
)
from cancellation.log import error_code
from cancellation.secret import VENDOR_API_KEY


def _schedule_retry(request):
    """Put the subscription on the retry queue. A failure is logged and the request goes on."""
    try:
        request.runtime.retry_queue.send(request.subscription_id)
    except Exception as error:
        request.error("retry_not_scheduled", error_code=error_code(error))


def route(request):
    runtime = request.runtime
    subscription_id = request.subscription_id = path_parameter(request.event, "subscriptionId")

    # 1. The feature flag, which the retry also checks. The store is not touched.
    if not runtime.cancellation_enabled:
        request.info("feature_disabled")
        return error_response(403, "feature_disabled")

    # 2. The caller.
    sub = caller_sub(request.event)
    if sub is None:
        return unauthorized(request)

    # 3. The record. A read error goes to the dispatcher, which answers 500.
    record = runtime.store.get(subscription_id)
    verdict = store.evaluate(record, sub)
    refusal = refusal_for_record(request, verdict, record)
    if refusal is not None:
        return refusal
    if verdict == store.CANCELLED:
        return state_response(200, "cancelled")

    # 4. What the vendor call needs. Both are checked before the marker, so
    #    that a failure of ours here leaves the record untouched.
    vendor_id = record.get("vendor_id")
    if not isinstance(vendor_id, str) or not vendor_id:
        request.error("missing_vendor_id")
        return error_response(500, "internal_error")
    api_key = runtime.secret.key(VENDOR_API_KEY)

    # 5. The marker, and the retry message. If the marker's condition fails,
    #    the vendor is not called and the record the write returned is judged
    #    as in step 3. Whenever the request leaves the record active with a
    #    marker on it, it puts the subscription on the retry queue, before any
    #    vendor call, so that the retry is there even if this request is cut off.
    marker = request.now()
    marked = runtime.store.write_marker(subscription_id, marker)
    if not marked.written:
        verdict = store.evaluate(marked.record, sub)
        refusal = refusal_for_record(request, verdict, marked.record)
        if refusal is not None:
            return refusal
        if verdict == store.CANCELLED:
            return state_response(200, "cancelled")
        # Still active, so a marker younger than RETRY_AFTER_S is there. It may
        # be this request's own, if the write was applied and its reply was
        # lost, in which case nothing else would call the vendor.
        _schedule_retry(request)
        return state_response(202, "pending")
    _schedule_retry(request)

    # 6. The vendor call and the write that records its outcome.
    # 7. From here on any failure is answered 202 and not 500: the marker is
    #    written and the vendor may already have cancelled.
    try:
        result = settle.settle(request, vendor_id, api_key, marker)
    except Exception as error:
        request.error("error_after_marker", error_code=error_code(error))
        return state_response(202, "pending")

    if result == settle.CANCELLED:
        return state_response(200, "cancelled")
    if result == settle.REFUSED:
        return error_response(502, "vendor_rejected")
    if result == settle.KEY_INVALID:
        return error_response(500, "internal_error")
    # Unknown: the record reads pending until the webhook or the retry settles it.
    return state_response(202, "pending")
