# Self-service subscription cancellation

A logged-in user can cancel their own subscription without contacting support. One Python 3.14 Lambda function behind an existing API Gateway HTTP API serves three routes: cancel, a state route the frontend polls, and the billing vendor's webhook. Cancel writes a marker on the subscription record before it calls the vendor, so a vendor timeout leaves the subscription `pending` until the webhook or a later request settles it, or until the marker is 10 minutes old.

The spec is meant to be read as [docs/SPEC.pdf](docs/SPEC.pdf), and the exact names, expressions, settings and test cases as [docs/ARCHITECTURE.pdf](docs/ARCHITECTURE.pdf); [SPEC.md](SPEC.md) and [ARCHITECTURE.md](ARCHITECTURE.md) are their sources, and the spec is the source of truth. Decisions were made before any code was written, and each implementation step was verified before it was committed. The agent worked under my standing rules: no decision without my approval, a reviewed plan before any code, and one small step at a time, each shown to me before it was committed. Beyond the prompts, it follows my saved setup: standing instructions and memory hold my rules, guidelines and earlier decisions, and review skills run the plan audits. That setup does not appear in the transcript. Together with a detailed spec and a plan that settled the open questions first, it is why the build mostly needed short approvals. Every run on `main` is red, because no AWS account or repository variables are set up for this repository ([CI/CD pipeline](#cicd-pipeline)).

![Cancellation flow: request, marker, vendor call and the three outcomes](docs/spec-flow.svg)

## Deliverables

| Part of the brief | Where |
|---|---|
| Part 1: the spec | [docs/SPEC.pdf](docs/SPEC.pdf) and [docs/ARCHITECTURE.pdf](docs/ARCHITECTURE.pdf) |
| Part 2: implementation with a coding agent | `src/`, `tests/`, `infra/`, `.github/`, and the prompt transcript in [transcript/part2-implementation.txt](transcript/part2-implementation.txt) |
| Part 3: verification notes | [docs/VERIFICATION.pdf](docs/VERIFICATION.pdf) |

## Suggested reading order

1. [docs/SPEC.pdf](docs/SPEC.pdf): the decisions, from the state model and the API contract to failure handling, idempotency, access control and the test plan.
2. [src/cancellation/cancel.py](src/cancellation/cancel.py): the cancel route in the seven steps of the design, with the marker written before the vendor call, and a store error or any other unexpected error after it answered 202 instead of 500.
3. [tests/test_races.py](tests/test_races.py): a second request sent in the middle of a cancel, where each test also checks that the race really happened.
4. [infra/modules/cancellation/iam.tf](infra/modules/cancellation/iam.tf): the function's least-privilege policy, six statements with a comment on each.
5. [.github/workflows/subscription-cancellation.yml](.github/workflows/subscription-cancellation.yml): the pull request checks, and on `main` one build promoted through dev, staging and prod with OIDC and a wiring check after each apply.
6. [docs/VERIFICATION.pdf](docs/VERIFICATION.pdf): how the agent's output was checked.

## Repository structure

| Path | Contents |
|---|---|
| `src/handler.py` | Lambda entry point and the route table |
| `src/cancellation/` | The three routes, request dispatch, store, secret cache, vendor client and JSON logging |
| `tests/` | Unit tests with pytest on `moto`, and a local HTTP stub that plays the vendor |
| `scripts/build.sh` | Builds the deployment package `build/function.zip` |
| `scripts/post-deploy-check.sh` | The wiring check that runs after each apply |
| `infra/modules/cancellation/` | Terraform module with every resource the feature adds |
| `infra/envs/dev`, `staging`, `prod` | One folder per environment: provider, S3 backend and the module call with that environment's values |
| `.github/workflows/` | Pull request checks and the deployment pipeline |
| `docs/` | The PDF renderings and the flow diagram used in SPEC.md |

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

The plan adds 13 resources in each environment. Override files are in `.gitignore`.

## CI/CD pipeline

Pull requests run checks: unit tests, the package build, and Terraform formatting and validation for all three environments. A push to `main` builds the package once and promotes it through dev, staging and prod in order. For each environment a plan job saves a plan, an apply job in the matching GitHub environment applies exactly that plan, and the wiring check must pass before the next environment starts. The workflow authenticates with GitHub OIDC and stores no cloud keys. Details are in [ARCHITECTURE.md, Pipeline](ARCHITECTURE.md#pipeline) and [Credentials](ARCHITECTURE.md#credentials).

On `main`, `build` passes, `plan-dev` stops in its `configure-aws-credentials` step on the missing `aws-region` input, and the later jobs are skipped. The runs for [54df2f2](https://github.com/AndriKls/subscription-cancellation/actions/runs/47158150085) and [68bde63](https://github.com/AndriKls/subscription-cancellation/actions/runs/47161808675) show this. The pull request checks ran on GitHub in the trial pull request [#1](https://github.com/AndriKls/subscription-cancellation/pull/1), where `checks` [passed](https://github.com/AndriKls/subscription-cancellation/actions/runs/47162985572) and every deployment job was skipped; it was closed without merging.

## Deployment prerequisites

The values in `infra/envs/*/main.tf` and `backend.tf` for resources that already exist are placeholders in the right format. A real deploy needs the following, all outside this repository:

- **AWS, per environment:** the subscriptions table with its `vendor_id` index and KMS key, the HTTP API with a stage that deploys changes automatically, an S3 bucket for Terraform state, a GitHub OIDC provider in IAM, and a plan role and a deploy role ([Assumptions A1 and A6](ARCHITECTURE.md#assumptions)). The roles belong to the platform owner, and their trust conditions are given in [Credentials](ARCHITECTURE.md#credentials). Their values replace the placeholders.
- **GitHub environments** `dev`, `staging` and `prod`, each accepting deployments only from `main`, with required reviewers on `staging` and `prod`. Required reviewers need a public repository or an Enterprise plan.
- **Variables:** `PLAN_ROLE_ARN_DEV`, `PLAN_ROLE_ARN_STAGING`, `PLAN_ROLE_ARN_PROD` and `AWS_REGION` on the repository; `DEPLOY_ROLE_ARN` and `API_BASE_URL` on each environment.
- **Branch protection on `main`:** require a pull request with a passing `checks` job, because the tests run only on pull requests and a direct push to `main` would deploy untested code.
- **Secret values after the first deploy:** the team that owns the feature enters `vendor_api_key` and `webhook_signing_key` into the environment's secret and registers the webhook URL with the vendor. Until then the webhook answers 500, and so does cancel where the flag is on.
- **Launch in prod,** where the flag is off ([Feature flag](ARCHITECTURE.md#feature-flag)), in this order:
  1. enter the two values into the prod secret;
  2. register the prod webhook URL with the vendor;
  3. set `cancellation_enabled = true` in `infra/envs/prod/main.tf` and deploy the change through the pipeline.

## Operations

- **Vendor key rotation:** create the new key at the vendor, put it in the secret, wait 5 minutes, and only then revoke the old key, because a warm function keeps the secret in memory for 5 minutes.
- **Emergency switch-off:** set `CANCELLATION_ENABLED` to `false` directly on the prod function, in the console or with the CLI repeating all five variables, because the CLI replaces the whole set; then commit the same change ([Feature flag](ARCHITECTURE.md#feature-flag)).
- **Rollback:** revert the commit through the pipeline, except after the first release, whose revert would delete the secret, its key and the log group, so there the flag is switched off instead ([Pipeline](ARCHITECTURE.md#pipeline)).
- **Failed apply or wiring check:** use *Re-run all jobs*, so that the run makes a new plan, because Terraform refuses a saved plan once an apply has changed the state.
