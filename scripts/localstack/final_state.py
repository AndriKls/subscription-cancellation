"""Prints what run_localstack.py left in LocalStack: the records, both queues, the function and its mapping.

Usage: uv run python scripts/localstack/final_state.py
"""

import json

import boto3

session = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test", region_name="eu-north-1")
ddb, sqs, lam = (session.client(s, endpoint_url="http://localhost:4566") for s in ("dynamodb", "sqs", "lambda"))
NAME = "subscription-cancellation-local"

print("== DynamoDB: scan of the subscriptions table")
for item in sorted(ddb.scan(TableName="subscriptions")["Items"], key=lambda i: i["subscription_id"]["S"]):
    plain = {name: next(iter(value.values())) for name, value in item.items()}
    keys = ("subscription_id", "vendor_id", "status", "cancel_requested_at", "cancelled_at")
    print("  " + "  ".join(f"{k}={plain[k]}" for k in keys if k in plain))

print()
print("== SQS: attributes of both queues")
for url in sorted(sqs.list_queues(QueueNamePrefix=NAME)["QueueUrls"]):
    attributes = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    print(f"  {url.rsplit('/', 1)[1]}")
    for name in (
        "ApproximateNumberOfMessages",
        "DelaySeconds",
        "VisibilityTimeout",
        "MessageRetentionPeriod",
        "SqsManagedSseEnabled",
        "RedrivePolicy",
    ):
        if name in attributes:
            print(f"    {name}: {attributes[name]}")

print()
print("== Lambda: function configuration and event source mapping")
config = lam.get_function_configuration(FunctionName=NAME)
print(f"  {config['FunctionName']}  runtime={config['Runtime']}  handler={config['Handler']}  timeout={config['Timeout']}s")
print(f"  variables: {', '.join(sorted(config['Environment']['Variables']))}")
for mapping in lam.list_event_source_mappings(FunctionName=NAME)["EventSourceMappings"]:
    print(
        f"  mapping: state={mapping['State']}  batch={mapping['BatchSize']}  "
        f"responseTypes={mapping['FunctionResponseTypes']}  scaling={json.dumps(mapping.get('ScalingConfig'))}"
    )
