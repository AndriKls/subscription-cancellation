"""The retry queue: cancel puts a subscription on it, and the retry reads it back.

A message names only the subscription. The wait before each attempt is a
setting of the queue itself (infra/modules/cancellation/sqs.tf), so it is
written in one place and a message is sent without a delay of its own.
"""

import json


class RetryQueueMissing(Exception):
    """The function has no queue URL, so no retry can be scheduled."""


def body(subscription_id):
    """Return the message body for one subscription."""
    return json.dumps({"subscription_id": subscription_id})


def parse(message_body):
    """Return the subscription ID a message body names, or raise ValueError."""
    value = json.loads(message_body)
    subscription_id = value.get("subscription_id") if isinstance(value, dict) else None
    if not isinstance(subscription_id, str) or not subscription_id:
        raise ValueError("the message names no subscription")
    return subscription_id


class RetryQueue:
    def __init__(self, client, queue_url):
        self._client = client
        self._queue_url = queue_url

    def send(self, subscription_id):
        if not self._queue_url:
            raise RetryQueueMissing()
        self._client.send_message(QueueUrl=self._queue_url, MessageBody=body(subscription_id))
