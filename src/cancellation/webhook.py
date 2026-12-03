"""The webhook route: the billing vendor confirms that a subscription is cancelled."""

import base64
import binascii
import hashlib
import hmac
import json

from cancellation.api import error_response, respond
from cancellation.secret import WEBHOOK_SIGNING_KEY


def _raw_body(event):
    """Return the body bytes as the vendor sent them, or None if they cannot be recovered."""
    body = event.get("body") or ""
    if not event.get("isBase64Encoded"):
        return body.encode("utf-8")
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None


def _signature_is_valid(event, raw_body, signing_key):
    given = event.get("headers", {}).get("x-signature")
    if raw_body is None or not isinstance(given, str):
        return False
    expected = hmac.new(signing_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    # Compared as bytes: compare_digest refuses a str with a non-ASCII character.
    # The comparison is exact, so a signature in upper-case hex does not match.
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("ascii"))


def _vendor_id(raw_body):
    """Return the body's vendorId, or None unless the body is a JSON object with a non-empty string there."""
    try:
        body = json.loads(raw_body)
    except ValueError:
        return None
    vendor_id = body.get("vendorId") if isinstance(body, dict) else None
    return vendor_id if isinstance(vendor_id, str) and vendor_id else None


def route(request):
    runtime = request.runtime

    # 1. The secret. If it cannot be read or the key is empty, the dispatcher
    #    answers 500, so that the vendor delivers again.
    signing_key = runtime.secret.key(WEBHOOK_SIGNING_KEY)

    # 2. The signature, before anything in the body is trusted or the store is touched.
    raw_body = _raw_body(request.event)
    if not _signature_is_valid(request.event, raw_body, signing_key):
        request.info("invalid_signature")
        return error_response(401, "invalid_signature")

    # 3. The body.
    vendor_id = _vendor_id(raw_body)
    if vendor_id is None:
        request.info("bad_request")
        return error_response(400, "bad_request")
    request.vendor_id = vendor_id

    # 4. The record. An unknown vendorId is acknowledged, because any other
    #    answer would only be delivered again.
    subscription_ids = runtime.store.find_by_vendor_id(vendor_id)
    if not subscription_ids:
        request.info("unknown_vendor_id")
        return respond(200, {"received": True})
    if len(subscription_ids) > 1:
        request.error("ambiguous_vendor_id")
        return error_response(500, "internal_error")
    request.subscription_id = subscription_ids[0]

    # 5. The write. A record that is already cancelled is the expected repeat.
    #    Any other record it could not change, or one that is gone, is logged
    #    and acknowledged: delivering again could not change it either.
    result = runtime.store.write_cancelled(request.subscription_id, request.now())
    if not result.written:
        status = result.record.get("status") if result.record else None
        if status != "cancelled":
            request.error("unexpected_status", record_status=status)
    return respond(200, {"received": True})
