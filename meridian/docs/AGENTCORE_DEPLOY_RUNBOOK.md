# Deploy the AgentCore resources

This runbook deploys the Amazon Bedrock AgentCore resources that Meridian's
Production phase, the Concierge chat, and every hold and booking confirmation
use. Every command block starts in the repository root and leaves you there;
commands that need another directory run in a subshell, `( cd ... )`.

## What gets deployed

| Resource | Name | Purpose |
| --- | --- | --- |
| Runtime | `MeridianConcierge` | Strands agent that plans with the gateway tools, keeps its session in Memory and streams its trace to the backend |
| Runtime | `MeridianWorkflow` | Runs the Phase 5 workflow as the `meridian_workflow` database login; a stopped session resumes from saved snapshots on a new microVM |
| Memory | `meridian_session` | Runtime session store, `SEMANTIC` strategy over `/users/{actorId}/sessions/{sessionId}` |
| Gateway | `meridian-aurora` (`meridian-aurora-jwt` in `jwt` mode) | MCP endpoint with AWS_IAM inbound auth (Cognito JWT in `jwt` mode) and the Cedar policy engine attached in `ENFORCE` mode |
| Gateway target | `MeridianCatalog` | `search_trips`, `compare_packages`, `price_range`, `region_inventory`, `currency_convert` and `hybrid_trip_search` over Amazon Aurora, served by the Lambda function `meridian-catalog-tools` you create in step 2. It replaces `SemanticTripSearchLambda` |
| Gateway target | `MeridianHolds` | Lambda built by the CDK app: `get_package_details`, `loyalty_balance`, `create_courtesy_hold`, `confirm_booking` and `release_hold`. The Gateway serves eleven tools; the Concierge model is offered ten, because `release_hold` is for the Phase 5 workflow |
| Policy engine | `MeridianGovernance` | `meridian_read_tools` permits the catalog tools, `get_package_details` and `loyalty_balance`; `meridian_hold_governance` permits a hold only when confirmed, at most 12 hours, at most 6 travelers and within budget; `meridian_booking_governance` permits a confirmation only when confirmed and within budget; `meridian_release_governance` permits a release only when the call names a hold request and a journey. In `jwt` mode the render adds a fifth rule, `meridian_traveler_binding`, which covers `loyalty_balance`, `create_courtesy_hold`, `confirm_booking` and `release_hold`, unless `MERIDIAN_GATEWAY_ENFORCEMENT=interceptor` |

The `journeys` store column is `snapshot_store` and the `currency_convert` arguments are
`from_currency` and `to_currency`. A new deployment gets both from the migrations and the
templates. A deployment from before commit `95eff0c5` moves in two releases, so nothing breaks
between the steps: first deploy `95eff0c5`, which reads and writes both spellings on every
boundary, the way its own runbook orders it (migration 024, the catalog Lambda, the AgentCore stack,
the web app, verify); then deploy this commit, applying migration 025 before it, which drops the
old column once nothing writes it.

The resources are declared in
[`meridian_agentcore/agentcore/agentcore.template.json`](../meridian_agentcore/agentcore/agentcore.template.json).
The AgentCore CLI deploys them as one CloudFormation stack,
`AgentCore-meridianv2-default`.

## Booking functions and caller audit (migrations 026 to 029)

Follow [the booking functions upgrade](BOOKING_FUNCTIONS_UPGRADE.md) for migrations 026-029. Prepare 026-028 before
deploying this code. Deploy tool schemas before the revised JWT binding policy, and verify
that both Runtimes, the holds Lambda and the interceptor agree on authentication mode. The
interceptor binds traveler and subject; the policy checks both principal tags. Apply 029 only
after the new Lambda is serving all booking traffic. Old Lambda code cannot use the tightened
booking grants.

## Prerequisites

- The Aurora database is prepared (schema, migrations and seed data) as in the
  [repository README](../../README.md#quick-start), and
  `meridian/.env` sets `AWS_DEFAULT_REGION`, `AURORA_CLUSTER_ARN`,
  `AURORA_SECRET_ARN` (the full ARN, with its six-character suffix) and
  `AURORA_DATABASE`.
- Migration 018 (`scripts/migrations/018_service_logins.sql`) is applied, and
  the `meridian_gateway` login is provisioned, so `meridian/.env` also sets
  `AURORA_GATEWAY_SECRET_ARN`. Do both before the first render in section 1,
  because the provisioning script needs the role that migration creates and the
  render needs the secret ARN the script writes (list the pending
  migrations with `apply_migrations.py --pending` first, as in the
  [workflow Runtime steps](#workflow-runtime-steps), then apply 018 and run):

  ```bash
  python meridian/scripts/provision_service_logins.py --login gateway --apply --i-understand-this-changes-aws --write-env
  ```

  The render refuses to run without it. The `MeridianHolds` policy it writes may
  read only that secret, so the holds Lambda connects as the `meridian_gateway`
  login once [Publish the holds Lambda's settings](#7-publish-the-holds-lambdas-settings)
  points its settings there. The catalog Lambda runs as its own `meridian_catalog` login from
  the day you create it (step 2).
- Migration 015 (`scripts/migrations/015_workflow_login.sql`) is applied, and the
  `meridian_workflow` login is provisioned, so `meridian/.env` also sets
  `AURORA_WORKFLOW_SECRET_ARN`. The render refuses to run without this secret ARN too
  (it fails on the workflow secret first, then the gateway secret). Provision it here,
  before the first render in section 1; the script also creates the
  `MeridianWorkflowAuroraAccess` managed policy the Workflow Runtime's role references.
  The command below applies it; leave out `--apply` and the script only reports what it would do:

  ```bash
  python meridian/scripts/provision_workflow_login.py --apply --i-understand-this-changes-aws --write-env
  ```

  The [Workflow Runtime steps](#workflow-runtime-steps) repeat this command as their step 2;
  if you ran it here, check `AURORA_WORKFLOW_SECRET_ARN` in `meridian/.env` and move on.
- AWS credentials for the account that owns the cluster. Sign in with
  `aws login` or `aws sso login`, then confirm with
  `aws sts get-caller-identity`.
- The AgentCore CLI, Node.js 22.12 or later (the repository prerequisite), and
  [uv](https://docs.astral.sh/uv/getting-started/installation/), which the CLI
  uses to package the Python runtime:

  ```bash
  (cd meridian/tools/agentcore-cli && npm ci)   # @aws/agentcore@1.7.0, from the lockfile
  meridian/tools/agentcore-cli/node_modules/.bin/agentcore --version   # 1.7.0
  meridian/tools/agentcore-cli/node_modules/.bin/agentcore config disableDependencyManagement true
  ```

  The release tools run this copy and refuse any other release. The last line keeps the CLI from
  rewriting the CDK app's `aws-cdk-lib` pin to the older release it vends (or refusing the newer
  pin); the release tool refuses to deploy until it is set.

- Deploy AgentCore in the Aurora cluster's Region. The defaults assume
  `us-east-1`: the rerank model is the bare `cohere.rerank-v3-5:0` (there is no
  `us.cohere.rerank-v3-5:0` inference profile) and the Concierge model is
  `global.anthropic.claude-sonnet-5-5`, Claude Sonnet 5.5 through its global
  cross-Region inference profile. In another Region, set `RERANK_MODEL` in
  `meridian/.env` and confirm that the Region offers the global profile. The managed
  runtime's `BEDROCK_MODEL_ID` is in
  `meridian_agentcore/agentcore/agentcore.template.json`; `BEDROCK_MODEL_ID` in
  `meridian/.env` configures only the backend, not the managed runtime.
  The CDK app (`cdk/lib/model-access.ts`) grants each Runtime execution role exactly
  the models its Runtime calls. The `MeridianConcierge` role gets `bedrock:InvokeModel`
  and `bedrock:InvokeModelWithResponseStream` on Sonnet 5.5 only through its global
  profile, with the three-part policy in
  [IAM policy requirements for global cross-Region inference](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html).
  The `MeridianWorkflow` role gets `bedrock:InvokeModel` on the embedding and rerank
  models in the stack's Region. The app refuses a Concierge `BEDROCK_MODEL_ID` that is
  not a global inference profile id.

From the repository root, activate the backend's virtual environment and set
these shell variables for the commands below:

```bash
source meridian/venv/bin/activate
export REGION=us-east-1                                      # the cluster's Region
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export CLUSTER_ARN=<AURORA_CLUSTER_ARN from meridian/.env>
export SECRET_ARN=<AURORA_SECRET_ARN from meridian/.env>
```

## 1. Render the configuration

The AgentCore CLI reads `agentcore/agentcore.json` and
`agentcore/aws-targets.json` in `meridian/meridian_agentcore/`, which are
generated from the committed templates for your account:

```bash
python meridian/scripts/render_agentcore_config.py
```

The render needs `AURORA_WORKFLOW_SECRET_ARN` and `AURORA_GATEWAY_SECRET_ARN`, which the two
provisioning commands in Prerequisites write to `meridian/.env`. Run them first.

On a new account the script reports that it left out the holds target, the gateway ID variables
and the Cedar policy engine: the policies name the gateway, which does not
exist yet. It builds the deployment in four stages, described under [Deploy](#4-deploy). The [AgentCore project README](../meridian_agentcore/README.md)
describes each placeholder.

## 2. Create the catalog Lambda

The `MeridianCatalog` target points at an existing function named
`meridian-catalog-tools`. The Lambda runs as the `meridian_catalog` login, which
reads the catalog and nothing else; create the login first, as the Create the
catalog login section of [Operations](OPERATIONS.md#create-the-catalog-login)
says. That leaves `AURORA_CATALOG_SECRET_ARN` in `meridian/.env` and the
`MeridianCatalogAuroraAccess` managed policy in your account.

Create the role and the function once. The role gets `AWSLambdaBasicExecutionRole`,
`MeridianCatalogAuroraAccess` (the Data API on the cluster and
`secretsmanager:GetSecretValue` on the catalog login's secret alone) and an inline policy
that allows `bedrock:InvokeModel` and nothing else:

```bash
export CATALOG_SECRET_ARN=<AURORA_CATALOG_SECRET_ARN from meridian/.env>
TARGET=meridian/meridian_agentcore/agentcore/gateway_targets/meridian_catalog

aws iam create-role --role-name MeridianCatalogToolsRole \
  --assume-role-policy-document "file://${TARGET}/trust-policy.json"
aws iam attach-role-policy --role-name MeridianCatalogToolsRole \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam attach-role-policy --role-name MeridianCatalogToolsRole \
  --policy-arn "arn:aws:iam::${ACCOUNT_ID}:policy/MeridianCatalogAuroraAccess"
aws iam put-role-policy --role-name MeridianCatalogToolsRole \
  --policy-name meridian-catalog-tools --policy-document "{
    \"Version\": \"2012-10-17\",
    \"Statement\": [
      {\"Effect\": \"Allow\", \"Action\": \"bedrock:InvokeModel\",
       \"Resource\": [\"arn:aws:bedrock:${REGION}::foundation-model/cohere.embed-v4:0\",
                      \"arn:aws:bedrock:${REGION}::foundation-model/cohere.rerank-v3-5:0\"]}
    ]}"

zip -j meridian-catalog-tools.zip "${TARGET}/lambda_function.py"
aws lambda create-function --region "$REGION" \
  --function-name meridian-catalog-tools \
  --runtime python3.13 --handler lambda_function.lambda_handler \
  --role "arn:aws:iam::${ACCOUNT_ID}:role/MeridianCatalogToolsRole" \
  --zip-file fileb://meridian-catalog-tools.zip --timeout 30 --memory-size 512 \
  --environment "{\"Variables\": {\"AURORA_CLUSTER_ARN\": \"${CLUSTER_ARN}\",
    \"AURORA_SECRET_ARN\": \"${CATALOG_SECRET_ARN}\", \"AURORA_DATABASE\": \"meridian\"}}"
rm meridian-catalog-tools.zip
```

Set `AURORA_DATABASE` to your database name if it is not `meridian`. The function's
`AURORA_SECRET_ARN` is the catalog login's secret, never `SECRET_ARN` and never the
gateway login's. If `create-function` reports that the role cannot be assumed, wait a few
seconds for the new role to propagate and run it again, from the `zip` line on.

Read it back before you go on. `State` is `Active`, the function reads the catalog login's secret and no
other, the attached policies are exactly `AWSLambdaBasicExecutionRole` and `MeridianCatalogAuroraAccess`,
and the inline policy's only action is `bedrock:InvokeModel`:

```bash
aws lambda get-function-configuration --region "$REGION" --function-name meridian-catalog-tools \
  --query '{State:State,Runtime:Runtime,Handler:Handler}' --output json
test "$(aws lambda get-function-configuration --region "$REGION" --function-name meridian-catalog-tools \
  --query Environment.Variables.AURORA_SECRET_ARN --output text)" = "$CATALOG_SECRET_ARN" \
  && echo "the function reads the catalog login's secret"
aws iam list-attached-role-policies --role-name MeridianCatalogToolsRole \
  --query 'AttachedPolicies[].PolicyName' --output json
aws iam get-role-policy --role-name MeridianCatalogToolsRole --policy-name meridian-catalog-tools \
  --query 'PolicyDocument.Statement[].Action' --output json
```

Smoke each tool by direct invoke; the Gateway is not involved yet. The client context
names the tool the way the Gateway does:

```bash
mkdir -p meridian/.local
invoke() {  # invoke <tool> <json payload>
  CTX=$(printf '{"custom":{"bedrockAgentCoreToolName":"MeridianCatalog___%s"}}' "$1" | base64)
  aws lambda invoke --region "$REGION" --function-name meridian-catalog-tools \
    --client-context "$CTX" --cli-binary-format raw-in-base64-out --payload "$2" \
    "meridian/.local/invoke-$1.json" --query StatusCode --output text
  python -c "import json,sys; d=json.load(open(sys.argv[1])); print({k: (v if k in ('error','reranked','candidates','sample_size') else '...') for k, v in d.items()})" "meridian/.local/invoke-$1.json"
}
invoke price_range '{"destination":"Tokyo"}'
invoke search_trips '{"trip_type":"City Breaks","limit":3}'
invoke compare_packages '{"package_ids":["CTY-002"]}'
invoke region_inventory '{"region":"Asia"}'
invoke currency_convert '{"amount":100,"from_currency":"USD","to_currency":"EUR"}'
invoke hybrid_trip_search '{"query":"quiet boutique city stay in Tokyo under $3,000","limit":3}'
```

Expect six `200` lines and no `error` key. For `hybrid_trip_search`, `reranked` is `True`
and `candidates` shows non-zero `semantic` and `lexical` counts. A permission error from
Amazon Aurora means the `meridian_catalog` login cannot run a statement the function sends:
stop and report the first failing statement; widening the login is a migration, not a
shortcut.

To deploy a code change later, run the `TARGET=` and `zip -j` lines again, then
`aws lambda update-function-code --region "$REGION" --function-name meridian-catalog-tools --zip-file fileb://meridian-catalog-tools.zip`.
The CDK app grants the gateway role permission to invoke the function.

The `currency_convert` argument names are part of the target's `tool-schema.json`, which the
CDK deploy in step 4 publishes. The Lambda accepts the new and the old names while the Gateway
schema and the code are deployed separately.

## 3. Bootstrap CDK

Once per account and Region. The first Aurora preflight
([Provision Aurora](OPERATIONS.md#provision-aurora)) checks for this bootstrap and prints the
command when it is missing, so you may have done it already; running it again is harmless:

```bash
(
  cd meridian/meridian_agentcore/agentcore/cdk
  npm ci
  npm run cdk -- bootstrap "aws://${ACCOUNT_ID}/${REGION}"
)
```

## 4. Deploy

A new account needs four renders and four deploys, because each deploy creates an ID that the
next render needs. Run each round from `meridian/`, in either mode. The first `deploy` is a dry
run that prints the checks; read it, then add the flags:

```bash
python scripts/render_agentcore_config.py
python scripts/release_identity.py deploy
python scripts/release_identity.py deploy --apply --i-understand-this-changes-aws
```

Never run `agentcore deploy` bare, in either mode. `release_identity.py deploy` runs one stage,
refuses unless the render, the deployed state and the live Gateway agree, synthesizes with
`agentcore build` and refuses a plan (`cdk diff`) that is not the stage's, then deploys and writes
the stack's resource IDs into the CLI's state file. AgentCore CLI 1.x writes only the stack's ARN
there, and the render reads the stage from those IDs, so after a bare deploy the next render would
pick the wrong stage. For `jwt`, see also
[Deploy the identity release](#deploy-the-identity-release-jwt).

Every render needs `AURORA_GATEWAY_SECRET_ARN` in `meridian/.env` (set by
`provision_service_logins.py --login gateway --apply --i-understand-this-changes-aws --write-env`, after migration
018; see Prerequisites).

The render reads `meridian/meridian_agentcore/agentcore/.cli/deployed-state.json` and prints the
stage it wrote as `Build stage: <name> (<n> of 4)`. The stage is the first resource the state
does not list:

| Render prints | What the deploy that follows creates | What the next render finds |
| --- | --- | --- |
| `Build stage: gateway (1 of 4)` | Both Runtimes, memory, the Gateway and the `MeridianCatalog` target. No holds target, no policy engine. Expect about 5 to 8 minutes. | The Gateway ID |
| `Build stage: targets (2 of 4)` | The `MeridianHolds` target and its Lambda | The holds target ID |
| `Build stage: governance (3 of 4)` | The policy engine, its four Cedar policies (five in `jwt` mode, with `meridian_traveler_binding`) and the Gateway association | The policy engine ID |
| `Build stage: complete (4 of 4)` | The engine ID is added to the Runtimes' environment, so the trace names the engine. The deploy updates the Runtimes. | Nothing is left out |

The deployment is finished when the render prints `Build stage: complete (4 of 4)` and then
`Configuration complete.`, and the deploy that follows it succeeds. Do not stop after the third
deploy: until the fourth, the Runtimes do not know the engine ID.

The stage is read from the deployed state each time and is never remembered between runs, so
you resume an interrupted deployment by running the render again. Check its `Build stage` line
against the table, then run the deploy for that stage. A deploy that failed before it created
the stage's resource shows the same stage again. A deploy that finished moves the render to the
next one. If the render shows an earlier stage than you expect, for example on another machine
without the state file or after a bare `agentcore deploy`, rebuild the state from the stack with
`python scripts/release_identity.py record` (it reads AWS and writes only that file) and render
again.

`release_identity.py deploy` writes the deployed ARNs and IDs to
`meridian/meridian_agentcore/agentcore/.cli/deployed-state.json` from the stack's
outputs. Without AWS access, pass the IDs to `render_agentcore_config.py` with
`--gateway-id` and `--policy-engine-id` instead: `--gateway-id` says the Gateway
and its holds target exist, and `--policy-engine-id` adds the engine. A policy
engine ID needs the gateway ID with it, because the engine's policies name the
gateway.

## 5. Grant the holds Lambda access to the sample traveler

The `MeridianHolds` Lambda is a workload: before it sets a traveler scope it
needs its own row in `traveler_identity_bindings`.

```bash
python meridian/scripts/bind_gateway_workload.py --apply
```

## 6. Point the backend at the deployment

```bash
python meridian/scripts/sync_agentcore_env.py --write
```

This reads the stack's outputs (it rebuilds the CLI's state file first) and
writes `AGENTCORE_RUNTIME_ARN`, `AGENTCORE_WORKFLOW_RUNTIME_ARN`,
`AGENTCORE_GATEWAY_URL` (the Gateway of the mode in `.env`), `AGENTCORE_MEMORY_ID`
and `AGENTCORE_REGION` into `meridian/.env`, replacing the values already there. Restart the backend; the next Phase 4 turn calls the deployed
runtime. The backend also reads the deployment state directly through
[`backend/agentcore/cli_config.py`](../backend/agentcore/cli_config.py);
variables in `.env` take precedence.

Then complete the [Workflow Runtime steps](#workflow-runtime-steps) and
[publish the holds Lambda's settings](#7-publish-the-holds-lambdas-settings).

## Workflow Runtime steps

The `MeridianWorkflow` Runtime runs Phase 5 and connects to Amazon Aurora as the
`meridian_workflow` login, which is not the admin role. Its password lives only
in a Secrets Manager secret. Run these steps from the repository root, in this
order (the numbers below belong to this list). Steps 1, 2, 4, 5 and 7 change the live account or call the deployed
Runtime, so confirm each before you run it.

1. Apply the migrations that create the login and the stop record. 015, 016 and
   017 are the pending set for this release, and 018 joins them on a cluster
   that has not applied it. Migration 016 adds the columns the stop record
   needs, 017 lets `stopped_during` accept `finished`, and 018 creates the
   service logins (see [Service logins](OPERATIONS.md#service-logins)).
   List pending migrations first. `--pending` only reads and prints names:

   ```bash
   python meridian/scripts/apply_migrations.py --pending
   ```

   Apply the first pending migration individually, after reviewing its rolled-back dry run.
   Repeat for 016, 017 and 018 only when each is the next pending file. Never run the script
   bare. Later migrations have their own release ordering; existing installations through
   025 must follow [the booking functions upgrade](BOOKING_FUNCTIONS_UPGRADE.md#existing-installations).

   ```bash
   python meridian/scripts/apply_migrations.py --dry-run --only 015_workflow_login.sql
   python meridian/scripts/apply_migrations.py --only 015_workflow_login.sql
   ```

2. Give the login its password and its access policy. Without `--apply` the
   script only reports what it would do. `--write-env` writes
   `AURORA_WORKFLOW_SECRET_ARN` into `meridian/.env`. Prerequisites already ran
   this command before the first render; skip it if `AURORA_WORKFLOW_SECRET_ARN` is
   set, because running it again rotates the login's password:

   ```bash
   python meridian/scripts/provision_workflow_login.py --apply --i-understand-this-changes-aws --write-env
   ```

   The script creates the managed policy `MeridianWorkflowAuroraAccess`, which
   the Runtime's role references, so it must have run before the deploy.

3. Render the configuration. The render also stages the backend modules the
   workflow imports into `meridian/meridian_agentcore/app/MeridianWorkflow/backend/`:

   ```bash
   python meridian/scripts/render_agentcore_config.py
   ```

   The render needs `AURORA_GATEWAY_SECRET_ARN` (set by
   `provision_service_logins.py --login gateway --apply --i-understand-this-changes-aws --write-env`, which
   requires migration 018 applied first).

4. Deploy:

   ```bash
   (cd meridian/meridian_agentcore && agentcore deploy -y)
   ```

   In `jwt` mode do not run `agentcore deploy` bare; use
   `release_identity.py deploy` ([Deploy the identity release](#deploy-the-identity-release-jwt)).

5. Bind the Runtime's execution role to the sample traveler. Run it after the
   deploy, because the role comes from the deployed state:

   ```bash
   python meridian/scripts/bind_workflow_runtime.py --apply
   python meridian/scripts/bind_workflow_runtime.py --traveler trv_demo_decoy --apply
   ```

6. Write `AGENTCORE_WORKFLOW_RUNTIME_ARN` into `meridian/.env`, then restart the
   backend:

   ```bash
   python meridian/scripts/sync_agentcore_env.py --write
   ```

7. Ping the Runtime. This touches no journey and no Aurora row:

   ```bash
   python meridian/scripts/smoke_workflow_runtime.py
   ```

8. Check every AgentCore resource, the workflow Runtime included:

   ```bash
   python meridian/scripts/verify_agentcore.py
   ```

To rotate the login's password, run step 2 again. Between the database change
and the secret update, anything that holds the old secret fails, and a second
run repairs a half-finished rotation.

To prove that a stopped session resumes on a new microVM, start the backend and
run `scripts/stop_and_resume_proof.py` from `meridian/`. `--during waiting`, the
default, stops the session while it waits for review. `--during running` stops it
while the hold step is running. Each run removes the rows it creates.

## 7. Publish the holds Lambda's settings

The CDK-built `MeridianHolds` Lambda has no environment variables. It reads the
cluster ARN, the secret ARN and the database name from SSM Parameter Store under
`/meridian/aurora/`. Its IAM policy in the template may read only those
parameters, the cluster and the `meridian_gateway` login's secret, so the secret
parameter must name that login. Run this after the Workflow Runtime steps, once
`sync_agentcore_env.py --write` has recorded both Runtimes: the script finds the
deployed Gateway and Runtimes from those settings, and it refuses, writing
nothing, until the holds Lambda's role can read the gateway login's secret.
Holds, in the Concierge and in Phase 5, work only after this step.

```bash
python meridian/scripts/publish_gateway_parameters.py --gateway-login
python meridian/scripts/publish_gateway_parameters.py --gateway-login --apply --i-understand-this-changes-aws
```

The first command is a dry run that prints the three parameter names. The second checks that the
credentials belong to the account and Region of `AURORA_CLUSTER_ARN`, writes the parameters and
reads them back. A holds Lambda that has already handled a request keeps the values it read at its
cold start; force a new one with `release_identity.py lambdas --restart-holds`. A deployment whose
holds Lambda still connects as the master login moves with
[Move the Lambdas to the gateway login](OPERATIONS.md#move-the-lambdas-to-the-gateway-login).

## Verify

From the repository root:

```bash
python meridian/scripts/verify_agentcore.py        # runtime, gateway, memory, policy engine ACTIVE and ENFORCE, eleven tools
python meridian/scripts/smoke_gateway_tools.py CTY-002   # tools/list and get_package_details, signed with your credentials
python meridian/scripts/smoke_production_turn.py   # search, unconfirmed hold denied, confirmed hold placed, over-budget hold denied
```

`smoke_production_turn.py` places one real 12-hour hold on a Tokyo package for
the sample traveler and saves every event under `meridian/.local/verification/`.
Holds expire on their own.

In the showcase trace for a Production turn, expect:

- `Workload identity: AWS STS` and `Workload traveler grant allowed`
- `AgentCore Runtime: turn started`, then `AgentCore Gateway: tools/list` with eleven tools, `release_hold` listed as withheld from the model
- `AgentCore Memory: session restored` with the event count
- `AgentCore Gateway: tools/call → hybrid_trip_search` and its result. A parameterized filter shows `tools/call → search_trips`, and a points question shows `tools/call → loyalty_balance`
- For a hold: `AgentCore Gateway: tools/call → create_courtesy_hold`, its result with the Lambda's workload subject and `traveler_grant: allow`, and the hold receipt
- For a confirmation: `AgentCore Gateway: tools/call → confirm_booking` under `meridian_booking_governance`, and a **Confirmed booking** receipt with the same booking ID
- For a hold the policy refuses: `Hold refused by Cedar policy`, with the status label **Denied by policy**
- `AgentCore Runtime: turn complete` with the trace ID and a CloudWatch link

Spans for a trace ID are in the runtime log group
`/aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT`, stream `spans`, and the
application logs carry the same trace ID in the `runtime-logs-*` streams.
Trace indexing can take about ten minutes to start after the first deploy.

Tail the runtime while you use the app:

```bash
(cd meridian/meridian_agentcore && ../tools/agentcore-cli/node_modules/.bin/agentcore logs runtime --name MeridianConcierge --tail)
```

## Deploy the identity release (jwt)

Moving the Gateway and both Runtimes to the Cognito authorizer is a release, not a plain deploy.
CloudFormation cannot change an existing Gateway's authorizer type: `agentcore deploy -y` fails
with "Authorizer type cannot be updated for an existing gateway" and the stack rolls back, and the
`UpdateGateway` API refuses it with the same words. Only a new Gateway can be `CUSTOM_JWT`, so in `jwt`
mode the render names the Gateway `meridian-aurora-jwt` (a new CloudFormation resource, new id and URL)
and the stack deletes `meridian-aurora`. The stack cannot hold both Gateways (their targets share names,
and the holds Lambda has a fixed name), so the new one is built in four deploys that replay the first
deployment: the Gateway, the holds target, the Cedar engine and rules, the engine id on the Runtimes.
The interceptor cannot be declared in the template, so `release_identity.py gateway` attaches it last.
Never run `agentcore deploy` bare in `jwt` mode: use `release_identity.py deploy`, which runs one stage
and refuses unless the render, the deployed state and the live Gateway agree and the plan matches the stage.

The order, enforced by the tools:

1. Snapshot and prove the `iam` release; set `jwt` in `.env`; clear the old Gateway's role with
   `release_identity.py gateway --to iam --apply --i-understand-this-changes-aws`.
2. Stage 1: `render_agentcore_config.py`, then `release_identity.py deploy --apply
   --i-understand-this-changes-aws`, then `sync_agentcore_env.py --write`. The old Gateway is deleted here.
   The old holds Lambda goes with it, but its log group `/aws/lambda/meridianv2-MeridianHolds` is kept and
   stage 2 would create it again, which CloudFormation refuses. Delete it before stage 2 (no export):
   `release_identity.py holds-logs --apply --i-understand-this-changes-aws`. Stage 2 refuses while it exists.
3. Stages 2, 3 and 4: render and deploy again each time, until the render prints `Configuration complete.`
4. After stage 2, `bind_gateway_workload.py --apply`, then point the holds Lambda's SSM parameter at the gateway
   login (`publish_gateway_parameters.py --gateway-login --apply --i-understand-this-changes-aws`, then
   `release_identity.py lambdas --restart-holds`).
5. `release_identity.py gateway --to jwt --apply --i-understand-this-changes-aws` attaches the interceptor,
   then `check`, then `publish.py`.

The full window, with every command, the consumers of the new Gateway, the outage and the rollback, is in
[Operations](OPERATIONS.md#the-window-order). Rolling back is the same four stages with
`MERIDIAN_AGENTCORE_AUTH=iam` (including `holds-logs` between its first two deploys), and creates a
new `iam` Gateway with a new URL.

## Change the deployment

Edit `meridian/meridian_agentcore/agentcore/agentcore.template.json`, then
render, validate and deploy as in step 4. A resource's `name` becomes its
CloudFormation logical ID, so renaming a resource replaces it; renaming
`meridian_session` replaces the memory and discards its history.
Changes to other fields update resources in place.

Adding a gateway tool together with a policy that names it takes two deploys:
the tool first, then the policy, because a policy is validated against the
gateway's tool schema. The interceptor Lambda is not part of either deploy: ship a
changed pin list first with `release_identity.py interceptor`.

Replacing a target is a create and a delete. A target's name is the prefix of its tool names and of the Cedar action ids, so a rename changes both. Because a rule is validated against the tools that exist, a release that renames a target runs two deploys through `release_identity.py deploy`: the first adds the new target and any new tool and leaves the rules alone, the second changes the rules, removes the old target and updates the Runtimes. The plan gate (`scripts/identity_release/deploy_diff.py`) accepts a removal only for a target named in `RETIRED_TARGETS`.

### Deploy order for the typed recovery intent

The Phase 5 chat request now carries `intent: "recovery"`, and the backend forwards it to the
`MeridianWorkflow` Runtime as an `intent` field. A Runtime that predates the change rejects any key
outside its list (`parse_turn` answers an `unknown workflow_turn fields` request error), so every
recovery start from a new backend would fail against it. Deploy in this order:

1. Deploy the `MeridianWorkflow` Runtime (the AgentCore stack, step 4).
2. Check it from two places, because no single call proves both. `get-agent-runtime` does not
   report the platform version: the pinned botocore (1.43.72) returns `status` and
   `agentRuntimeVersion` and has no `platformVersion` member, so waiting for that field never ends.
   Read readiness and the serving revision from the service:

   ```bash
   aws bedrock-agentcore-control get-agent-runtime --region "$REGION" \
     --agent-runtime-id <MeridianWorkflow runtime id> \
     --query '{status: status, revision: agentRuntimeVersion}'
   ```

   `status` must be `READY` and `revision` must be higher than before the deploy. A revision number
   alone does not say which platform version runs, so also read `PlatformVersion` from the
   deployed CloudFormation template, where every Runtime is pinned to `V1`:

   ```bash
   aws cloudformation get-template --region "$REGION" --stack-name AgentCore-meridianv2-default \
     --query TemplateBody --output json | jq '[.Resources | to_entries[]
       | select(.value.Type == "AWS::BedrockAgentCore::Runtime")
       | {runtime: .key, PlatformVersion: .value.Properties.PlatformVersion}]'
   ```

   Both Runtime resources must show `"PlatformVersion": "V1"`. Do not go on until `status` is
   `READY`, the revision moved and both Runtimes show `V1`.
3. Deploy the backend and the web app.

A run paused before step 1 has no `recovery` in its saved inputs. On resume the Runtime decides
once, from the saved query, with the keyword rule the old code used, and saves nothing new. A saved
`recovery` of `false` is never reconsidered, and a new start without the intent never holds.

Publishing the web app checks that MeridianWorkflow is READY and that its ARN is
set, and refuses otherwise.

## Tear down

Resources incur charges while they exist. Delete the AgentCore stack, then the
resources you created by hand:

```bash
aws cloudformation delete-stack --region "$REGION" --stack-name AgentCore-meridianv2-default
aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name AgentCore-meridianv2-default

aws lambda delete-function --region "$REGION" --function-name meridian-catalog-tools
aws iam delete-role-policy --role-name MeridianCatalogToolsRole --policy-name meridian-catalog-tools
aws iam detach-role-policy --role-name MeridianCatalogToolsRole \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam detach-role-policy --role-name MeridianCatalogToolsRole \
  --policy-arn "arn:aws:iam::${ACCOUNT_ID}:policy/MeridianCatalogAuroraAccess"
aws iam delete-role --role-name MeridianCatalogToolsRole
aws ssm delete-parameters --region "$REGION" \
  --names /meridian/aurora/cluster_arn /meridian/aurora/secret_arn /meridian/aurora/database
```

In `jwt` mode, also delete the Gateway's request interceptor Lambda and its role, which
`release_identity.py interceptor` created outside the stack (it deletes only the tagged ones):

```bash
python meridian/scripts/release_identity.py interceptor-delete --apply --i-understand-this-changes-aws
```

The service logins' secrets and their managed policies (`MeridianBackendAuroraAccess`,
`MeridianGatewayAuroraAccess`, `MeridianIdentityAuroraAccess`, `MeridianCatalogAuroraAccess` and
`MeridianWorkflowAuroraAccess`) are not part of the stack either. Delete each login's
`meridian/aurora/<login>-login` secret (`backend`, `gateway`, `identity`, `catalog` and `workflow`)
and its policy as step 3 of
[Roll back the service logins and sign-in](OPERATIONS.md#roll-back-the-service-logins-and-sign-in)
says; when you are deleting the cluster as well, skip its database statements.

The catalog login has its own teardown, in the Roll back the service logins and sign-in section of
[Operations](OPERATIONS.md#roll-back-the-service-logins-and-sign-in).

The stack name is recorded as `stackName` in
`meridian/meridian_agentcore/agentcore/.cli/deployed-state.json`. The runtime and Lambda
log groups may remain after deletion; delete them in CloudWatch Logs if you do
not need them. The `traveler_identity_bindings` rows for deleted roles stay in
Aurora until you remove them or delete the database.
