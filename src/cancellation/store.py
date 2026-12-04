"""The subscription store: reads and conditional writes on the existing DynamoDB table,
and what a record means for a caller."""

from dataclasses import dataclass

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError

from cancellation.log import error_code

# A marker younger than this blocks another vendor call. The retry interval
# (retry_interval_s in infra/modules/cancellation/sqs.tf) must stay above it.
RETRY_AFTER_S = 30

# Results of evaluate(). The first two are also the reasons logged with a 404.
MISSING = "missing"
NOT_OWNER = "not_owner"
CANCELLED = "cancelled"
NOT_CANCELLABLE = "not_cancellable"
ACTIVE = "active"

_deserializer = TypeDeserializer()


class StoreError(Exception):
    """A DynamoDB call failed.

    error_code is the AWS error code, or the exception class name when the
    call got no answer. It is the only detail that may be logged.
    """

    def __init__(self, error_code):
        super().__init__(error_code)
        self.error_code = error_code


def _plain(item):
    """Turn an item in DynamoDB's typed JSON into a plain dict."""
    return {name: _deserializer.deserialize(value) for name, value in item.items()}


def _typed(value):
    """Turn a time or a status into DynamoDB's typed JSON."""
    return {"N": str(value)} if isinstance(value, int) else {"S": value}


@dataclass(frozen=True)
class WriteResult:
    written: bool
    # When the condition failed: the record as it is now, or None if there is none.
    record: dict | None = None


def evaluate(record, sub):
    """Say what a record means for the caller whose user ID is sub.

    Ownership is judged before status, so that a caller learns nothing about
    someone else's subscription. An empty owner_user_id never matches.
    """
    if record is None:
        return MISSING
    owner = record.get("owner_user_id")
    if not owner or owner != sub:
        return NOT_OWNER
    status = record.get("status")
    if status == "cancelled":
        return CANCELLED
    if status == "active":
        return ACTIVE
    return NOT_CANCELLABLE


class Store:
    def __init__(self, client, table_name, vendor_index_name):
        self._client = client
        self._table_name = table_name
        self._vendor_index_name = vendor_index_name

    def get(self, subscription_id):
        """Return the record as a plain dict, or None if there is none."""
        response = self._call(
            self._client.get_item,
            TableName=self._table_name,
            Key={"subscription_id": {"S": subscription_id}},
            ConsistentRead=True,
        )
        item = response.get("Item")
        return None if item is None else _plain(item)

    def find_by_vendor_id(self, vendor_id):
        """Return the subscription IDs that have this vendor_id: none, one or two.

        Two means the vendor_id is ambiguous, and the query stops there. The
        index is eventually consistent.
        """
        response = self._call(
            self._client.query,
            TableName=self._table_name,
            IndexName=self._vendor_index_name,
            KeyConditionExpression="vendor_id = :vendor_id",
            ExpressionAttributeValues={":vendor_id": {"S": vendor_id}},
            ProjectionExpression="subscription_id",
            Limit=2,
        )
        return [item["subscription_id"]["S"] for item in response["Items"]]

    # Every write below requires status to be active, so none of them can
    # create a record or change a cancelled one. `now` is the current time in
    # whole epoch seconds; `marker` is the marker value the same request wrote.

    def write_marker(self, subscription_id, now):
        """Write the marker, unless one younger than RETRY_AFTER_S is there."""
        return self._update(
            subscription_id,
            update="SET cancel_requested_at = :now",
            condition="#s = :active AND (attribute_not_exists(cancel_requested_at) OR cancel_requested_at <= :cutoff)",
            values={":now": now, ":active": "active", ":cutoff": now - RETRY_AFTER_S},
        )

    def refresh_marker(self, subscription_id, now):
        """Write a new marker over one at least RETRY_AFTER_S old. Used by the retry.

        Unlike write_marker it needs a marker to be there: a refusal or an
        invalid key removes it, and the retry must not bring it back. A
        comparison with a missing attribute is false, so the condition fails then.
        """
        return self._update(
            subscription_id,
            update="SET cancel_requested_at = :now",
            condition="#s = :active AND cancel_requested_at <= :cutoff",
            values={":now": now, ":active": "active", ":cutoff": now - RETRY_AFTER_S},
        )

    def write_cancelled(self, subscription_id, now):
        return self._update(
            subscription_id,
            update="SET #s = :cancelled, cancelled_at = :now",
            condition="#s = :active",
            values={":cancelled": "cancelled", ":now": now, ":active": "active"},
        )

    def write_refusal(self, subscription_id, now, marker):
        """Record a refusal and remove the marker this request wrote."""
        return self._update(
            subscription_id,
            update="SET cancel_refused_at = :now REMOVE cancel_requested_at",
            condition="#s = :active AND cancel_requested_at = :mine",
            values={":now": now, ":active": "active", ":mine": marker},
        )

    def remove_marker(self, subscription_id, marker):
        """Remove the marker this request wrote. Used only after an invalid key."""
        return self._update(
            subscription_id,
            update="REMOVE cancel_requested_at",
            condition="#s = :active AND cancel_requested_at = :mine",
            values={":active": "active", ":mine": marker},
        )

    def _update(self, subscription_id, update, condition, values):
        try:
            self._client.update_item(
                TableName=self._table_name,
                Key={"subscription_id": {"S": subscription_id}},
                UpdateExpression=update,
                ConditionExpression=condition,
                # status is a reserved word in DynamoDB expressions.
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={name: _typed(value) for name, value in values.items()},
                # A failed condition then returns the record in the error, without a second read.
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except (ClientError, BotoCoreError) as error:
            code = error_code(error)
            if code != "ConditionalCheckFailedException":
                raise StoreError(code) from error
            item = error.response.get("Item")
            return WriteResult(written=False, record=None if item is None else _plain(item))
        return WriteResult(written=True)

    def _call(self, operation, **params):
        try:
            return operation(**params)
        except (ClientError, BotoCoreError) as error:
            raise StoreError(error_code(error)) from error
