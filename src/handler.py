"""The Lambda function's entry module."""

import os
import time

import boto3
from botocore.config import Config

from cancellation import cancel, retry, state, webhook
from cancellation.api import Runtime, dispatch
from cancellation.retry_queue import RetryQueue
from cancellation.secret import Secret
from cancellation.store import Store
from cancellation.vendor import VendorClient

# Route key, as the HTTP API sends it, to the function that answers that route.
ROUTES = {
    "POST /subscriptions/{subscriptionId}/cancel": cancel.route,
    "GET /subscriptions/{subscriptionId}/cancellation": state.route,
    "POST /webhooks/billing/cancellation": webhook.route,
}

# Short timeouts and a single retry for every AWS call, so that a slow store,
# secret or queue leaves the function time to answer.
AWS_CONFIG = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 2})

_runtime = None


def build_runtime(environ):
    """Build the runtime from the function's environment variables."""
    return Runtime(
        # Any value other than "true" means off.
        cancellation_enabled=environ.get("CANCELLATION_ENABLED") == "true",
        store=Store(
            boto3.client("dynamodb", config=AWS_CONFIG),
            environ["TABLE_NAME"],
            environ["VENDOR_INDEX_NAME"],
        ),
        secret=Secret(boto3.client("secretsmanager", config=AWS_CONFIG), environ["SECRET_ID"]),
        vendor=VendorClient(environ["VENDOR_BASE_URL"]),
        # Read with get: without the queue URL, cancel logs that no retry was
        # scheduled and every route still answers.
        retry_queue=RetryQueue(boto3.client("sqs", config=AWS_CONFIG), environ.get("RETRY_QUEUE_URL")),
        clock=time.time,
    )


def _is_sqs_event(event):
    """Say whether Lambda delivers retry messages. SQS names itself on each record, not at the top."""
    records = event.get("Records")
    if not isinstance(records, list) or not records or not isinstance(records[0], dict):
        return False
    return records[0].get("eventSource") == "aws:sqs"


def handler(event, context):
    global _runtime
    if _runtime is None:
        # Built on the first request and kept for as long as the execution
        # environment lives. Later requests reuse the clients, and the secret
        # they read stays in memory for its 5 minutes.
        _runtime = build_runtime(os.environ)
    if _is_sqs_event(event):
        return retry.handle(event, context.aws_request_id, _runtime)
    return dispatch(event, context.aws_request_id, _runtime, ROUTES)
