"""The function's secret: one Secrets Manager secret holding a JSON object with two keys."""

import json
import time

from botocore.exceptions import BotoCoreError, ClientError

from cancellation.log import error_code

# Keep the secret in memory for 5 minutes, so that a warm execution
# environment does not call Secrets Manager on every request. AWS describes
# the same pattern for its own caching tools, which "maintain local caches of
# secrets, eliminating the need for your function to call Secrets Manager for
# every invocation"; its Lambda extension also defaults to 300 seconds. This
# cache does the same in-process, without the extension.
# https://docs.aws.amazon.com/lambda/latest/dg/with-secrets-manager.html
SECRET_TTL_S = 300

VENDOR_API_KEY = "vendor_api_key"
WEBHOOK_SIGNING_KEY = "webhook_signing_key"


class SecretError(Exception):
    """The secret, or the key asked for, cannot be used.

    error_code is the AWS error code or an exception class name. It is the
    only detail that may be logged; no part of the secret is kept here.
    """

    def __init__(self, code=None):
        self.error_code = code or type(self).__name__
        super().__init__(self.error_code)


class SecretNotJsonObject(SecretError):
    """The secret's value is not a JSON object."""


class SecretKeyEmpty(SecretError):
    """The key is missing, not a string or empty."""


class Secret:
    def __init__(self, client, secret_id, clock=time.time):
        self._client = client
        self._secret_id = secret_id
        self._clock = clock
        self._value = None
        self._read_at = None

    def key(self, name):
        """Return the value of one key. A route asks only for the key it needs."""
        value = self._read().get(name)
        if not isinstance(value, str) or not value:
            raise SecretKeyEmpty()
        return value

    def _read(self):
        now = self._clock()
        if self._value is not None and now - self._read_at < SECRET_TTL_S:
            return self._value
        # Only a successful read is kept. A failed one is not remembered, and a
        # value past its 5 minutes is not used again, so a failed refresh is an error.
        try:
            response = self._client.get_secret_value(SecretId=self._secret_id)
        except (ClientError, BotoCoreError) as error:
            raise SecretError(error_code(error)) from error
        try:
            value = json.loads(response.get("SecretString"))
        except (TypeError, ValueError):
            # The parse error carries the text it failed to parse. Nothing is
            # raised from inside this block, because an exception raised here
            # would keep that error as its context, even with "from None".
            value = None
        if not isinstance(value, dict):
            raise SecretNotJsonObject()
        self._value = value
        self._read_at = now
        return value
