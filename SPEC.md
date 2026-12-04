# Spec: self-service subscription cancellation

A logged-in user can cancel their own subscription. One Python Lambda function behind an API Gateway HTTP API serves three routes: cancel, a state route the frontend polls, and the billing vendor's webhook. One function is the simplest design that works. Cancel first writes a marker, a timestamp on the subscription record, queues a retry and then calls the vendor.

![Cancellation flow: request, marker, vendor call and the three outcomes](docs/spec-flow.svg)

Sections 1–8 follow the brief's eight points. This file is the source of truth; `ARCHITECTURE.md` holds the exact expressions, settings and test tables.

## State model

The marker is the attribute `cancel_requested_at`, written before the vendor is called. `status` changes only when the vendor confirms, because other services read this table. The user routes report a derived state:

- `cancelled`: `status` is `cancelled`. Terminal, whatever the marker says.
- `pending`: `status` is `active` and the marker is under 10 minutes old, which covers the brief's "a few minutes" for the webhook.
- `active`: `status` is `active` with no such marker.

A cancel request calls the vendor only if the marker is absent or at least 30 seconds old. The function's timeout is 25 seconds, so one request has ended before the next may call the vendor. The marker thus does three jobs: for 30 seconds it blocks a second vendor call, for 10 minutes it makes the state read `pending`, and while it is there the retry goes on.

## Assumptions

- **A1.** Subscriptions are in an existing DynamoDB table (the store), indexed by `vendor_id` and encrypted with an existing customer managed KMS key. `vendor_id` is unique per subscription and does not change once set, although the index enforces neither.
- **A2.** The frontend knows the subscription ID.
- **A3.** JWTs are RS256 access tokens whose `sub` is the owner's user ID and whose `aud` the issuer puts only into access tokens. The issuer's discovery document points at the existing JWKS endpoint.
- **A4.** The vendor takes a bearer API key. 2xx means cancelled, also when it already was, so a repeated call is safe. A normal answer arrives within 5 seconds.
- **A5.** The webhook carries a `vendorId` and the lowercase hex HMAC-SHA256 of the raw body in `X-Signature`, is sent only to confirm a cancellation, and is redelivered until it gets a 2xx. A cancelled subscription is never reactivated.
- **A6.** Each environment has the HTTP API, a Terraform state store, a GitHub OIDC provider and the pipeline's roles.

## 1. API contract

The user routes take no body and require `Authorization: Bearer <JWT>`. They answer `{"state": "active" | "pending" | "cancelled"}` or `{"error": "<code>"}`. A 401 for a bad token comes from the gateway with its own body; a token without `sub` gets 401 `unauthorized` from the function.

| `POST /subscriptions/{subscriptionId}/cancel` | Response | Frontend |
|---|---|---|
| Vendor confirmed, or the subscription is cancelled already, or a write finds that the webhook cancelled it meanwhile, whatever the vendor answered | 200 `cancelled` | Show as cancelled |
| Vendor outcome unknown, for example a timeout or 5xx on every attempt (section 3) | 202 `pending` | Show "in progress"; poll the state route every 3 seconds; offer "try again" after 30 seconds. The retry goes on if the user leaves |
| A marker under 30 seconds old exists | 202 `pending` | As above |
| A store error or any other unexpected error after the marker | 202 `pending` | As above |
| Vendor refused | 502 `vendor_rejected` | Point to support |
| Feature flag off | 403 `feature_disabled` | "Not available now" |
| JWT missing, invalid or expired | 401 | Re-authenticate |
| Unknown subscription, or someone else's | 404 `not_found` | Generic error |
| `status` is neither `active` nor `cancelled` | 409 `not_cancellable` | Generic error |
| A failure of ours before the marker, or an invalid vendor API key | 500 `internal_error` | "Try again later" |

`GET /subscriptions/{subscriptionId}/cancellation` answers 200 with the derived state, or the same 401, 404, 409 and 500. If the gateway itself answers cancel with an error or a timeout (its body has `message`, not `error`), the frontend asks this route before offering a retry.

`POST /webhooks/billing/cancellation` answers 200 `{"received": true}` for a valid signature, also for a repeat or an unknown `vendorId`, because a non-2xx would only be redelivered. A bad signature gets 401 and a malformed body 400. An unavailable secret or store, or two records with the same `vendorId`, gets 500, so that the vendor redelivers.

## 2. Auth

The gateway's built-in JWT authorizer guards both user routes. It takes the keys from the issuer's JWKS endpoint, verifies the RSA signature and checks `iss`, `aud`, `exp`, `nbf` and `iat`. An unauthenticated request gets 401 from the gateway and never reaches the function. Enforcement is at the gateway and not in the function, because a managed authorizer needs no token-handling code of ours.

The function checks ownership: `sub` must equal the record's `owner_user_id`. A wrong owner gets the same 404 as a missing record, so the existence of another user's subscription does not leak. The webhook has no authorizer; the function verifies the HMAC over the raw body in constant time before it touches the store.

## 3. Vendor call and failure handling

The function calls `POST /v1/subscriptions/{vendorId}/cancel` with a 5 second timeout, at most 3 times, pausing a random time of up to 0.5 seconds before the second attempt and up to 1.0 second before the third. That normally fits inside the 25 second function timeout.

- 2xx: confirmed.
- Timeout, connection error, 408, 429, 5xx or any other status outside 2xx and 4xx: temporary, retried. A 5xx is never a refusal, because it does not prove that nothing happened at the vendor.
- 401 or 403 on the first attempt: our API key is invalid. Not retried; the marker is removed, an error is logged and the answer is 500.
- Any other 4xx on the first attempt: refused. Not retried.
- 401, 403 or any other 4xx after a temporary attempt: unknown and not retried, because the earlier call may still be running at the vendor.

The outcome is also unknown when every attempt was temporary. With an unknown outcome nothing more is written and the subscription is `pending`: still `active` for other services, with the marker set. That is its state after a vendor timeout, until the webhook confirms, the retry or a later cancel request settles it, or the retry runs out and the marker expires.

**Background retry.** Every cancel request that leaves the record active with a marker queues an SQS message before it calls the vendor, so the retry exists even if the request is cut off. Every 5 minutes the same function reads the record; unless it is `cancelled`, gone, not `active` or without a marker, it writes a new marker and calls the vendor as above. Only a confirmation, a refusal or an invalid key ends the attempts. After 288 receives, about 24 hours, SQS moves the message to a dead-letter queue.

## 4. Idempotency

Every write is a conditional update that requires `status` to be `active`, so no write can create a record or change a cancelled one. Cancel writes the marker before it calls the vendor, and only if no marker is younger than 30 seconds. A retry attempt writes its marker only over an existing one at least 30 seconds old, so it never brings back a marker that a refusal removed. No idempotency key is needed, because the subscription ID identifies the operation. Once the marker is written, a store error or any other unexpected error is answered with 202 and not 500, because the vendor may already have cancelled. Several retry messages for one subscription are harmless, because the marker allows one vendor call at a time and A4 makes a repeat safe.

| Brief's case | Why it is safe |
|---|---|
| Duplicate webhook | The second write fails its condition; nothing changes |
| Duplicate frontend retry | While a marker under 30 seconds old exists, or once the record is cancelled, it is answered from the record without a vendor call, and only one of two simultaneous requests can write the marker. Otherwise it calls the vendor again, which A4 makes safe |
| Sync success and webhook, in either order | Whichever write comes second fails its condition, so `cancelled` is never overwritten |

## 5. Data model and encryption

No new table is added. The existing subscription record (`subscription_id`, `owner_user_id`, `vendor_id`, `status`) gains three attributes, all epoch seconds:

| Attribute | Written |
|---|---|
| `cancel_requested_at` | Before each vendor call |
| `cancelled_at` | Together with `status` becoming `cancelled` |
| `cancel_refused_at` | When the vendor refuses, in the write that removes the marker |

The record thus shows a confirmation, a refusal, and an unknown outcome as a marker that stays.

DynamoDB encrypts the whole record at rest with the table's existing KMS key; a subset of attributes cannot be encrypted server-side. The vendor API key and the webhook signing key are in one Secrets Manager secret per environment, encrypted with a new customer managed KMS key that this feature adds, so that reading the secret takes permission on both the secret and its key. Logs never contain user IDs, tokens, signatures, secret values or request and response bodies; the one field logged from a body is the webhook's `vendorId`.

## 6. Access control

The function's role has one inline policy with exactly these statements, and no managed policy:

| Action | Resource |
|---|---|
| `dynamodb:GetItem`, `dynamodb:UpdateItem` | The subscriptions table |
| `dynamodb:Query` | The `vendor_id` index only |
| `kms:Decrypt` | The table's key, only via DynamoDB (`kms:ViaService`) |
| `secretsmanager:GetSecretValue` | This function's secret |
| `kms:Decrypt` | The secret's key, only via Secrets Manager (`kms:ViaService`) |
| `sqs:SendMessage` | This function's retry queue |
| `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes` | The same queue, which Lambda reads for the function |
| `logs:CreateLogStream`, `logs:PutLogEvents` | The log streams of this function's log group |

It can read and update single subscription records, find one by `vendor_id`, read its own secret, use its own retry queue, and decrypt only through those two services. It cannot delete or scan, encrypt, call KMS directly, or reach any other table, key, secret or queue.

## 7. Infrastructure as code and promotion

A Terraform module, called from one folder per environment, adds the function and its log group, the role and policy above, a KMS key, the secret encrypted with it, the retry queue, its dead-letter queue and the event source mapping, and on the existing HTTP API the JWT authorizer, a Lambda integration, the three routes and the invoke permission. The secret is created empty, so its values never reach code or Terraform state; they are entered by hand after the first deploy.

The feature flag is an environment variable of the function: on in dev and staging, off in prod. It gates cancel and pauses the retry, so with the flag off no vendor call is made; the webhook still completes a cancellation in flight. In an emergency it is switched off directly on the function, and the change is then committed.

A pull request runs the unit tests, `terraform fmt -check` and `terraform validate`. A merge to `main` runs the unit tests again, builds the package once and deploys it to dev, staging and prod in order. Each environment applies exactly the plan that was saved, so that what was reviewed is what runs, and in staging and prod a reviewer approves it first. After each apply, two requests through the gateway check that the state route rejects a call without a token and that the webhook reaches the function; if they fail, the next environment does not start. The workflow uses GitHub OIDC and stores no cloud keys. A bad deploy is rolled back by reverting the commit. The first release and the one that adds the retry queue are the exceptions, because reverting them would delete the secret and its key, or the queues with waiting cancellations; there the flag is switched off instead. `prevent_destroy` guards those resources only while they stay in the configuration, so it does not stop a revert.

## 8. Test plan

Unit tests run with pytest on `moto`, which evaluates the write conditions; a fake vendor that runs a hook during its call, and a store hook on the marker write, produce the races. `ARCHITECTURE.md` lists the test cases with their expected results. These must exist:

- **Vendor call:** each outcome; a retry that succeeds; three failures; a timeout; a refusal after a timeout is unknown.
- **Cancel:** confirmed; unknown gives 202; refused gives 502 and `cancel_refused_at`; invalid key gives 500; already cancelled; a marker 29 and 30 seconds old; wrong owner and missing record answer identically; flag off; a store failure before and after the marker.
- **Races:** a second cancel request during the first one's vendor call; the webhook before the marker write, and during the vendor call before a confirmation and before a refusal.
- **Retry:** cancel queues the message before the vendor call; each outcome; a settled record ends with no vendor call; a fresh marker waits; flag off pauses; a failure tries again with a fresh marker.
- **Webhook:** valid; delivered twice; bad signature; unknown `vendorId`; store failure.
- **State and end to end:** each derived state at the 10 minute boundary; the brief's scenario, where three timeouts give 202, the webhook arrives and the state route says `cancelled`; and the same without a webhook, completed by the retry.

JWT validation belongs to the gateway; the plan output must show the authorizer on both user routes and none on the webhook, and the retry mapping with `ReportBatchItemFailures`.

## Non-goals and known limits

- If the vendor cancelled and both its reply and its webhook were lost, the record stays `active` once the retry has run out or met an invalid key, until the user tries again. Fix: a periodic reconciliation.
- The retry has no backoff, each request that leaves a marker queues its own message, a message that runs out waits unseen in the dead-letter queue, and a refusal the retry meets reaches the user only through the state route. While the flag is off, the record reads `active` after 10 minutes, and a pause of over a day moves the waiting messages to the dead-letter queue. A cancellation whose message could not be sent lapses after 10 minutes. Fix: backoff, an alarm and a notification.
- There are no alarms, and one function and role serve all three routes and the retry. Fix: alarms on the logged failures, and a separate webhook function.

None of these fixes is built.
