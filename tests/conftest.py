from collections import Counter

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from cancellation.store import Store

REGION = "eu-north-1"
TABLE = "subscriptions"
VENDOR_INDEX = "vendor_id-index"


class StoreHook:
    """Records every DynamoDB call and can interfere with one chosen call.

    A call is chosen by its operation name and its position among the calls of
    that operation, counted from 1. It can be made to fail, or a function can
    run just before it. Either happens once.

    The hook listens to botocore's before-call event, which fires before the
    request is sent. A failure raised here therefore reaches the caller without
    a retry and before moto has changed anything. A call made from inside a
    function the hook is running is recorded, but it is neither counted for
    choosing nor interfered with.
    """

    def __init__(self, client):
        self.calls = []
        self._seen = Counter()
        self._rules = {}
        self._running = False
        client.meta.events.register("before-call.dynamodb", self._before_call)

    def fail(self, operation, nth=1, error=None):
        if error is None:
            error = ClientError(
                {"Error": {"Code": "InternalServerError", "Message": "simulated failure"}}, operation
            )
        self._rules[(operation, nth)] = error

    def before(self, operation, action, nth=1):
        self._rules[(operation, nth)] = action

    def _before_call(self, model, **_):
        self.calls.append(model.name)
        if self._running:
            return
        self._seen[model.name] += 1
        rule = self._rules.pop((model.name, self._seen[model.name]), None)
        if rule is None:
            return
        if isinstance(rule, Exception):
            raise rule
        self._running = True
        try:
            rule()
        finally:
            self._running = False


@pytest.fixture
def aws(monkeypatch):
    """Run the test against moto, with credentials that cannot reach a real account."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    with mock_aws():
        yield


@pytest.fixture
def rig_client(aws):
    """The client the tests themselves use to create, fill and inspect the table.

    It is separate from the store's client, so that the tests' own calls are
    never recorded or counted by the store hook.
    """
    client = boto3.client("dynamodb", region_name=REGION)
    client.create_table(
        TableName=TABLE,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "subscription_id", "AttributeType": "S"},
            {"AttributeName": "vendor_id", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[
            {
                "IndexName": VENDOR_INDEX,
                "KeySchema": [{"AttributeName": "vendor_id", "KeyType": "HASH"}],
                # The real index's projection is not known, so the tests assume the narrowest one.
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
    )
    return client


@pytest.fixture
def dynamodb(rig_client):
    """The store's DynamoDB client. The table and its vendor_id index exist."""
    return boto3.client("dynamodb", region_name=REGION)


@pytest.fixture
def store(dynamodb):
    return Store(dynamodb, TABLE, VENDOR_INDEX)


@pytest.fixture
def store_hook(dynamodb):
    return StoreHook(dynamodb)


@pytest.fixture
def put_record(rig_client):
    """Write a subscription record. Pass None to leave an attribute out."""

    def put(subscription_id="sub-1", owner_user_id="user-1", vendor_id="ven-1", status="active", **extra):
        attributes = {
            "subscription_id": subscription_id,
            "owner_user_id": owner_user_id,
            "vendor_id": vendor_id,
            "status": status,
            **extra,
        }
        item = {
            name: {"N": str(value)} if isinstance(value, int) else {"S": value}
            for name, value in attributes.items()
            if value is not None
        }
        rig_client.put_item(TableName=TABLE, Item=item)

    return put


@pytest.fixture
def snapshot(rig_client):
    """Return the whole record as stored, or None. "Unchanged" compares two of these."""

    def take(subscription_id="sub-1"):
        response = rig_client.get_item(
            TableName=TABLE, Key={"subscription_id": {"S": subscription_id}}, ConsistentRead=True
        )
        return response.get("Item")

    return take
