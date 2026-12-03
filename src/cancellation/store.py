"""The subscription store: reads of the existing DynamoDB table, and what a record means for a caller."""

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError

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


def _error_code(error):
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        if code:
            return code
    return type(error).__name__


def _plain(item):
    """Turn an item in DynamoDB's typed JSON into a plain dict."""
    return {name: _deserializer.deserialize(value) for name, value in item.items()}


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

    def _call(self, operation, **params):
        try:
            return operation(**params)
        except (ClientError, BotoCoreError) as error:
            raise StoreError(_error_code(error)) from error
