"""JSON logging: one object per line on stdout, which Lambda sends to CloudWatch Logs."""

import json
import sys
import time

# The only fields a line may carry besides event, request_id, level and time.
FIELDS = ("subscription_id", "vendor_id", "status_code", "error_code", "reason", "record_status", "receive_count")


def error_code(error):
    """Return the only detail of an exception that may be logged.

    That is the code a store or secret error already carries, the AWS error
    code of a botocore error, and the exception class name otherwise. The
    message is never used.
    """
    carried = getattr(error, "error_code", None)
    if isinstance(carried, str) and carried:
        return carried
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return code
    return type(error).__name__


class Logger:
    """Writes the log lines of one request.

    A line has an event name and named fields, never free text. An exception
    message can contain a user ID or a key, so there is no field to put one in.
    """

    def __init__(self, request_id, clock=time.time):
        self._request_id = request_id
        self._clock = clock

    def info(self, event, **fields):
        self._write("info", event, fields)

    def error(self, event, **fields):
        self._write("error", event, fields)

    def _write(self, level, event, fields):
        unknown = sorted(set(fields) - set(FIELDS))
        if unknown:
            raise TypeError(f"unknown log field: {', '.join(unknown)}")
        line = {
            "event": event,
            "request_id": self._request_id,
            "level": level,
            "time": int(self._clock()),
        }
        for name in FIELDS:
            if fields.get(name) is not None:
                line[name] = fields[name]
        sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
