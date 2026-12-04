# Architecture: self-service subscription cancellation

This file holds the exact design behind `SPEC.md`: every name, value, expression and setting, and the test cases the spec requires, in the same section order. `SPEC.md` states the decisions and is the source of truth. If the two files differ, `SPEC.md` wins and this file is corrected.

## Overview

A logged-in user can cancel their own subscription without contacting support. One Python 3.14 Lambda function behind an API Gateway HTTP API serves three routes: the cancel route, a state route the frontend polls, and the webhook route the billing vendor calls. The same function reads a retry queue.

The cancel route marks the subscription record, queues a retry, calls the vendor, and answers according to what the vendor said. When the vendor gives no definite answer, the request is reported as pending, and the vendor's webhook or the background retry completes it later.

One function serves all three routes and the retry because that is the simplest design that works. Splitting the webhook into its own function with narrower permissions is the first hardening step (see Non-goals and known limits).

## State model

The subscription record keeps its existing `status` attribute and gains three attributes: the marker `cancel_requested_at`, written before the vendor is called; `cancelled_at`, written together with `status = cancelled`; and `cancel_refused_at`, written when the vendor refuses.

`status` does not change until the vendor confirms, because other services read this table and the subscription is still active until then.

Both user routes report one of three derived states:

- `cancelled`: `status` is `cancelled`. This is terminal and takes precedence over the marker.
- `pending`: `status` is `active` and the marker is younger than `PENDING_TTL_S = 600` seconds. The brief says the webhook arrives within "a few minutes"; ten minutes covers that.
- `active`: `status` is `active` and there is no marker, or the marker is 600 seconds old or older.

A cancel request calls the vendor only when there is no marker or the marker is at least `RETRY_AFTER_S = 30` seconds old; a retry attempt only when the marker is there and at least that old. The function's timeout is 25 seconds, so the request that wrote the marker has ended before another may call the vendor. A call the vendor is still working on may overlap the next one; a repeated call is safe under A4. Each request and each retry attempt that calls the vendor writes a fresh marker, so `pending` is counted from the latest one. The retry interval, 300 seconds, must stay under `PENDING_TTL_S`, so that the record keeps reading `pending` between attempts, and above `RETRY_AFTER_S`, or every attempt would find its own last marker too young and skip the vendor. `tests/test_timing.py` reads these values from the code and the Terraform module and fails if their order breaks.

## Assumptions

The brief leaves these open.

- **A1 Store.** An existing DynamoDB table holds subscriptions: partition key `subscription_id`, attributes `owner_user_id`, `vendor_id` and `status` (`active` or `cancelled`), and a global secondary index on `vendor_id`. `vendor_id` is unique per subscription and does not change once set; the index enforces neither. The table is encrypted with an existing customer managed KMS key whose key policy lets IAM policies in the account grant its use.
- **A2 Frontend.** It already knows the subscription ID from an existing API.
- **A3 Tokens.** JWTs are RS256 access tokens whose `sub` equals `owner_user_id` and whose `aud` identifies this API. The issuer puts that `aud` only into access tokens, never into ID tokens. The issuer publishes an OpenID discovery document that points at the existing JWKS endpoint, which is how the gateway finds the keys. If it did not, a Lambda authorizer would be needed; it is not part of this work.
- **A4 Vendor API.** It is authenticated with `Authorization: Bearer <api key>` and takes no request body. A 2xx answer means the subscription is cancelled, and cancelling an already cancelled subscription also answers 2xx. If the real vendor reported that case as an error, that one error would be classified as confirmed. The vendor normally answers within 5 seconds. When the customer's access ends is the vendor's business rule and outside this spec.
- **A5 Webhook.** The body is JSON with a string field `vendorId`. It is sent only to confirm a cancellation. The header `X-Signature` carries the lowercase hex HMAC-SHA256 of the raw body under a shared key. The vendor redelivers until it receives a 2xx. A cancelled subscription is never reactivated under the same `vendor_id`.
- **A6 Platform.** Each environment already has an HTTP API whose stage deploys changes automatically, a Terraform state store, a GitHub OIDC provider in IAM, and the pipeline's IAM roles. The roles belong to the platform owner; section 7 states the trust conditions they must have and that the plan role cannot change infrastructure.

## 1. API contract

The user routes take no request body and require `Authorization: Bearer <JWT>`. The function answers with `content-type: application/json`: `{"state": "<derived state>"}` on success and `{"error": "<code>"}` on failure. The one exception is a token rejected by the gateway, which answers 401 with its own body, `{"message": "Unauthorized"}`.

### Cancel: `POST /subscriptions/{subscriptionId}/cancel`

| Case | Response | Frontend |
|---|---|---|
| The vendor confirmed, or the subscription is cancelled already, or a write finds that the webhook cancelled it meanwhile, whatever the vendor answered | 200, state `cancelled` | Show the subscription as cancelled |
| The vendor outcome is unknown (section 3): every attempt temporary (vendor timeout, connection error, no valid status line, 408, 429, 5xx or any other status outside 2xx and 4xx), or a refusal or an invalid key after a temporary attempt | 202, state `pending` | Show "cancellation in progress" and poll the state route every 3 seconds while it answers `pending`; after 30 seconds offer "try again", which sends cancel again. If the user leaves, the retry goes on (section 3) |
| A marker under 30 seconds old exists | 202, state `pending` | As above |
| A store error or any other unexpected error after the marker was written (section 4, step 7) | 202, state `pending` | As above |
| The vendor refused | 502, error `vendor_rejected` | Show "the cancellation did not succeed" and point to customer support |
| The feature flag is off | 403, error `feature_disabled` | Show "cancellation is not available at the moment" |
| The token is rejected by the gateway, or has no `sub` | 401; error `unauthorized` when the function answers | Re-authenticate |
| The subscription does not exist or belongs to someone else | 404, error `not_found` | Generic error |
| `status` is neither `active` nor `cancelled` | 409, error `not_cancellable` | Generic error |
| A failure of ours before the marker was written, or an invalid vendor API key | 500, error `internal_error` | Show "try again later" |

If the gateway itself answers with an error or a timeout (its body has `message`, not `error`), the frontend asks the state route before offering a retry.

### State: `GET /subscriptions/{subscriptionId}/cancellation`

It answers 200 with the derived state and is not gated by the feature flag. The 401, 404, 409 and 500 cases are the same as for cancel.

While the frontend is polling, `pending` turning into `cancelled` means success. `pending` turning into `active` means the cancellation was not confirmed, and the frontend shows "the cancellation could not be confirmed, try again". `pending` means a marker under 10 minutes old. Each retry attempt refreshes it, so it normally lasts until the retry ends, up to about 24 hours, and the frontend may stop polling after a while and say that the cancellation is being processed.

### Vendor webhook: `POST /webhooks/billing/cancellation`

| Case | Response |
|---|---|
| Valid signature and the record is found | 200 `{"received": true}`; the record becomes `cancelled`, or stays as it is if it already was |
| Signature missing or wrong | 401, error `invalid_signature`; the store is not touched |
| Body is not a JSON object, or `vendorId` is missing or empty | 400, error `bad_request` |
| No record has this `vendorId` | 200 `{"received": true}`, logged; nothing is written (a non-2xx would only be redelivered) |
| The record's `status` is neither `active` nor `cancelled`, or the record is gone when the write runs | 200 `{"received": true}`, logged as an error; nothing is written (a redelivery could not change the record, and a non-2xx would be redelivered without end) |
| More than one record has this `vendorId` | 500, error `internal_error`, logged as an error; nothing is written |
| The secret or the store is unavailable, or the signing key is empty | 500, error `internal_error`, so that the vendor redelivers |

The feature flag does not gate this route.

## 2. Auth

The gateway's built-in JWT authorizer guards both user routes. It is configured with the issuer URL and the audience and reads the token from the `Authorization` header. It verifies the signature with the issuer's `jwks_uri` key selected by `kid` (RSA only) and checks `iss`, `aud`, `exp`, `nbf` and `iat`. The routes set no `authorization_scopes`: the `aud` value is issued only in access tokens (A3), which is the alternative to scopes that the gateway's documentation names for keeping other token types out. On any failure it answers 401 and the function does not run. The function contains no token validation.

The function checks ownership. It reads `sub` from `requestContext.authorizer.jwt.claims` and answers 401 if it is missing or empty. `sub` must equal the record's `owner_user_id`, which must itself be non-empty. A mismatch gets the same 404 as a missing record, so that a caller cannot learn whether another user's subscription exists.

The webhook route has no authorizer. The function computes the HMAC-SHA256 of the raw body bytes, decoding the body from base64 first when `isBase64Encoded` is true. The key is the UTF-8 bytes of `webhook_signing_key` exactly as stored. The function encodes the `x-signature` header as UTF-8 and compares it as bytes with the lowercase hex digest using `hmac.compare_digest`; the comparison is exact, so a signature in upper-case hex is rejected. Payload format 2.0 lowercases header names. An empty signing key is treated as a failure of ours and answered with 500.

## 3. Vendor call and failure handling

The function calls `POST {VENDOR_BASE_URL}/v1/subscriptions/{vendor_id}/cancel` with `urllib.request` from the standard library and a timeout of `ATTEMPT_TIMEOUT_S = 5` seconds. Five seconds is the upper end of a normal answer (A4); anything slower is treated as a timeout. No redirect is followed. `vendor_id` is percent-encoded as a single path segment.

Each attempt ends in one of these outcomes:

- **Confirmed:** any 2xx.
- **Refused:** a 4xx other than those below. It is never retried.
- **Key invalid:** 401 or 403. The vendor does not accept our API key, so this attempt did nothing there. It is never retried.
- **Temporary:** any attempt that ends without an HTTP status (a timeout, a connection error, a connection closed before a status line arrives, or a malformed status line), and 408, 429, any 5xx, or any other status, including a redirect. It is retried.

There are at most `MAX_ATTEMPTS = 3` attempts. The function sleeps a random time up to 0.5 seconds before the second attempt and up to 1.0 second before the third. Retrying a POST relies on A4. A 5xx is temporary and not a refusal, because it does not prove that nothing happened at the vendor.

The attempts give one outcome for the request. A 2xx on any attempt is confirmed. A refusal or an invalid key is the outcome only on the first attempt: after a temporary attempt the earlier call may still be running at the vendor, and a later 4xx does not prove that it did nothing, so the outcome is then **unknown** and no further attempt is made. The outcome is also unknown if every attempt was temporary. Wherever this file says that the vendor refused or that the key is invalid, it means this outcome of the request. The rule looks at one request's attempts only: a refusal on a later request's first attempt is final, and if an earlier request's call were still running at the vendor, the webhook would complete it. With an unknown outcome nothing more is written: `status` stays `active`, the marker stays, and the record reads `pending` until the webhook cancels it, the retry or a later cancel request settles it, or the retry runs out and the marker expires. This is the state after a vendor timeout.

Three attempts normally take at most 16.5 seconds, under the function timeout of 25 seconds and the gateway's fixed limit of 30. The 5 second timeout bounds each network wait, not a whole attempt. If the function is cut off, the gateway answers with an error and the frontend asks the state route (section 1); the retry message has already been sent. The boto3 clients are configured with `connect_timeout = 2`, `read_timeout = 2` and `retries = {"total_max_attempts": 2}`. The store, secret and queue calls are not counted in the 16.5 seconds: with these settings each can take about 8 seconds, so a slow vendor together with slow AWS calls can exceed the function timeout.

When the outcome is a refusal, one write removes the marker and sets `cancel_refused_at`, and one line is logged with the `subscription_id`, the vendor's status code and the time. There is no "failed" state on the record: it reads `active` again and the user can try again at once.

When the outcome is an invalid key, the marker is removed without setting `cancel_refused_at`, because the failure is ours and says nothing about the subscription. An error is logged, and the user gets a 500, or a 200 if the webhook has cancelled the record meanwhile.

### Background retry

Whenever cancel leaves the record `active` with a marker, it sends `{"subscription_id": "<id>"}` to the SQS queue `subscription-cancellation-<environment>-retry`: after writing its own marker and before the vendor call, or when the marker write found a marker younger than `RETRY_AFTER_S`. That marker may be the request's own, written by an SDK retry of the marker write whose reply was lost; without the message nothing would call the vendor. Sending before the vendor call means the retry is queued even if the function is cut off during it. A failed send is logged as `retry_not_scheduled` with its `error_code`, and the request goes on. A message carries no delay of its own; the queue's settings (section 7) make it visible 5 minutes after it is sent and 5 minutes after each attempt that reports it as failed.

The same function receives the messages through an event source mapping with batch size 1, `ReportBatchItemFailures` and a maximum concurrency of 5. It recognises the event by `Records[0].eventSource == "aws:sqs"`; any other event goes to the routes. It answers `{"batchItemFailures": [{"itemIdentifier": "<messageId>"}]}`, naming each message to try again; Lambda deletes the others. An attempt, in order:

1. Read the subscription ID from the body. A malformed body is a failure (step 7).
2. If `CANCELLATION_ENABLED` is not `true`, log `retry_paused` and try again later. The store is not touched.
3. Read the record. If it is missing, not `active`, or has no marker, end without a vendor call: a confirmation, a refusal or an invalid key has settled the cancellation, or it cannot go on. The owner is not checked again; it was checked when cancel accepted the request.
4. A record without a non-empty `vendor_id` is a failure of ours: log `missing_vendor_id` as an error and try again. If nobody repairs the record, the message ends in the dead-letter queue.
5. Refresh the marker (section 4). If the condition fails, judge the returned record as in step 3. An `active` record with a marker means another request or attempt wrote one under `RETRY_AFTER_S` ago and is calling the vendor, so try again later. The marker comes before the secret, so that a failure there still leaves the record `pending`.
6. Read the secret and call the vendor, and write the outcome as in step 6 of cancel. Confirmed, refused and key invalid end the attempts; unknown tries again.
7. Any other failure, in any step, including a store error in step 6, is logged as `retry_failed` with its `error_code`, and the message is tried again.

After 288 receives, SQS moves the message to the dead-letter queue `subscription-cancellation-<environment>-retry-dlq`. SQS counts receives, not time: they take 24 hours when the attempts run on time, and longer when the reader is slow. A paused attempt uses up a receive like any other, so a pause of more than about 24 hours moves the waiting messages to the dead-letter queue, also those whose cancellation was settled meanwhile. Moving a message from the dead-letter queue back to the retry queue (a redrive) resumes the attempts, because the last marker is still on the record. Several messages for one subscription are harmless: each attempt reads the record, the marker allows one vendor call at a time, and A4 makes a repeat safe.

## 4. Idempotency

Every write is a conditional `UpdateItem` whose condition requires `status` to be `active`. Such a write cannot create a record and cannot change a cancelled one. There is no idempotency key, because the subscription ID already identifies the operation.

DynamoDB expressions take values only through placeholders, and `status` is a reserved word. All expressions therefore use the name `#s` for `status` and the values `:active` and `:cancelled`. Reads of the record by its key use `ConsistentRead`.

| Write | Update expression | Condition expression |
|---|---|---|
| Marker | `SET cancel_requested_at = :now` | `#s = :active AND (attribute_not_exists(cancel_requested_at) OR cancel_requested_at <= :cutoff)` |
| Marker refresh, by the retry | `SET cancel_requested_at = :now` | `#s = :active AND cancel_requested_at <= :cutoff` |
| Cancelled | `SET #s = :cancelled, cancelled_at = :now` | `#s = :active` |
| Refusal | `SET cancel_refused_at = :now REMOVE cancel_requested_at` | `#s = :active AND cancel_requested_at = :mine` |
| Marker removal | `REMOVE cancel_requested_at` | `#s = :active AND cancel_requested_at = :mine` |

`:now` is the current time in whole epoch seconds. `:cutoff` is that time minus `RETRY_AFTER_S`, computed in code, because a condition expression cannot subtract. A comparison with a missing attribute is false, so the marker refresh also requires a marker and never brings back one that a refusal or an invalid key removed. `:mine` is the marker value this request or attempt wrote. Marker removal is used only after an invalid key. All five writes set `ReturnValuesOnConditionCheckFailure = ALL_OLD`, so a failed condition returns the existing record in the error (`response["Item"]`, in DynamoDB's typed JSON) without a second read.

### Cancel, in order

1. If `CANCELLATION_ENABLED` is not `true`, answer 403. The store is not touched.
2. If `sub` is missing or empty, answer 401.
3. Read the record. Read error: 500. Missing or not the caller's: 404. `status` is `cancelled`: 200. `status` is anything other than `active`: 409.
4. A record without a non-empty `vendor_id` is a failure of ours: log an error and answer 500. Then read the secret. Unreadable, or an empty `vendor_api_key`: 500.
5. Write the marker. If the condition fails, the vendor is not called and the returned record is judged as in step 3: missing or not the caller's gives 404, `cancelled` gives 200, a `status` other than `active` gives 409. An `active` record has a marker younger than `RETRY_AFTER_S`: send the retry message and answer 202. A store error gives 500. If the write succeeds, send the retry message (section 3). A failed send is logged and the request goes on.
6. Call the vendor.
    - Confirmed: write cancelled. Answer 200 whether the condition held or failed, because the vendor has confirmed. A failed condition normally means the webhook got there first; if the returned record is not `cancelled`, an error is logged.
    - Refused: write refusal. Answer 502, or 200 if the condition failed because the record is now `cancelled`.
    - Key invalid: remove the marker. Answer 500, or 200 if the record is now `cancelled`.
    - Unknown: answer 202.
7. Any other error after the marker was written, including a store error in step 6, is logged and answered with 202.

### State, in order

Steps 2 and 3 of cancel, then answer 200 with the derived state. A record without `vendor_id` is not an error here.

### Webhook, in order

1. Read the secret. Unreadable, or an empty `webhook_signing_key`: 500.
2. Verify the signature. Missing or wrong: 401.
3. Parse the body. Not a JSON object, or no non-empty string `vendorId`: 400.
4. Query the index for the `subscription_id`. No record: log it and answer 200. More than one record: log an error and answer 500. A store error gives 500.
5. Write cancelled, by primary key. Answer 200 if the write succeeded or if the condition failed because the record is already `cancelled`. If the condition failed with any other `status`, or because the record no longer exists, log an error and answer 200. A store error gives 500.

The index is eventually consistent. That is accepted: `vendor_id` is on the record long before anyone cancels, so a webhook could miss only a record that has not yet reached the index; it would then be acknowledged and logged like any unknown `vendorId`.

### The brief's three cases

| Case | Why it is safe |
|---|---|
| Duplicate webhook delivery | The second write fails its condition and changes nothing, including `cancelled_at` |
| Duplicate frontend retry | While a marker younger than `RETRY_AFTER_S` exists, or once the record is cancelled, it is answered at step 3 or step 5 without a vendor call. Two simultaneous requests cannot both pass step 5, because DynamoDB checks the condition against the latest version of the record. Otherwise the request calls the vendor again, which A4 makes safe |
| The synchronous success and the webhook, in either order | Whichever write comes second fails its condition. If the synchronous reply is a refusal instead: arriving after the webhook it cannot change anything, because its condition also requires `status` to be `active`; arriving first, it leaves the record `active` and the webhook then cancels it |

## 5. Data model and encryption

No new table is added. The state lives on the subscription record.

| Attribute | Type | Written by |
|---|---|---|
| `subscription_id` | String, partition key | Existing |
| `owner_user_id` | String | Existing |
| `vendor_id` | String, indexed | Existing |
| `status` | String, `active` or `cancelled` | Existing; this feature only ever sets `cancelled` |
| `cancel_requested_at` | Number, epoch seconds | Cancel route, step 5, and each retry attempt; removed after a refusal or an invalid key |
| `cancelled_at` | Number, epoch seconds | Whichever write sets `cancelled` |
| `cancel_refused_at` | Number, epoch seconds | The refusal write, which also removes the marker |

Three outcomes are recorded on the subscription: `cancelled_at` after a confirmation, `cancel_refused_at` after a refusal, and after an unknown outcome the marker itself, which stays. The function never reads `cancelled_at` or `cancel_refused_at`.

DynamoDB encrypts the whole table at rest, including the index and the new attributes, with the table's existing KMS key. The table gets no second key, because a table has exactly one key and a subset of attributes cannot be encrypted server-side.

Each environment has one Secrets Manager secret: a JSON object with the keys `vendor_api_key` and `webhook_signing_key`. It is encrypted with a customer managed KMS key that the module adds (section 7), not with the service's default key. The function keeps it in memory for 5 minutes. Only a successful read is kept. A failed read is not remembered, and once the 5 minutes have passed the old value is not used, so a failed refresh is answered like an unreadable secret. A key that is missing, not a string or empty counts as empty.

Logs are JSON lines. Each line carries an `event` field, the Lambda request ID and, where known, the `subscription_id`. Webhook events logged after the signature check also carry the `vendor_id` where it is known, which is an identifier and not a secret. The events that matter for operations have fixed names: `vendor_refused`, `vendor_key_invalid`, `outcome_unknown`, `error_after_marker`, `unknown_vendor_id`, `ambiguous_vendor_id`, `unexpected_status` and `invalid_signature`. Logs never contain user IDs, tokens, signatures, secret values, vendor response bodies or anything from a request body except the webhook's `vendorId`. Further fixed names: `store_error`, `secret_error` and `unexpected_error` for failures of ours, each with an `error_code` (the AWS error code or the exception class name, never the message); `missing_vendor_id` for a record without a `vendor_id`; and `bad_request`, `not_found`, `not_cancellable`, `unauthorized` and `feature_disabled`, one line for every other non-2xx answer the function gives. A request that ends in a 2xx logs only the events named above. The retry adds `retry_not_scheduled`, an error with an `error_code` when cancel cannot send the retry message; `retry_paused` when the flag holds an attempt back; and `retry_failed`, an error with an `error_code` when an attempt fails. Every line an attempt logs, including the vendor outcomes above, also carries `receive_count`, the message's `ApproximateReceiveCount`, which tells a retry line from a request's and shows how close a message is to the dead-letter queue.

## 6. Access control

The function's execution role has one inline policy with exactly these statements. No AWS managed policy is attached.

| Action | Resource |
|---|---|
| `dynamodb:GetItem`, `dynamodb:UpdateItem` | The subscriptions table |
| `dynamodb:Query` | The `vendor_id` index only |
| `kms:Decrypt` | The table's key, on the condition `kms:ViaService = dynamodb.<region>.amazonaws.com` |
| `secretsmanager:GetSecretValue` | This function's secret |
| `kms:Decrypt` | The secret's key, on the condition `kms:ViaService = secretsmanager.<region>.amazonaws.com` |
| `sqs:SendMessage` | This function's retry queue |
| `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes` | The same queue; Lambda reads it with the function's role |
| `logs:CreateLogStream`, `logs:PutLogEvents` | The log streams of this function's log group |

No statement uses `*` as an action or as a whole resource. The only wildcard is the stream name inside the function's own log group, because CloudWatch Logs authorises both actions against log streams.

The function can read and update single subscription records, look a record up by `vendor_id`, read its own secret, send to and read from its own retry queue, and decrypt with the two keys only when DynamoDB or Secrets Manager does so on its behalf. `kms:Decrypt` is the only KMS permission needed. DynamoDB decrypts the table key in the caller's name, and Secrets Manager decrypts the secret's data key in the caller's name on `GetSecretValue`. Reading the secret therefore takes two permissions, one on the secret and one on its key. The three SQS read actions are the ones Lambda's event source mapping needs. The queues use SQS-managed encryption keys (SSE-SQS), with which, in the SQS documentation's words, "you don't need to create and manage encryption keys"; the KMS permissions it describes are for queues encrypted with a KMS key, so the role gets none for the queues. That is checked in dev.

`dynamodb:UpdateItem` would by itself allow creating a record; the function never does, because every write carries a condition that fails when the record is missing. The function cannot delete records, scan the table, query the table itself, use batch calls, reach any other table, key, secret or queue, call KMS directly, encrypt or generate data keys, or create log groups. Transaction calls have no permission of their own: DynamoDB authorises each item in a transaction through the per-item actions, of which this role has only `dynamodb:GetItem` and `dynamodb:UpdateItem`. The role could therefore issue transactions, but only for the reads and updates on this table that it may already perform.

## 7. Infrastructure as code and promotion

### Layout

`infra/modules/cancellation/` contains every resource. `infra/envs/dev`, `staging` and `prod` each contain a `main.tf` and a `backend.tf`. Every difference between environments is a module input, so the module also fits a Terragrunt unit unchanged.

Each `main.tf` holds the `terraform` block, the `provider "aws"` block with the region, and the module call with that environment's values. The `terraform` block requires Terraform 1.11 or later (the first version in which S3 state locking with `use_lockfile` is generally available) and the AWS provider at 6.21.0 or later (the first version with `python3.14`).

Each `backend.tf` declares an S3 backend for that environment's state with the key `subscription-cancellation/terraform.tfstate` and `use_lockfile = true`, so state locking is on. The dependency lock file `.terraform.lock.hcl` of each environment folder is committed. The committed values for existing resources are placeholders in the right format.

### What the module adds

It adds the function, its log group with 30 days of retention, the execution role with the policy from section 6, a KMS key, a secret, the retry queue with its dead-letter queue, and the event source mapping through which Lambda reads the retry queue.

The key is a customer managed symmetric key with the alias `alias/subscription-cancellation-<environment>` and automatic rotation on. No key policy is set, so it gets the default one, which leaves access to IAM policies in the account. The secret is named `subscription-cancellation-<environment>`, is encrypted with that key and keeps the default recovery window of 30 days. It is created without a value; the values are entered out of band and never reach code or state.

The retry queue `subscription-cancellation-<environment>-retry` has a delivery delay and a visibility timeout of 300 seconds, both from `retry_interval_s` in `sqs.tf`, the only place the interval is written; AWS asks for a visibility timeout of at least six times the function timeout, 150 seconds. It keeps a message 4 days and moves it to the dead-letter queue after `retry_window_s / retry_interval_s` = 288 receives. A message that is never received, because the reader is broken, expires after the 4 days without reaching the dead-letter queue. The dead-letter queue `subscription-cancellation-<environment>-retry-dlq` keeps a message 14 days, counted from when cancel first sent it, so about 13 days after it arrives. Both use SSE-SQS. The mapping has batch size 1, `function_response_types = ["ReportBatchItemFailures"]` and `scaling_config { maximum_concurrency = 5 }`, and depends on the role's policy, because Lambda reads the queue with the function's role.

On the existing HTTP API it adds one JWT authorizer, one Lambda proxy integration with `payload_format_version = "2.0"`, three routes (the two user routes with the authorizer, the webhook route without), and the permission for the API to invoke the function. The permission's source ARN is `<api_execution_arn>/*/*`: this API only, any stage and route.

It does not create the table, the index, the table's KMS key, the HTTP API or the pipeline's roles.

### Inputs and settings

The module's inputs are plain values: `environment`, `region`, `package_path`, `table_name`, `table_arn`, `vendor_index_name`, `table_kms_key_arn`, `api_id`, `api_execution_arn`, `jwt_issuer`, `jwt_audience`, `vendor_base_url` and `cancellation_enabled`. Nothing is looked up through data sources.

The function is named `subscription-cancellation-<environment>`, runs `python3.14` with the handler `handler.handler`, a 25 second timeout and 256 MB of memory. Its environment variables are `CANCELLATION_ENABLED`, `TABLE_NAME`, `VENDOR_INDEX_NAME`, `SECRET_ID`, `VENDOR_BASE_URL` and `RETRY_QUEUE_URL`. The function reads `RETRY_QUEUE_URL` without requiring it: when it is missing, cancel logs `retry_not_scheduled` and every route still answers, which matters while a revert removes the variable before the code.

### Package

`scripts/build.sh` produces `build/function.zip` from the contents of `src/` and the runtime dependencies pinned in `uv.lock`, which is boto3 only. The build runs before `terraform plan`, because the plan reads the file's hash. `terraform validate` succeeds without the file.

### Feature flag

`CANCELLATION_ENABLED` is set per environment in `envs/*/main.tf`: `true` in dev and staging, `false` in prod. Any value other than `true` means off. The flag gates the cancel route and pauses the retry, so when it is off no vendor call is made at all. The webhook can still complete a cancellation already in flight, which is why the state route and the webhook stay live when it is off. A paused attempt sends its message back without touching the store, so the marker is not refreshed: after 10 minutes the record reads `active`, and the attempts resume once the flag is on, as long as receives are left (section 3).

After the first deploy to an environment, the team that owns the feature enters the two secret values and registers the webhook URL with the vendor. Until then the secret cannot be read, so the webhook answers 500, cancel answers 500 where the flag is on, and nothing is written. Code reaches prod with the flag off; the launch there is these two steps and a one-line flag change through the same pipeline and approvals.

Switching the flag off takes the same route, so it is not instant. In an emergency, a person with access to prod sets `CANCELLATION_ENABLED` to `false` directly in the function's configuration. Lambda uses the previous configuration until the update completes and the new one from then on. The same change is then committed, because the next deploy would otherwise turn the flag back on.

### Running without an account

`terraform validate` needs no credentials and no package: run `terraform init -backend=false`, then validate. `terraform plan` needs a backend and provider credentials. To produce a plan with no AWS account, a throwaway override file that is not committed switches the backend to local and sets the provider's `skip_credentials_validation`, `skip_requesting_account_id` and `skip_metadata_api_check`, with dummy credentials in the environment. The committed configuration contains none of this.

### Pipeline

The workflow runs on GitHub Actions. A pull request builds the package and runs the unit tests, `terraform fmt -check` and `terraform validate`, none of which need cloud access. The build is there to catch a broken package before the merge; the other checks do not use it. Tests and the build run with uv on Python 3.14, pinned in `.python-version`.

A merge to `main` runs the unit tests again, so that nothing reaches an environment untested even when a commit is pushed to `main` directly, then builds the package once and promotes that same package through dev, staging and prod in order. For each environment a plan job runs `terraform plan -out` and shows the plan in the job summary, and an apply job then applies exactly that saved plan. The package and the plan file travel between jobs as workflow artifacts and are restored to the same paths. An environment's plan starts only after the previous environment's apply job succeeded.

After `terraform apply`, the apply job sends two HTTP requests to the environment's API through the gateway, the way a client would:

1. `GET /subscriptions/check/cancellation` without an `Authorization` header must answer 401 with the gateway's own body, `{"message": "Unauthorized"}`. This proves the route exists and the JWT authorizer is attached. Without the authorizer the function itself would answer, with an `error` field instead.
2. `POST /webhooks/billing/cancellation` without a signature must answer with the function's own JSON, an object with an `error` field: 401 `invalid_signature` once the secret has values, 500 `internal_error` before. This proves the request reaches the function through the gateway and that the API may invoke it. The 401 also proves the function can read the secret and use its key.

Neither request touches data or the vendor, so the check is safe in prod and works with the flag off. If an answer is anything else, the job fails and the next environment does not start. Each request is sent once, and bodies are compared as parsed JSON, not as text.

The plan job references no GitHub environment, because a job that references an environment with reviewers does not start until it is approved. The apply job runs in the GitHub environment `dev`, `staging` or `prod`. `staging` and `prod` have required reviewers, who see the plan before approving, and every environment accepts deployments only from `main`. Required reviewers need a public repository or an Enterprise plan.

Runs on `main` share one `concurrency` group with `cancel-in-progress: false`, so that deploy runs do not overlap; pull-request runs are outside the group. At most one run is in progress and at most one waits behind it; a newer run replaces the waiting one. To let a newer commit through, such as a revert, a reviewer rejects the run that is waiting for approval. How a run waiting for approval interacts with the group is not documented, so it is checked on the first real run.

A bad deploy is rolled back by reverting the commit, which goes through the same pipeline. The first release is the exception: reverting it would delete the secret, its key and the log group. The release that adds the retry queue is a second exception: reverting it would delete both queues, with every cancellation still waiting in them. There the flag is switched off instead and the fault is fixed by a further commit. The key, the secret and both queues carry `prevent_destroy`, which blocks a change that would delete or replace them while they stay in the configuration, such as a rename. A revert removes them along with the setting, so it does not stop one; that is why the rule against reverting stays. Removing an environment on purpose with `terraform destroy` starts by removing the setting.

### Credentials

The workflow uses OIDC only and stores no cloud keys. Its permissions are `contents: read` for every job and `id-token: write` only for the plan and apply jobs. It uses `actions/checkout@v7`, `aws-actions/configure-aws-credentials@v6.3.2`, `hashicorp/setup-terraform@v4` with Terraform 1.17.2, `astral-sh/setup-uv@v10.4.1` with uv 0.13.10, `actions/upload-artifact@v7` and `actions/download-artifact@v8`.

The plan roles' ARNs are the repository variables `PLAN_ROLE_ARN_DEV`, `PLAN_ROLE_ARN_STAGING` and `PLAN_ROLE_ARN_PROD`, because the plan job references no environment. The deploy role's ARN is the variable `DEPLOY_ROLE_ARN` of each GitHub environment. The region is the repository variable `AWS_REGION`. The API's base URL for the check after apply is the variable `API_BASE_URL` of each GitHub environment.

Each environment has two roles. The plan role trusts `sub = repo:<org>@<org_id>/<repo>@<repo_id>:ref:refs/heads/main`. It cannot change infrastructure: it reads, and writes only the state lock file. Both roles cover every service the module manages, which with the retry includes SQS queues and Lambda event source mappings: the deploy role creates, configures, tags and deletes them, the plan role reads them. The deploy role trusts `sub = repo:<org>@<org_id>/<repo>@<repo_id>:environment:<environment>`. Both require `aud = sts.amazonaws.com`. Repositories created after 15 July 2026 carry these immutable IDs in the subject. The documentation shows that form only for branch subjects, so the platform owner reads the exact environment subject from a real token when setting the trust policies.

## 8. Test plan

Tests run with pytest on `moto`, which evaluates condition expressions. Nothing waits: the clock, sleep, the random pause and the vendor timeout are parameters that tests set, and the test clock advances between requests.

The vendor client is tested against a local HTTP stub server and counts requests at the stub. The routes are tested with a fake that replaces the whole vendor client and returns one chosen outcome, so a "vendor call" there is one call of the client. The fake can run a hook before it answers; the hook produces races by calling the webhook handler, or a second cancel, during the first cancel's vendor call. Store failures and the count of store requests come from a botocore event hook on the named operation. The same kind of hook, set on the marker write, runs the webhook handler between the read and the marker write. The routes send to a fake retry queue that records each send and can fail, because moto keeps a message hidden for its queue's delay in real time; the real queue client is tested on a moto queue without a delay, and the retry is tested with SQS events built from AWS's sample event.

"Unchanged" means the whole record equals a snapshot taken before the request.

Module-level unit tests of the logger, the store, the secret cache, the retry queue client, request dispatch and the entry point exist in addition to the tables below and are not listed here.

### Vendor client

| Case | Expected outcome | Requests |
|---|---|---|
| 200 | Confirmed; the request carries the bearer key and no body | 1 |
| 500, 500, 200 | Confirmed; two sleeps, at most 0.5 s and at most 1.0 s | 3 |
| 503 on every attempt | Unknown; no sleep after the last attempt | 3 |
| Slower than the timeout on every attempt | Unknown | 3 |
| Connection refused on every attempt | Unknown, after two sleeps | none arrive |
| 429, then 200; and 408, then 200 | Confirmed | 2 |
| The connection is closed before a status line arrives, then 200; and a malformed status line, then 200 | Confirmed | 2 |
| 400 | Refused | 1 |
| 401; and 403 | Key invalid | 1 |
| Slower than the timeout, then 400; and 503, then 401 | Unknown; no third attempt | 2 |
| 302 pointing at another path, on every attempt | Unknown; the other path is never requested | 3 |
| A `vendor_id` containing `/`, `?` and a space | Confirmed; the stub receives one percent-encoded path segment | 1 |

### Cancel route

| Case | Response | Vendor calls | Record afterwards |
|---|---|---|---|
| Active record, vendor confirms | 200 `cancelled` | 1 | `cancelled`, `cancelled_at` set |
| Active record, vendor outcome unknown | 202 `pending` | 1 | `active`, marker set |
| Active record, vendor refuses | 502 `vendor_rejected` | 1 | `active`, marker removed, `cancel_refused_at` set |
| Vendor refuses, then a second cancel that the vendor confirms | 502, then 200 `cancelled` | 2 in total | `cancelled`; `cancel_refused_at` from the first request is kept |
| Active record, vendor key invalid | 500 `internal_error` | 1 | `active`, marker removed, no `cancel_refused_at` |
| Already cancelled, marker still present | 200 `cancelled` | 0 | Unchanged |
| Marker 29 s old | 202 `pending` | 0 | Unchanged; one retry message |
| Marker 30 s old, vendor outcome unknown | 202 `pending` | 1 | `active`, marker replaced by the new one |
| A second cancel issued during the first one's vendor call | Second: 202 `pending` | 1 in total | Marker from the first request; two retry messages |
| Webhook handled between the read and the marker write | 200 `cancelled` | 0 | As the webhook left it |
| Webhook handled during the vendor call, vendor then confirms | 200 `cancelled` | 1 | As the webhook left it, `cancelled_at` included |
| Webhook handled during the vendor call, vendor then refuses | 200 `cancelled` | 1 | Still `cancelled`, no `cancel_refused_at` |
| Webhook handled during the vendor call, vendor outcome unknown (cancel does not read the record again) | 202 `pending` | 1 | As the webhook left it; the state route then answers `cancelled` |
| Record missing; record owned by someone else | Identical 404 `not_found` | 0 | Unchanged |
| Record without `vendor_id` owned by someone else; and a cancelled one without `vendor_id` | The same 404 `not_found` as for a missing record; and 200 `cancelled` | 0 | Unchanged |
| No `sub` claim | 401 `unauthorized` | 0 | Unchanged |
| Flag off | 403 `feature_disabled` | 0 | Unchanged; the store received no request |
| `status` is an unknown value | 409 `not_cancellable` | 0 | Unchanged |
| The record read fails | 500 `internal_error` | 0 | Unchanged |
| Active record without `vendor_id`; and with an empty one | 500 `internal_error` | 0 | Unchanged |
| Secret unreadable; and `vendor_api_key` empty | 500 `internal_error` | 0 | Unchanged |
| The marker write fails | 500 `internal_error` | 0 | Unchanged |
| Vendor confirms, then our write fails | 202 `pending` | 1 | `active`, marker kept |
| Vendor refuses, then the refusal write fails | 202 `pending` | 1 | `active`, marker kept |
| The vendor call raises an unexpected error | 202 `pending` | 1 | `active`, marker kept |
| Active record, for each vendor outcome | As above | 1 | As above; one retry message, already sent when the vendor is called |
| The retry message cannot be sent, vendor confirms; and vendor outcome unknown | 200 `cancelled`; and 202 `pending`, with `retry_not_scheduled` logged | 1 | As above |
| The retry message cannot be sent, marker 29 s old | 202 `pending`, with `retry_not_scheduled` logged | 0 | Unchanged |

A request that ends before its marker write, or finds the record `cancelled`, missing, not the caller's or not `active`, sends no retry message.

### Retry

An attempt is one delivery of one message. "Done" is an empty `batchItemFailures`; "again" names the message.

| Case | Answer | Vendor calls | Record afterwards |
|---|---|---|---|
| Vendor confirms | Done | 1 | `cancelled`, `cancelled_at` set, fresh marker |
| Vendor refuses | Done; the log line carries `receive_count` | 1 | `active`, marker removed, `cancel_refused_at` set |
| Vendor key invalid | Done | 1 | `active`, marker removed, no `cancel_refused_at` |
| Vendor outcome unknown | Again | 1 | `active`, fresh marker; the state route answers `pending` |
| Record missing; cancelled; not `active`; and without a marker | Done | 0 | Unchanged; one store read only |
| A refusal between the read and the marker refresh | Done | 0 | No marker |
| A webhook between the read and the marker refresh | Done | 0 | `cancelled`, the old marker kept |
| Record without `vendor_id` | Again; error logged | 0 | Unchanged; the secret is not read |
| Marker 29 s old | Again | 0 | Unchanged |
| Flag off, then on | Again, then done | 0, then 1 | Unchanged, then `cancelled` |
| Marker a day old, as after a redrive | Done | 1 | `cancelled` |
| The read, the marker refresh, or the write after a confirmation, a refusal or an invalid key fails | Again; `retry_failed` logged | 0 or 1 | — |
| Vendor confirms, then the write fails; the next attempt | Again, then done | 2 in total | `cancelled` |
| Secret unreadable | Again | 0 | Fresh marker; the state route answers `pending` |
| The vendor call raises an unexpected error | Again; only the class name logged | 1 | Fresh marker |
| Body not JSON, not an object, with another field name, or empty | Again; `retry_failed` logged | 0 | No store request |
| Two messages in one batch, one settled and one unknown | Only the unknown one named | 1 | — |

### State route

| Case | Response |
|---|---|
| Active, no marker; and the same with `cancel_refused_at` set | 200 `active` |
| Marker 599 s old | 200 `pending` |
| Marker 600 s old | 200 `active` |
| Cancelled; and cancelled with a fresh marker | 200 `cancelled` |
| Record missing; owned by someone else | Identical 404 `not_found` |
| The record read fails | 500 `internal_error` |
| No `sub` claim | 401 `unauthorized` |
| `status` is an unknown value | 409 `not_cancellable` |
| Active record without `vendor_id` | 200 `active` |
| Flag off | Answers as above |

### Webhook route

| Case | Response | Record afterwards |
|---|---|---|
| Valid signature, active record | 200 | `cancelled`, `cancelled_at` set |
| The same delivery again | 200 | Unchanged, `cancelled_at` included |
| Signature header missing; signature wrong | 401 `invalid_signature` | Unchanged; the store received no request |
| Correct HMAC in upper-case hex | 401 `invalid_signature` | Unchanged |
| Signature header with a non-ASCII character | 401 `invalid_signature` | Unchanged; the store received no request |
| Base64-encoded body whose JSON contains extra spaces and newlines | 200; the signature is checked over the decoded bytes | `cancelled` |
| Valid signature, body not JSON; body JSON but not an object; `vendorId` missing; and `vendorId` empty | 400 `bad_request` | Unchanged |
| Valid signature, unknown `vendorId` | 200 | No record created; the log line carries the `vendor_id` |
| Valid signature, record with an unknown `status` | 200 | Unchanged |
| Record deleted between the index query and the write | 200 | No record created |
| Valid signature, two records with this `vendorId` | 500 `internal_error` | Both unchanged |
| Secret unreadable; and signing key empty | 500 `internal_error` | Unchanged |
| The index query fails | 500 `internal_error` | Unchanged |
| The store write fails | 500 `internal_error` | Unchanged |
| Flag off | 200 | `cancelled` |

### Across routes

| Case | Expected |
|---|---|
| The brief's scenario with the real vendor client and a shortened timeout: the stub is slower than the timeout on all three attempts, then the webhook arrives, then the state route is asked | Cancel answers 202, the webhook 200, the state route `cancelled` |
| The same three timeouts and no webhook; the message cancel sent to a moto queue is delivered through the entry point 5 minutes later, and the vendor confirms | Cancel answers 202, the attempt is done, the state route `cancelled` |
| Logs captured over a cancel and a webhook | Every line has an `event` and a request ID; none contains a user ID, token, signature, secret value, request body or vendor response body |

### Not unit-tested

JWT validation is done by the gateway and cannot be unit-tested in the function. It is checked in the plan output instead: both user routes must show the JWT authorizer and the webhook route must show none.

The check after apply is a workflow step and runs only against a real account.

A run in LocalStack with shortened settings (README) showed the mapping delivering the messages, the partial batch response bringing a message back, the dead-letter queue taking it after the last receive, and the flag pausing the retry. What still needs an account is that the role's SQS permissions suffice without any KMS permission, and the real 300 seconds and 288 receives. The settings are checked in the plan output: `ReportBatchItemFailures`, batch size, maximum concurrency, delay, visibility timeout and both retention periods. The redrive count is known only after apply, so it is read from one render of the module against a mocked provider with `terraform test`.

## Non-goals and known limits

- **Lost confirmation.** If the vendor cancelled and both its reply and its webhook were lost, the retry finds out. Once its attempts run out, or after an invalid key has ended them by removing the marker, the record stays `active` until the user tries again. A message moved back from the dead-letter queue resumes, but one ended by an invalid key does not, because its marker is gone. The fix is a periodic reconciliation with the vendor. It is not built.
- **A retry without backoff, alarm or notification.** The interval is a fixed 5 minutes, and every request that leaves a marker sends its own message, so during a vendor outage several messages for one subscription may run; at most five attempts run at a time. A message that runs out of attempts waits in the dead-letter queue unseen, and a refusal the retry meets reaches the user only through the state route. While the flag is off, the record reads `active` after 10 minutes although the attempts resume when it is on, and `pending` also lapses early when attempts keep failing before their marker write. A cancellation whose retry message could not be sent lapses after 10 minutes as before, with `retry_not_scheduled` logged. The fixes are backoff, an alarm on the dead-letter queue and a notification to the user. They are not built.
- **No alarms.** An invalid vendor key fails every cancellation until someone notices. The fix is metric filters with alarms on `vendor_key_invalid` and `retry_not_scheduled`, and an alarm on the dead-letter queue's `ApproximateNumberOfMessagesVisible`. `outcome_unknown` is logged on every retry attempt, so it suits a rate, not a count. They are not built.
- **One function and one role for all routes and the retry.** The webhook route is public and shares the function and its role with the user routes and the retry, so a flood of forged requests competes with real users for capacity, and the public path runs with the same permissions. The signature is checked before any store access. The fix is a separate webhook function with its own limits.
- **No replay window.** A replayed webhook is harmless only because `cancelled` is terminal (A5). If subscriptions could be reactivated under the same `vendor_id`, the signed message would need a timestamp.
