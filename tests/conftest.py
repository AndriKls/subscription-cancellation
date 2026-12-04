import base64
import hashlib
import hmac
import json
from collections import Counter
from types import MappingProxyType

import boto3
import handler
import pytest
from botocore.exceptions import ClientError
from handler import ROUTES
from moto import mock_aws

from cancellation import retry
from cancellation.api import Runtime, dispatch
from cancellation.retry_queue import body as retry_queue_body
from cancellation.secret import Secret
from cancellation.store import Store
from cancellation.vendor import CONFIRMED, Outcome

REGION = "eu-north-1"
TABLE = "subscriptions"
VENDOR_INDEX = "vendor_id-index"
SECRET_ID = "subscription-cancellation-test"
NOW = 1_800_000_000
# Read-only, because it is the default of an argument.
DEFAULT_CLAIMS = MappingProxyType({"sub": "user-1"})

CANCEL = "POST /subscriptions/{subscriptionId}/cancel"
STATE = "GET /subscriptions/{subscriptionId}/cancellation"
WEBHOOK = "POST /webhooks/billing/cancellation"
SIGNING_KEY = "signing-key-1"
WEBHOOK_BODY = '{"vendorId": "ven-1"}'
# The token every event carries in its authorization header.
ACCESS_TOKEN = "access-token-1"


def sign(raw, key=SIGNING_KEY):
    """Return the signature the vendor would send for these body bytes."""
    return hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


class Clock:
    """A clock that moves only when a test moves it.

    Like time.time() it returns a float with a fraction, so that code which
    forgets to take whole seconds fails in the tests as it would in Lambda.
    """

    def __init__(self, now=NOW):
        self.now = now + 0.25

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StoreHook:
    """Records every DynamoDB call and can interfere with one chosen call.

    A call is chosen by its operation name and its position among the calls of
    that operation that follow, counted from 1: nth=1 is the next one. It can
    be made to fail, or a function can run just before it. Either happens once.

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
        self._rules[(operation, self._seen[operation] + nth)] = error

    def before(self, operation, action, nth=1):
        self._rules[(operation, self._seen[operation] + nth)] = action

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


@pytest.fixture(autouse=True)
def no_runtime_left_over():
    """Forget the runtime the entry point keeps, so that no test inherits another's."""
    handler._runtime = None
    yield
    handler._runtime = None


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
def delete_record(rig_client):
    def delete(subscription_id="sub-1"):
        rig_client.delete_item(TableName=TABLE, Key={"subscription_id": {"S": subscription_id}})

    return delete


@pytest.fixture
def snapshot(rig_client):
    """Return the whole record as stored, or None. "Unchanged" compares two of these."""

    def take(subscription_id="sub-1"):
        response = rig_client.get_item(
            TableName=TABLE, Key={"subscription_id": {"S": subscription_id}}, ConsistentRead=True
        )
        return response.get("Item")

    return take


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def secrets_rig_client(aws):
    """The client the tests themselves use to create, change and delete the secret."""
    return boto3.client("secretsmanager", region_name=REGION)


@pytest.fixture
def secretsmanager(aws):
    """The function's Secrets Manager client."""
    return boto3.client("secretsmanager", region_name=REGION)


@pytest.fixture
def secret_reads(secretsmanager):
    """A list that gets one entry for every GetSecretValue call the function makes."""
    reads = []
    secretsmanager.meta.events.register(
        "before-call.secrets-manager.GetSecretValue", lambda **_: reads.append("GetSecretValue")
    )
    return reads


@pytest.fixture
def secret(secretsmanager, clock):
    return Secret(secretsmanager, SECRET_ID, clock)


@pytest.fixture
def put_secret(secrets_rig_client):
    """Create the secret or give it a new value.

    The value is a dict (stored as JSON), a string (stored as it is), or None
    for a secret that has no value yet.
    """

    def put(value):
        text = json.dumps(value) if isinstance(value, dict) else value
        try:
            secrets_rig_client.describe_secret(SecretId=SECRET_ID)
        except ClientError:
            if text is None:
                secrets_rig_client.create_secret(Name=SECRET_ID)
            else:
                secrets_rig_client.create_secret(Name=SECRET_ID, SecretString=text)
        else:
            secrets_rig_client.put_secret_value(SecretId=SECRET_ID, SecretString=text)

    return put


@pytest.fixture
def delete_secret(secrets_rig_client):
    def delete():
        secrets_rig_client.delete_secret(SecretId=SECRET_ID, ForceDeleteWithoutRecovery=True)

    return delete


class FakeVendor:
    """Stands in for the whole vendor client.

    A call returns the outcome the test chose, or raises the error it set, and
    is recorded. A "vendor call" in the route tests is one call of this.

    during_call is a function to run while the call is in progress, before it
    answers. A test uses it to send another request at that moment. It runs
    once, so a request it sends that also reaches the vendor does not run it again.
    """

    def __init__(self):
        self.outcome = Outcome(CONFIRMED, 200)
        self.error = None
        self.during_call = None
        self.calls = []

    def cancel(self, vendor_id, api_key):
        self.calls.append((vendor_id, api_key))
        if self.during_call is not None:
            during_call, self.during_call = self.during_call, None
            during_call()
        if self.error is not None:
            raise self.error
        return self.outcome


@pytest.fixture
def vendor():
    return FakeVendor()


class FakeRetryQueue:
    """Stands in for the retry queue.

    A send is recorded, then raises the error the test set, if any. moto keeps
    a message hidden for as long as its queue's delay in real time, so the
    route tests use this instead.
    """

    def __init__(self):
        self.error = None
        self.calls = []

    def send(self, subscription_id):
        self.calls.append(subscription_id)
        if self.error is not None:
            raise self.error


@pytest.fixture
def retry_queue():
    return FakeRetryQueue()


@pytest.fixture
def make_runtime(store, secret, vendor, retry_queue, clock):
    """Build the runtime a request runs with. The flag is on unless a test turns it off."""

    def make(cancellation_enabled=True):
        return Runtime(
            cancellation_enabled=cancellation_enabled,
            store=store,
            secret=secret,
            vendor=vendor,
            retry_queue=retry_queue,
            clock=clock,
        )

    return make


@pytest.fixture
def make_event():
    """Build an event in API Gateway's payload format 2.0.

    claims is what the JWT authorizer verified. Pass None for a route that has
    no authorizer, which leaves the authorizer out of the event altogether.
    """

    def make(
        route_key,
        path_parameters=None,
        claims=DEFAULT_CLAIMS,
        headers=None,
        body=None,
        is_base64_encoded=False,
    ):
        method, path = route_key.split(" ", 1)
        for name, value in (path_parameters or {}).items():
            path = path.replace("{" + name + "}", value)
        request_context = {
            "http": {"method": method, "path": path},
            "requestId": "gateway-request-1",
            "routeKey": route_key,
        }
        if claims is not None:
            request_context["authorizer"] = {"jwt": {"claims": dict(claims), "scopes": None}}
        event = {
            "version": "2.0",
            "routeKey": route_key,
            "rawPath": path,
            "headers": {"authorization": f"Bearer {ACCESS_TOKEN}", **(headers or {})},
            "requestContext": request_context,
            "isBase64Encoded": is_base64_encoded,
        }
        if path_parameters is not None:
            event["pathParameters"] = path_parameters
        if body is not None:
            event["body"] = body
        return event

    return make


@pytest.fixture
def make_sqs_event():
    """Build an event as Lambda delivers SQS messages, one record per body.

    The shape follows AWS's sample event:
    https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html
    """

    def make(*bodies, receive_count=1):
        return {
            "Records": [
                {
                    "messageId": f"message-{number}",
                    "receiptHandle": f"receipt-handle-{number}",
                    "body": body,
                    "attributes": {
                        "ApproximateReceiveCount": str(receive_count),
                        "SentTimestamp": "1800000000000",
                        "SenderId": "AROAEXAMPLE:subscription-cancellation-test",
                        "ApproximateFirstReceiveTimestamp": "1800000300000",
                    },
                    "messageAttributes": {},
                    "md5OfBody": hashlib.md5(body.encode()).hexdigest(),
                    "eventSource": "aws:sqs",
                    "eventSourceARN": f"arn:aws:sqs:{REGION}:123456789012:subscription-cancellation-test-retry",
                    "awsRegion": REGION,
                }
                for number, body in enumerate(bodies, start=1)
            ]
        }

    return make


@pytest.fixture
def logged(capsys):
    """Return the log lines written since the last call, each parsed from JSON."""

    def read():
        return [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    return read


# The three senders below go through dispatch and the function's own route
# table, as a request from the gateway would. They are about subscription sub-1.


@pytest.fixture
def sent_events():
    """Every event the senders have dispatched in this test, in order."""
    return []


@pytest.fixture
def cancel(make_event, make_runtime, sent_events):
    """Send a cancel request."""

    def call(claims=DEFAULT_CLAIMS, cancellation_enabled=True):
        event = make_event(CANCEL, path_parameters={"subscriptionId": "sub-1"}, claims=claims)
        sent_events.append(event)
        return dispatch(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled), ROUTES)

    return call


@pytest.fixture
def get_state(make_event, make_runtime, sent_events):
    """Ask the state route."""

    def call(claims=DEFAULT_CLAIMS, cancellation_enabled=True):
        event = make_event(STATE, path_parameters={"subscriptionId": "sub-1"}, claims=claims)
        sent_events.append(event)
        return dispatch(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled), ROUTES)

    return call


@pytest.fixture
def deliver(make_event, make_runtime, sent_events):
    """Deliver a webhook.

    signature is the header's value. By default it is the correct one for the
    body, and None leaves the header out.
    """

    def call(body=WEBHOOK_BODY, signature="correct", base64_encoded=False, cancellation_enabled=True):
        raw = body.encode()
        headers = {}
        if signature is not None:
            headers["x-signature"] = sign(raw) if signature == "correct" else signature
        event = make_event(
            WEBHOOK,
            claims=None,
            headers=headers,
            body=base64.b64encode(raw).decode() if base64_encoded else body,
            is_base64_encoded=base64_encoded,
        )
        sent_events.append(event)
        return dispatch(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled), ROUTES)

    return call


@pytest.fixture
def run_retry(make_sqs_event, make_runtime):
    """Deliver one retry message for sub-1, or the body given, as the queue would."""

    def call(body=None, receive_count=1, cancellation_enabled=True):
        event = make_sqs_event(retry_queue_body("sub-1") if body is None else body, receive_count=receive_count)
        return retry.handle(event, "req-1", make_runtime(cancellation_enabled=cancellation_enabled))

    return call
