"""Runs the function's real deployment package in LocalStack and checks the background retry.

Usage: uv run python scripts/localstack/run_localstack.py build/function.zip http://172.17.0.1:18080

LocalStack must be running on localhost:4566, and vendor_stub_server.py on the
address given. The Lambda function, its SQS event source mapping, the retry
queue and its dead-letter queue are real LocalStack resources set up as in
infra/modules/cancellation/sqs.tf, except three values shortened for the run:
an interval of 35 seconds instead of 300, 3 receives instead of 288, and a
function timeout of 8 seconds instead of 25. The interval must stay above the
30-second RETRY_AFTER_S, or every attempt finds its own last marker too young.

Cancel and the state route are invoked directly with the event the HTTP API
would send: the gateway and its JWT authorizer are not part of this run, and
LocalStack does not enforce IAM by default. A run first removes what an earlier
run left behind.
"""

import json
import sys
import time
from pathlib import Path

import boto3

HERE = Path(__file__).parent
PACKAGE = Path(sys.argv[1])
STUB_URL = sys.argv[2]
ENDPOINT = "http://localhost:4566"
REGION = "eu-north-1"
NAME = "subscription-cancellation-local"
TABLE, INDEX = "subscriptions", "vendor_id-index"
INTERVAL_S, MAX_RECEIVES, TIMEOUT_S = 35, 3, 8

session = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test", region_name=REGION)
ddb, sqs, lam, sm, logs = (
    session.client(service, endpoint_url=ENDPOINT) for service in ("dynamodb", "sqs", "lambda", "secretsmanager", "logs")
)
START = time.time()


def say(text):
    print(f"[{time.time() - START:6.1f}s] {text}", flush=True)


def stub_requests(vendor_id):
    path = HERE / "requests.log"
    lines = path.read_text().splitlines() if path.exists() else []
    return [entry for entry in map(json.loads, lines) if entry["vendor_id"] == vendor_id]


def set_modes(**modes):
    (HERE / "modes.json").write_text(json.dumps(modes))


def wait_for(what, check, timeout):
    began = time.time()
    while time.time() - began < timeout:
        if check():
            say(f"{what} after {time.time() - began:.1f}s")
            return
        time.sleep(1)
    raise SystemExit(f"TIMED OUT waiting for: {what}")


def record(subscription_id):
    key = {"subscription_id": {"S": subscription_id}}
    item = ddb.get_item(TableName=TABLE, Key=key, ConsistentRead=True).get("Item")
    return {name: next(iter(value.values())) for name, value in item.items()} if item else None


def put(subscription_id, vendor_id, **numbers):
    item = {
        "subscription_id": {"S": subscription_id},
        "owner_user_id": {"S": "user-1"},
        "vendor_id": {"S": vendor_id},
        "status": {"S": "active"},
        **{name: {"N": str(value)} for name, value in numbers.items()},
    }
    ddb.put_item(TableName=TABLE, Item=item)


def http_event(method, path_template, subscription_id):
    """The event the HTTP API sends after its JWT authorizer accepted user-1's token."""
    route_key = f"{method} {path_template}"
    path = path_template.replace("{subscriptionId}", subscription_id)
    return {
        "version": "2.0",
        "routeKey": route_key,
        "rawPath": path,
        "headers": {"authorization": "Bearer local-test-token"},
        "pathParameters": {"subscriptionId": subscription_id},
        "requestContext": {
            "http": {"method": method, "path": path},
            "requestId": "local-gateway-request",
            "routeKey": route_key,
            "authorizer": {"jwt": {"claims": {"sub": "user-1"}, "scopes": None}},
        },
        "isBase64Encoded": False,
    }


def invoke(event):
    answer = json.loads(lam.invoke(FunctionName=NAME, Payload=json.dumps(event).encode())["Payload"].read())
    return answer.get("statusCode"), answer.get("body")


def cancel(subscription_id):
    return invoke(http_event("POST", "/subscriptions/{subscriptionId}/cancel", subscription_id))


def state(subscription_id):
    return invoke(http_event("GET", "/subscriptions/{subscriptionId}/cancellation", subscription_id))


def queue_length(url):
    attributes = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])
    return int(attributes["Attributes"]["ApproximateNumberOfMessages"])


def variables(flag):
    return {
        "CANCELLATION_ENABLED": flag,
        "TABLE_NAME": TABLE,
        "VENDOR_INDEX_NAME": INDEX,
        "SECRET_ID": secret_arn,
        "VENDOR_BASE_URL": STUB_URL,
        "RETRY_QUEUE_URL": queue_url,
    }


def set_flag(flag):
    lam.update_function_configuration(FunctionName=NAME, Environment={"Variables": variables(flag)})
    lam.get_waiter("function_updated_v2").wait(FunctionName=NAME)


# ---- remove an earlier run ---------------------------------------------------------
if NAME in [function["FunctionName"] for function in lam.list_functions()["Functions"]]:
    for mapping in lam.list_event_source_mappings(FunctionName=NAME)["EventSourceMappings"]:
        lam.delete_event_source_mapping(UUID=mapping["UUID"])
    lam.delete_function(FunctionName=NAME)
for url in sqs.list_queues(QueueNamePrefix=NAME).get("QueueUrls", []):
    sqs.delete_queue(QueueUrl=url)
if TABLE in ddb.list_tables()["TableNames"]:
    ddb.delete_table(TableName=TABLE)
if NAME in [secret["Name"] for secret in sm.list_secrets()["SecretList"]]:
    sm.delete_secret(SecretId=NAME, ForceDeleteWithoutRecovery=True)
for group in logs.describe_log_groups(logGroupNamePrefix=f"/aws/lambda/{NAME}")["logGroups"]:
    logs.delete_log_group(logGroupName=group["logGroupName"])
for leftover in ("modes.json", "requests.log"):
    (HERE / leftover).unlink(missing_ok=True)
time.sleep(2)

# ---- set up --------------------------------------------------------------------------
say("setting up in LocalStack")
ddb.create_table(
    TableName=TABLE,
    BillingMode="PAY_PER_REQUEST",
    AttributeDefinitions=[
        {"AttributeName": "subscription_id", "AttributeType": "S"},
        {"AttributeName": "vendor_id", "AttributeType": "S"},
    ],
    KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
    GlobalSecondaryIndexes=[
        {
            "IndexName": INDEX,
            "KeySchema": [{"AttributeName": "vendor_id", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"},
        }
    ],
)
secret_value = {"vendor_api_key": "vendor-key-local", "webhook_signing_key": "signing-key-local"}
secret_arn = sm.create_secret(Name=NAME, SecretString=json.dumps(secret_value))["ARN"]
dlq_url = sqs.create_queue(
    QueueName=f"{NAME}-retry-dlq",
    Attributes={"MessageRetentionPeriod": "1209600", "SqsManagedSseEnabled": "true"},
)["QueueUrl"]
dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
queue_url = sqs.create_queue(
    QueueName=f"{NAME}-retry",
    Attributes={
        "DelaySeconds": str(INTERVAL_S),
        "VisibilityTimeout": str(INTERVAL_S),
        "MessageRetentionPeriod": "345600",
        "SqsManagedSseEnabled": "true",
        "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": MAX_RECEIVES}),
    },
)["QueueUrl"]
queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
lam.create_function(
    FunctionName=NAME,
    Runtime="python3.14",
    Role=f"arn:aws:iam::000000000000:role/{NAME}",
    Handler="handler.handler",
    Code={"ZipFile": PACKAGE.read_bytes()},
    Timeout=TIMEOUT_S,
    MemorySize=256,
    Environment={"Variables": variables("true")},
)
lam.get_waiter("function_active_v2").wait(FunctionName=NAME)
mapping_id = lam.create_event_source_mapping(
    EventSourceArn=queue_arn,
    FunctionName=NAME,
    BatchSize=1,
    FunctionResponseTypes=["ReportBatchItemFailures"],
    ScalingConfig={"MaximumConcurrency": 5},
)["UUID"]
wait_for("event source mapping enabled", lambda: lam.get_event_source_mapping(UUID=mapping_id)["State"] == "Enabled", 60)
config = lam.get_function_configuration(FunctionName=NAME)
say(f"function {NAME}: runtime {config['Runtime']}, timeout {config['Timeout']}s, {len(config['Environment']['Variables'])} variables")
mapping = lam.get_event_source_mapping(UUID=mapping_id)
say(f"mapping: batch size {mapping['BatchSize']}, response types {mapping['FunctionResponseTypes']}, scaling {mapping.get('ScalingConfig')}")
set_modes(**{"ven-a": 503, "ven-b": 503, "ven-c": 200})

# ---- A: the vendor's outcome is unknown, then the retry completes the cancellation --
print()
say("A. vendor answers 503 on every attempt; the user cancels")
put("sub-a", "ven-a")
say(f"   cancel -> {cancel('sub-a')}; vendor requests so far: {len(stub_requests('ven-a'))}")
say(f"   state  -> {state('sub-a')}")
wait_for("   first retry attempt reached the vendor (3 more requests)", lambda: len(stub_requests("ven-a")) >= 6, 120)
say("   the vendor recovers and now answers 200")
set_modes(**{"ven-a": 200, "ven-b": 503, "ven-c": 200})
wait_for("   record is cancelled", lambda: record("sub-a")["status"] == "cancelled", 120)
say(f"   state  -> {state('sub-a')}; vendor requests in total: {len(stub_requests('ven-a'))}")

# ---- B: the vendor never answers; the message ends in the dead-letter queue -------
print()
say(f"B. vendor answers 503 forever; after {MAX_RECEIVES} receives the message must reach the dead-letter queue")
put("sub-b", "ven-b")
say(f"   cancel -> {cancel('sub-b')}")
wait_for("   message is in the dead-letter queue", lambda: queue_length(dlq_url) >= 1, 240)
body = sqs.receive_message(QueueUrl=dlq_url, VisibilityTimeout=0)["Messages"][0]["Body"]
say(f"   dead-letter message body: {body}; vendor requests: {len(stub_requests('ven-b'))}; record status: {record('sub-b')['status']}")

# ---- C: the flag pauses the retry, and switching it on resumes it ------------------
print()
say("C. flag switched off with a retry waiting; then switched on")
put("sub-c", "ven-c", cancel_requested_at=int(time.time()) - 60)
set_flag("false")
sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps({"subscription_id": "sub-c"}))
say("   message sent; flag is off")
time.sleep(INTERVAL_S + 6)
say(f"   after one interval: vendor requests {len(stub_requests('ven-c'))}, record status {record('sub-c')['status']}")
set_flag("true")
say("   flag switched on")
wait_for("   record is cancelled", lambda: record("sub-c")["status"] == "cancelled", 120)
say(f"   vendor requests: {len(stub_requests('ven-c'))}")

# ---- the function's own log lines ----------------------------------------------------
print()
say("log lines written by the function (CloudWatch Logs in LocalStack):")
time.sleep(3)
events = logs.filter_log_events(logGroupName=f"/aws/lambda/{NAME}")["events"]
for event in sorted(events, key=lambda e: e["timestamp"]):
    message = event["message"].strip()
    if message.startswith("{"):
        line = json.loads(message)
        fields = {k: line[k] for k in ("subscription_id", "status_code", "error_code", "receive_count") if k in line}
        say(f"   {line['event']:<20} {line['level']:<5} {fields}")
print()
say("done")
