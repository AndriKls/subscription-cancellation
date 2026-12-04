# Self-service subscription cancellation

A logged-in user can cancel their own subscription without contacting support. One Python 3.14 Lambda function behind an existing API Gateway HTTP API serves three routes: cancel, a state route the frontend polls, and the billing vendor's webhook. The same function reads a retry queue. Cancel writes a marker on the subscription record and queues a retry before it calls the vendor, so a vendor timeout leaves the subscription `pending` until the webhook, the retry or a later request settles it.

The spec is meant to be read as [docs/SPEC.pdf](docs/SPEC.pdf), and the exact names, expressions, settings and test cases as [docs/ARCHITECTURE.pdf](docs/ARCHITECTURE.pdf); [SPEC.md](SPEC.md) and [ARCHITECTURE.md](ARCHITECTURE.md) are their sources, and the spec is the source of truth. Decisions were made before any code was written, and each implementation step was verified before it was committed. The agent worked under my standing rules: no decision without my approval, a reviewed plan before any code, and one small step at a time, each shown to me before it was committed. Beyond the prompts, it follows my saved setup: standing instructions and memory hold my rules, guidelines and earlier decisions, and review skills run the plan audits. That setup does not appear in the transcript. Together with a detailed spec and a plan that settled the open questions first, it is why the build mostly needed short approvals. After the build was finished, I reviewed the result once more and added a background retry for unknown vendor outcomes as a follow-up change. A user who pressed cancel wants the subscription cancelled, so an unknown outcome is now tried again until the vendor answers, for up to about 24 hours, instead of lapsing after 10 minutes. I ran it end to end in LocalStack with the real deployment package ([Running the retry in LocalStack](#running-the-retry-in-localstack)). Every run on `main` is red, because no AWS account or repository variables are set up for this repository ([CI/CD pipeline](#cicd-pipeline)).

![Cancellation flow: request, marker, vendor call and the three outcomes](docs/spec-flow.svg)

## Deliverables

| Part of the brief | Where |
|---|---|
| Part 1: the spec | [docs/SPEC.pdf](docs/SPEC.pdf) and [docs/ARCHITECTURE.pdf](docs/ARCHITECTURE.pdf) |
| Part 2: implementation with a coding agent | `src/`, `tests/`, `infra/`, `.github/`, and the prompt transcript in [transcript/part2-implementation.txt](transcript/part2-implementation.txt) |
| Part 3: verification notes | [docs/VERIFICATION.pdf](docs/VERIFICATION.pdf) |

## Suggested reading order

1. [docs/SPEC.pdf](docs/SPEC.pdf): the decisions, from the state model and the API contract to failure handling, idempotency, access control and the test plan.
2. [src/cancellation/cancel.py](src/cancellation/cancel.py): the cancel route in the seven steps of the design, with the marker written and the retry queued before the vendor call, and a store error or any other unexpected error after it answered 202 instead of 500. [src/cancellation/retry.py](src/cancellation/retry.py) is the background retry.
3. [tests/test_races.py](tests/test_races.py): a second request sent in the middle of a cancel, where each test also checks that the race really happened.
4. [infra/modules/cancellation/iam.tf](infra/modules/cancellation/iam.tf): the function's least-privilege policy, eight statements with a comment on each.
5. [.github/workflows/subscription-cancellation.yml](.github/workflows/subscription-cancellation.yml): the pull request checks, and on `main` one build promoted through dev, staging and prod with OIDC and a wiring check after each apply.
6. [Running the retry in LocalStack](#running-the-retry-in-localstack): the retry on the real package, with its output.
7. [docs/VERIFICATION.pdf](docs/VERIFICATION.pdf): how the agent's output was checked.

## Repository structure

| Path | Contents |
|---|---|
| `src/handler.py` | Lambda entry point, the route table, and the hand-off of retry queue events |
| `src/cancellation/` | The three routes, the retry and its queue client, request dispatch, store, secret cache, vendor client and JSON logging |
| `tests/` | Unit tests with pytest on `moto`, and a local HTTP stub that plays the vendor |
| `scripts/build.sh` | Builds the deployment package `build/function.zip` |
| `scripts/post-deploy-check.sh` | The wiring check that runs after each apply |
| `scripts/localstack/` | The run of the background retry in LocalStack, with a stand-in vendor |
| `infra/modules/cancellation/` | Terraform module with every resource the feature adds |
| `infra/envs/dev`, `staging`, `prod` | One folder per environment: provider, S3 backend and the module call with that environment's values |
| `.github/workflows/` | Pull request checks and the deployment pipeline |
| `docs/` | The PDF renderings, the flow diagram used in SPEC.md and the output of the LocalStack run |

## Local development

The commands need Bash, zip, [uv](https://docs.astral.sh/uv/), which takes the Python version from `.python-version`, and Terraform 1.11 or later. CI uses uv 0.13.10 and Terraform 1.17.2.

Run the unit tests and build the package:

```sh
uv run pytest
scripts/build.sh
```

Check formatting and validate each environment. Validation needs neither AWS credentials nor the package:

```sh
terraform fmt -check -recursive infra
for env in dev staging prod; do
  terraform -chdir="infra/envs/$env" init -backend=false
  terraform -chdir="infra/envs/$env" validate
done
```

A plan needs a backend and credentials. Without an AWS account, a throwaway override file switches the backend to local and tells the provider not to call AWS, and dummy credentials stand in for real ones ([ARCHITECTURE.md, Running without an account](ARCHITECTURE.md#running-without-an-account)). The plan reads the package's hash, so the build comes first:

```sh
scripts/build.sh
cat > infra/envs/dev/local_override.tf <<'EOF'
terraform {
  backend "local" {}
}

provider "aws" {
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}
EOF
terraform -chdir=infra/envs/dev init -reconfigure
AWS_ACCESS_KEY_ID=dummy AWS_SECRET_ACCESS_KEY=dummy terraform -chdir=infra/envs/dev plan
rm infra/envs/dev/local_override.tf
```

The plan adds 16 resources in each environment. Override files are in `.gitignore`.

## CI/CD pipeline

Pull requests run checks: unit tests, the package build, and Terraform formatting and validation for all three environments. A push to `main` runs the unit tests again, builds the package once and promotes it through dev, staging and prod in order. For each environment a plan job saves a plan, an apply job in the matching GitHub environment applies exactly that plan, and the wiring check must pass before the next environment starts. The workflow authenticates with GitHub OIDC and stores no cloud keys. Details are in [ARCHITECTURE.md, Pipeline](ARCHITECTURE.md#pipeline) and [Credentials](ARCHITECTURE.md#credentials).

On `main`, `build` passes, `plan-dev` stops in its `configure-aws-credentials` step on the missing `aws-region` input, and the later jobs are skipped. The runs for [54df2f2](https://github.com/AndriKls/subscription-cancellation/actions/runs/47158150085) and [68bde63](https://github.com/AndriKls/subscription-cancellation/actions/runs/47161808675) show this. The pull request checks ran on GitHub in the trial pull request [#2](https://github.com/AndriKls/subscription-cancellation/pull/2), where `checks` [passed](https://github.com/AndriKls/subscription-cancellation/actions/runs/47361316541) and every deployment job was skipped; like the first trial, [#1](https://github.com/AndriKls/subscription-cancellation/pull/1), it was closed without merging.

## Running the retry in LocalStack

I also ran the background retry in LocalStack with the real deployment package on the Python 3.14 runtime, with the queues and the event source mapping set up as in `sqs.tf`, except for three values shortened for the run: a 35-second interval instead of 300, 3 receives instead of 288 and an 8-second function timeout. The retry completed a cancellation that the vendor had left unanswered, moved one the vendor never answered to the dead-letter queue, and paused and resumed with the flag. A first run with a 10-second interval showed that the interval must exceed the 30-second marker guard, which is now documented. The gateway and IAM are not part of the run: cancel is invoked with the event the HTTP API would send, and LocalStack does not enforce IAM by default.

![Output of the LocalStack run: the three cases and the function's log lines](docs/localstack-run.png)

![State after the run: the records, both queues, the function and its event source mapping](docs/localstack-state.png)

To repeat it, start LocalStack with an auth token, build the package with `scripts/build.sh`, then run `python3 scripts/localstack/vendor_stub_server.py 18080 172.17.0.1` and `uv run python scripts/localstack/run_localstack.py build/function.zip http://172.17.0.1:18080`. The stand-in vendor listens on the Docker bridge address, so that the Lambda containers reach it.

## Deployment prerequisites

The values in `infra/envs/*/main.tf` and `backend.tf` for resources that already exist are placeholders in the right format. A real deploy needs the following, all outside this repository:

- **AWS, per environment:** the subscriptions table with its `vendor_id` index and KMS key, the HTTP API with a stage that deploys changes automatically, an S3 bucket for Terraform state, a GitHub OIDC provider in IAM, and a plan role and a deploy role ([Assumptions A1 and A6](ARCHITECTURE.md#assumptions)). The roles belong to the platform owner, and their trust conditions are given in [Credentials](ARCHITECTURE.md#credentials); besides the other services, the deploy role manages SQS queues and Lambda event source mappings, and the plan role reads them. Their values replace the placeholders.
- **GitHub environments** `dev`, `staging` and `prod`, each accepting deployments only from `main`, with required reviewers on `staging` and `prod`. Required reviewers need a public repository or an Enterprise plan.
- **Variables:** `PLAN_ROLE_ARN_DEV`, `PLAN_ROLE_ARN_STAGING`, `PLAN_ROLE_ARN_PROD` and `AWS_REGION` on the repository; `DEPLOY_ROLE_ARN` and `API_BASE_URL` on each environment.
- **Branch protection on `main`:** require a pull request with a passing `checks` job, so that Terraform formatting and validation are checked before a merge. The unit tests also run on `main` before anything is built.
- **Secret values after the first deploy:** the team that owns the feature enters `vendor_api_key` and `webhook_signing_key` into the environment's secret and registers the webhook URL with the vendor. Until then the webhook answers 500, and so does cancel where the flag is on.
- **Launch in prod,** where the flag is off ([Feature flag](ARCHITECTURE.md#feature-flag)), in this order:
  1. enter the two values into the prod secret;
  2. register the prod webhook URL with the vendor;
  3. set `cancellation_enabled = true` in `infra/envs/prod/main.tf` and deploy the change through the pipeline.

## Operations

- **Vendor key rotation:** create the new key at the vendor, put it in the secret, wait 5 minutes, and only then revoke the old key, because a warm function keeps the secret in memory for 5 minutes.
- **Emergency switch-off:** set `CANCELLATION_ENABLED` to `false` directly on the prod function, in the console or with the CLI repeating all six variables, because the CLI replaces the whole set; then commit the same change ([Feature flag](ARCHITECTURE.md#feature-flag)). This also pauses the retry, so no vendor call is made at all.
- **Rollback:** revert the commit through the pipeline, except after the first release, whose revert would delete the secret, its key and the log group, and after the release that adds the retry queue, whose revert would delete the queues with the cancellations waiting in them. There the flag is switched off instead and the fault is fixed by a further commit. `prevent_destroy` on the key, the secret and both queues blocks a change that would delete or replace them while they stay in the configuration; a revert removes them along with the setting, so the rule against reverting stays ([Pipeline](ARCHITECTURE.md#pipeline)).
- **Dead-letter queue:** each message there has used its 288 receives, because its outcome stayed unknown or the flag was off for about a day. Read it in the console or with `aws sqs receive-message`, check the record and the logs, and once the cause is fixed move the messages back with a dead-letter queue redrive (`aws sqs start-message-move-task --source-arn <dead-letter queue ARN>`). The attempts resume, because the marker is still on the record; a cancellation settled meanwhile ends at once ([Background retry](ARCHITECTURE.md#background-retry)).
- **After an invalid vendor key:** a retry that met it has ended and removed its marker. Its `vendor_key_invalid` line carries `receive_count`, which marks it as a retry. Those users have to cancel again, because a message sent anew would stop at the missing marker.
- **Failed apply or wiring check:** use *Re-run all jobs*, so that the run makes a new plan, because Terraform refuses a saved plan once an apply has changed the state.
