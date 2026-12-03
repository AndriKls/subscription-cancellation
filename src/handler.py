"""The Lambda function's entry module."""

from cancellation import cancel, state, webhook

# Route key, as the HTTP API sends it, to the function that answers that route.
ROUTES = {
    "POST /subscriptions/{subscriptionId}/cancel": cancel.route,
    "GET /subscriptions/{subscriptionId}/cancellation": state.route,
    "POST /webhooks/billing/cancellation": webhook.route,
}
