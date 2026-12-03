#!/usr/bin/env bash
# Wiring check after a deploy. Why these two requests: see the comment at the "Wiring check" step of apply-dev in
# .github/workflows/subscription-cancellation.yml, and ARCHITECTURE.md, section 7, "Pipeline".
set -euo pipefail

: "${API_BASE_URL:?API_BASE_URL must be set to the base URL of the API}"
base="${API_BASE_URL%/}"
body="$(mktemp)"
trap 'rm -f "$body"' EXIT

# Send one request, once. Prints the status code and leaves the response body in $body.
# Arguments: the method, the path, then any further curl options.
request() {
  curl --silent --show-error --max-time 30 --output "$body" --write-out '%{http_code}' --request "$1" "${@:3}" "$base$2"
}

# Compare the response body with the expected JSON as parsed values, not as text.
body_is() {
  jq --exit-status --argjson expected "$1" '. == $expected' "$body" > /dev/null 2>&1
}

fail() {
  echo "FAILED: $1" >&2
  echo "  status: $status" >&2
  echo "  body:   $(head -c 300 "$body")" >&2
  exit 1
}

status="$(request GET /subscriptions/check/cancellation)"
if [[ "$status" == 401 ]] && body_is '{"message": "Unauthorized"}'; then
  echo "state route without a token: 401 from the gateway itself."
  echo "  proves: the route exists and the JWT authorizer is attached."
else
  fail "the state route without a token did not get the gateway's own 401"
fi

# An empty body, sent explicitly, so that the POST carries a content length.
status="$(request POST /webhooks/billing/cancellation --data '')"
if [[ "$status" == 401 ]] && body_is '{"error": "invalid_signature"}'; then
  echo "webhook without a signature: 401 invalid_signature from the function."
  echo "  proves: the request reaches the function, the API may invoke it,"
  echo "          and the function reads the secret and uses its key."
elif [[ "$status" == 500 ]] && body_is '{"error": "internal_error"}'; then
  echo "webhook without a signature: 500 internal_error from the function."
  echo "  proves: the request reaches the function and the API may invoke it."
  echo "  not proven: secret access. The secret has no values yet or cannot be read."
else
  fail "the webhook without a signature did not get the function's own 401 or 500"
fi
