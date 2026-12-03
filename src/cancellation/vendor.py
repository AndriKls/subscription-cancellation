"""Client for the billing vendor's cancel call.

One call of cancel() makes up to three attempts and ends in one outcome:
confirmed, refused, key invalid or unknown.
"""

import http.client
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

ATTEMPT_TIMEOUT_S = 5
MAX_ATTEMPTS = 3
# Upper limits of the random pause before the second and the third attempt.
PAUSE_CAPS_S = (0.5, 1.0)

CONFIRMED = "confirmed"
REFUSED = "refused"
KEY_INVALID = "key_invalid"
UNKNOWN = "unknown"
_TEMPORARY = "temporary"


@dataclass(frozen=True)
class Outcome:
    kind: str
    # Status of the last attempt, or None if it ended without an HTTP status.
    status_code: int | None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Makes urllib report a redirect as its status instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _classify(status_code):
    if status_code is None:
        return _TEMPORARY
    if 200 <= status_code <= 299:
        return CONFIRMED
    if status_code in (401, 403):
        return KEY_INVALID
    if status_code in (408, 429):
        return _TEMPORARY
    if 400 <= status_code <= 499:
        return REFUSED
    return _TEMPORARY


class VendorClient:
    def __init__(self, base_url, timeout=ATTEMPT_TIMEOUT_S, sleep=time.sleep, uniform=random.uniform):
        self.timeout = timeout
        self._base_url = base_url
        self._sleep = sleep
        self._uniform = uniform
        self._opener = urllib.request.build_opener(_NoRedirect)

    def cancel(self, vendor_id, api_key):
        segment = urllib.parse.quote(vendor_id, safe="")
        url = f"{self._base_url}/v1/subscriptions/{segment}/cancel"
        status_code = None
        for attempt in range(MAX_ATTEMPTS):
            if attempt:
                self._sleep(self._uniform(0, PAUSE_CAPS_S[attempt - 1]))
            status_code = self._attempt(url, api_key)
            kind = _classify(status_code)
            if kind == CONFIRMED:
                return Outcome(CONFIRMED, status_code)
            if kind != _TEMPORARY:
                # A refusal or an invalid key is final only on the first attempt.
                # After a temporary attempt the earlier call may still be running
                # at the vendor, so a later 4xx does not prove that it did nothing.
                return Outcome(kind if attempt == 0 else UNKNOWN, status_code)
        return Outcome(UNKNOWN, status_code)

    def _attempt(self, url, api_key):
        """Send one POST and return its status code, or None if there was none."""
        request = urllib.request.Request(url, method="POST", headers={"Authorization": f"Bearer {api_key}"})
        try:
            # The response body is never read: it is not needed and must not reach the logs.
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code
        except (OSError, http.client.HTTPException):
            # No HTTP status: a timeout, a connection error, a connection closed
            # before the status line, or a malformed status line.
            return None
