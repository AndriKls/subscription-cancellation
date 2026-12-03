"""The cancel route: a user cancels their own subscription."""

from cancellation import store, vendor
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


def _is_cancelled_now(result):
    """Say whether a write failed its condition because the record is cancelled."""
    return not result.written and result.record is not None and result.record.get("status") == "cancelled"


def route(request):
    runtime = request.runtime
    subscription_id = request.subscription_id = path_parameter(request.event, "subscriptionId")

    # 1. The feature flag. It gates only this route, and the store is not touched.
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

    # 5. The marker. If its condition fails, the vendor is not called and the
    #    record the write returned is judged as in step 3.
    marker = request.now()
    marked = runtime.store.write_marker(subscription_id, marker)
    if not marked.written:
        verdict = store.evaluate(marked.record, sub)
        refusal = refusal_for_record(request, verdict, marked.record)
        if refusal is not None:
            return refusal
        if verdict == store.CANCELLED:
            return state_response(200, "cancelled")
        # Still active, so a marker younger than RETRY_AFTER_S is there.
        return state_response(202, "pending")

    # 6. The vendor call and the write that records its outcome.
    # 7. From here on any failure is answered 202 and not 500: the marker is
    #    written and the vendor may already have cancelled.
    try:
        outcome = runtime.vendor.cancel(vendor_id, api_key)

        if outcome.kind == vendor.CONFIRMED:
            result = runtime.store.write_cancelled(subscription_id, request.now())
            if not result.written and not _is_cancelled_now(result):
                # The vendor has confirmed, but the record could not be set to cancelled.
                status = result.record.get("status") if result.record else None
                request.error("unexpected_status", record_status=status)
            return state_response(200, "cancelled")

        if outcome.kind == vendor.REFUSED:
            request.info("vendor_refused", status_code=outcome.status_code)
            result = runtime.store.write_refusal(subscription_id, request.now(), marker)
            if _is_cancelled_now(result):
                return state_response(200, "cancelled")
            return error_response(502, "vendor_rejected")

        if outcome.kind == vendor.KEY_INVALID:
            # The failure is ours and says nothing about the subscription, so
            # the marker goes and no refusal is recorded.
            request.error("vendor_key_invalid", status_code=outcome.status_code)
            result = runtime.store.remove_marker(subscription_id, marker)
            if _is_cancelled_now(result):
                return state_response(200, "cancelled")
            return error_response(500, "internal_error")

        # Unknown: nothing more is written. The marker stays, and the record
        # reads pending until the webhook cancels it, a later request settles
        # it or the marker expires.
        request.info("outcome_unknown", status_code=outcome.status_code)
        return state_response(202, "pending")
    except Exception as error:
        request.error("error_after_marker", error_code=error_code(error))
        return state_response(202, "pending")
