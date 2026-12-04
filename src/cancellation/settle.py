"""What follows the marker: the vendor call and the write that records its outcome.

The cancel route and the retry both run it. It returns one of four results and
lets any exception through, so that each caller decides what a failure means.
"""

from cancellation import vendor

CANCELLED = "cancelled"
REFUSED = "refused"
KEY_INVALID = "key_invalid"
UNKNOWN = "unknown"


def _is_cancelled_now(result):
    """Say whether a write failed its condition because the record is cancelled."""
    return not result.written and result.record is not None and result.record.get("status") == "cancelled"


def settle(request, vendor_id, api_key, marker):
    """Call the vendor for request.subscription_id and record what it answered.

    marker is the marker value this request wrote. A refusal or an invalid key
    removes only that marker, never one a later request wrote.
    """
    runtime = request.runtime
    subscription_id = request.subscription_id
    outcome = runtime.vendor.cancel(vendor_id, api_key)

    if outcome.kind == vendor.CONFIRMED:
        result = runtime.store.write_cancelled(subscription_id, request.now())
        if not result.written and not _is_cancelled_now(result):
            # The vendor has confirmed, but the record could not be set to cancelled.
            status = result.record.get("status") if result.record else None
            request.error("unexpected_status", record_status=status)
        return CANCELLED

    if outcome.kind == vendor.REFUSED:
        request.info("vendor_refused", status_code=outcome.status_code)
        result = runtime.store.write_refusal(subscription_id, request.now(), marker)
        return CANCELLED if _is_cancelled_now(result) else REFUSED

    if outcome.kind == vendor.KEY_INVALID:
        # The failure is ours and says nothing about the subscription, so
        # the marker goes and no refusal is recorded.
        request.error("vendor_key_invalid", status_code=outcome.status_code)
        result = runtime.store.remove_marker(subscription_id, marker)
        return CANCELLED if _is_cancelled_now(result) else KEY_INVALID

    # Unknown: nothing more is written. The marker stays, the record reads
    # pending, and the retry tries again.
    request.info("outcome_unknown", status_code=outcome.status_code)
    return UNKNOWN
