# bedrock-api

A Terraform-deployed AWS API Gateway → Lambda proxy that fronts AWS Bedrock
with per-token authentication, rate limits, monthly request quotas, monthly
USD budgets, input/output token caps, and per-model allowlists.

The API Gateway only accepts `POST /model/{proxy+}` — any other path or
method is rejected at the edge before reaching the Lambda. Stage throttling
is 20 rps / 40 burst and the Lambda is capped at 50 reserved concurrent
executions. Tunable via [`terraform/main/`](./terraform/main/) variables.

---

## Prerequisites

| Tool | Min version | Notes |
|---|---|---|
| AWS CLI + credentials | any | `aws configure` or env vars; needs IAM access for the resources below |
| Terraform | 1.5+ | |
| Python | 3.12+ | for the admin CLI |
| pip | any | to install the CLI |

IAM permissions needed by the operator account:

- S3 and DynamoDB (bootstrap): create bucket, create table
- IAM, Lambda, API Gateway, CloudWatch Logs, Route 53, ACM (main stack)
- DynamoDB read/write on the tokens and usage tables (CLI)

---

## Deploy

### 1. Bootstrap the Terraform state backend

Applied once with local state. Creates the S3 state bucket and DynamoDB
lock table.

```bash
cd terraform/bootstrap
terraform init
terraform apply
```

Note the printed outputs (bucket name, region, table name).

### 2. Wire the remote backend for the main stack

`terraform/main/backend.tf` is a **partial** config; write this deployment's
bucket/key/lock to a `.tfbackend` file (state is per deployment account):

```bash
# From terraform/bootstrap (run once per deployment account):
terraform output -raw backend_config > ../main/primary.s3.tfbackend
```

Commit the `.tfbackend` file (it holds only bucket/table names, no secrets).

### 3. Configure variables

```bash
cd terraform/main
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars: region, name_prefix, and the per-deployment knobs
# (provisioned_concurrency, throttling_*, apigw_cloudwatch_role_already_set).
```

### 4. Apply the main stack

```bash
terraform init -reconfigure -backend-config=primary.s3.tfbackend
terraform plan
terraform apply
```

Note the `api_url` output — this is the endpoint clients call.

---

## Install the admin CLI

The `bedrock-api` admin CLI ships as a Python package in this repo. Pick
whichever installer you prefer.

### uv (recommended — isolates the CLI in its own environment)

```bash
# Install once, available on PATH everywhere:
uv tool install git+https://github.com/smarttransit-ai/bedrock-api.git

# …or run a one-off without installing:
uvx --from git+https://github.com/smarttransit-ai/bedrock-api.git bedrock-api --help
```

### pip

```bash
pip install git+https://github.com/smarttransit-ai/bedrock-api.git
```

### From a local checkout (for development on the CLI itself)

```bash
git clone https://github.com/smarttransit-ai/bedrock-api.git
cd bedrock-api
pip install -e ".[dev]"   # adds pytest, ruff, moto, httpx
```

Pin to a specific commit or tag with `...bedrock-api.git@<commit-or-tag>`.
Verify in any terminal:

```bash
bedrock-api --help
```

Global flags (can also be set via `AWS_REGION` / `AWS_DEFAULT_REGION`):

```
--region         AWS region (default: us-east-1)
--table-prefix   DynamoDB table prefix (default: bedrock-api)
```

---

## Issue your first token

```bash
# Override the $200/month default budget and restrict to two models
bedrock-api issue alice \
  --budget 10.00 \
  --models us.anthropic.claude-sonnet-4-6,us.anthropic.claude-haiku-4-5-20251001-v1:0 \
  --note "grad student"
```

`--budget` defaults to **$200/month** if you don't pass it. Other limits
(`--rps`, `--monthly-requests`, `--max-input-tokens`, `--max-output-tokens`,
`--models`) are off by default — absent = unlimited. To issue a token with
no monthly USD cap at all, you must remove the `limit_monthly_usd_micros`
attribute manually with `aws dynamodb update-item ... REMOVE` (intentionally
not exposed via CLI).

Add `--admin` to grant the token admin rights (e.g. the pricing-refresh
endpoint — see [Refresh pricing](#refresh-pricing)). Admin status shows in
`bedrock-api show` and `list`.

The **bearer token is printed to stdout exactly once and never shown again.**
All other metadata (token_id, owner, limits) goes to stderr. To capture the
secret for handoff:

```bash
bedrock-api issue alice --budget 10.00 > token.txt
# stdout (token.txt) contains only the bearer token
# stderr shows the metadata in your terminal
```

Hand `token.txt` (or the raw token string) to the lab member. They will use
it as:

```
Authorization: Bearer bk_<32hex>.<64hex>
```

---

## Generate a per-client doc

`docs/clients.md` is the generic public reference. To produce a self-contained
copy with the bearer token, API URL, and monthly budget pre-filled, render
the template:

```bash
./scripts/render-client-doc.sh \
  --owner alice \
  --token-id bk_<32hex> \
  --bearer "$(cat token.txt)" \
  --api-url "$(cd terraform/main && terraform output -raw api_url)" \
  --budget 10.00 \
  --rps 5 \
  --models us.anthropic.claude-sonnet-4-6 \
  > docs/clients-alice.md
```

`--owner`, `--token-id`, `--bearer`, and `--api-url` are required. Limit
flags (`--budget`, `--rps`, `--monthly-requests`, `--max-input-tokens`,
`--max-output-tokens`, `--models`) are optional — pass whichever you want
in the doc. Unset limits render as `unlimited` (or `all` for models).

To skip retyping limits, pass `--lookup` and the script will fetch them
directly from the tokens DynamoDB table (requires `aws` and `jq` on PATH;
honors `AWS_PROFILE` and `AWS_REGION`). Explicit flags override the
looked-up values.

```bash
AWS_PROFILE=admin ./scripts/render-client-doc.sh \
  --owner alice \
  --token-id bk_<32hex> \
  --bearer "$(cat token.txt)" \
  --api-url "$(cd terraform/main && terraform output -raw api_url)" \
  --lookup \
  > docs/clients-alice.md
```

Hand `docs/clients-alice.md` to the lab member alongside (or instead of)
the raw token.

---

## First API call

See **[docs/clients.md](./docs/clients.md)** for copy-pasteable examples
using `curl`, Python `httpx`, and `boto3`.

Quick curl test:

```bash
API_URL="<api_url from terraform output>"
TOKEN="$(cat token.txt)"
MODEL="us.anthropic.claude-sonnet-4-6"

curl -s -X POST "${API_URL}/model/${MODEL}/converse" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":[{"text":"Hello!"}]}]}' \
  | jq .output.message.content[0].text
```

---

## Monitoring and usage

```bash
# Show all metadata + current-month counters for one token
bedrock-api show bk_<token_id>

# List all active tokens with current-month requests and spend
bedrock-api list

# List all tokens for a specific owner
bedrock-api list --owner alice --status all

# Query usage for a past period
bedrock-api usage bk_<token_id> --period 2026-04
```

---

## Update limits

```bash
# Raise budget, tighten RPS
bedrock-api set-limit bk_<token_id> --budget 25.00 --rps 5

# Restrict to Haiku only
bedrock-api set-limit bk_<token_id> \
  --models us.anthropic.claude-haiku-4-5-20251001-v1:0

# Remove model restriction (allow all)
bedrock-api set-limit bk_<token_id> --models ""
```

---

## Revoke a token

```bash
bedrock-api revoke bk_<token_id>
```

Revocation is immediate. Any request using the revoked token returns 401.
Revoking an already-revoked token is a no-op (exits 0).

---

## Refresh pricing

Pricing is served from a live catalog in S3 (`<name_prefix>-pricing-<account>`,
object `pricing/catalog-v2.json`), cached per-instance for `pricing_cache_ttl_s`
(default 60s). When the object is absent, unreachable or corrupt, the proxy falls back to
the rates baked into the image (`DEFAULT_PRICING`).

The proxy re-pulls the catalog from litellm on its own once it is older than
`pricing_max_age_s` (default 24 h) or absent; `0` turns this off (details in
[lambda/proxy/README.md](lambda/proxy/README.md#pricing)). To refresh early (for example
right after a new model ships), use the admin endpoint.

**1. Mint an admin token** (a normal token plus admin rights):

```bash
bedrock-api issue ops --admin > admin-token.txt
```

**2. Call the refresh endpoint** with that token:

```bash
API_URL="$(cd terraform/main && terraform output -raw api_url)"
curl -sS -X POST "$API_URL/admin/pricing/refresh" \
  -H "Authorization: Bearer $(cat admin-token.txt)" | jq .
```

On success (HTTP 200) it returns a summary and the new catalog is live within one
`pricing_cache_ttl_s` window across all instances (anchor rates per service tier,
abridged):

```json
{
  "entry_count": 442,
  "fetched_at": "2026-11-04T20:00:00+00:00",
  "anchors": {
    "us.anthropic.claude-sonnet-4-6": {"standard": {"input_usd_micros_per_1k": 3300, "output_usd_micros_per_1k": 16500}},
    "openai.gpt-oss-120b-1:0": {"standard": {"input_usd_micros_per_1k": 150, …}, "flex": {…}, "priority": {…}}
  }
}
```

**Check what's live** at any time (read-only):

```bash
curl -sS "$API_URL/admin/pricing" -H "Authorization: Bearer $(cat admin-token.txt)" | jq .
# {"source":"live","meta":{"fetched_at":"…","source":"…","entry_count":442}}
# or {"source":"default","meta":null}  ← no billed request yet, or auto-refresh off/failing; baked-in rates in use
```

It is **all-or-nothing and validated** — the refresh writes S3 only if the rebuilt
catalog passes the gate (non-empty; not >20% smaller than the baked-in catalog;
the anchor models present with sane, in-band rates at every tier). If the pull fails or
the gate rejects it, the endpoint returns **`502 REFRESH_FAILED`** and **current
pricing is left untouched** (detail is in the `pricing_refresh_failed` log, not the
response). A non-admin token gets **`403 FORBIDDEN`**.

The upstream source is `var.litellm_source_url`. The pricing bucket is versioned,
so a bad refresh can be rolled back to a prior object version in S3. Set
`pricing_max_age_s = 0` and apply first: a restored version keeps its old `fetched_at`,
so auto-refresh would otherwise overwrite it on the next cache miss.

---

## End-to-end smoke test

Against a deployed stack:

```bash
export E2E=1
export BEDROCK_API_URL="<api_url from terraform output>"
export BEDROCK_API_REGION="us-east-1"
export BEDROCK_API_TABLE_PREFIX="bedrock-api"   # optional, this is the default

make e2e
```

The test issues a token, calls the API, checks usage counters, revokes the
token, and verifies the revoked token is rejected.

---

## Teardown

```bash
cd terraform/main
terraform destroy

# Then destroy the state backend (removes S3 bucket and lock table)
# See terraform/bootstrap/README.md for the required pre-steps.
```
