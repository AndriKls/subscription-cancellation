"""The Lambda function's entry module."""

from cancellation import state, webhook

# Route key, as the HTTP API sends it, to the function that answers that route.
ROUTES = {
    "GET /subscriptions/{subscriptionId}/cancellation": state.route,
    "POST /webhooks/billing/cancellation": webhook.route,
}
