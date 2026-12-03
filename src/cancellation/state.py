"""The state route, which the frontend polls: is the subscription active, pending or cancelled."""

from cancellation import store
from cancellation.api import caller_sub, error_response, path_parameter, state_response

# For this long after a cancel request wrote its marker, the subscription reads as pending.
PENDING_TTL_S = 600


def derived_state(record, now):
    """Return the state a user sees for their own record.

    cancelled is terminal, whatever the marker says. An active record is
    pending while its marker is younger than PENDING_TTL_S, and active otherwise.
    """
    if record.get("status") == "cancelled":
        return "cancelled"
    marker = record.get("cancel_requested_at")
    if marker is not None and now - marker < PENDING_TTL_S:
        return "pending"
    return "active"


def route(request):
    request.subscription_id = path_parameter(request.event, "subscriptionId")
    sub = caller_sub(request.event)
    if sub is None:
        request.info("unauthorized")
        return error_response(401, "unauthorized")

    record = request.runtime.store.get(request.subscription_id)
    verdict = store.evaluate(record, sub)
    if verdict in (store.MISSING, store.NOT_OWNER):
        # The same answer for both, so that a caller cannot learn whether
        # someone else's subscription exists. Only the log tells them apart.
        request.info("not_found", reason=verdict)
        return error_response(404, "not_found")
    if verdict == store.NOT_CANCELLABLE:
        request.info("not_cancellable", record_status=record.get("status"))
        return error_response(409, "not_cancellable")

    # The feature flag does not gate this route, and a record without a
    # vendor_id is not an error here: the route only reads.
    return state_response(200, derived_state(record, request.now()))
