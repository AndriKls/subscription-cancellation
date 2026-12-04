"""The state route, which the frontend polls: is the subscription active, pending or cancelled."""

from cancellation import store
from cancellation.api import caller_sub, path_parameter, refusal_for_record, state_response, unauthorized

# For this long after a cancel request or a retry attempt wrote its marker, the
# subscription reads as pending. It must stay above the retry interval
# (retry_interval_s in infra/modules/cancellation/sqs.tf), so that pending holds
# between attempts.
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
        return unauthorized(request)

    record = request.runtime.store.get(request.subscription_id)
    refusal = refusal_for_record(request, store.evaluate(record, sub), record)
    if refusal is not None:
        return refusal

    # The feature flag does not gate this route, and a record without a
    # vendor_id is not an error here: the route only reads.
    return state_response(200, derived_state(record, request.now()))
