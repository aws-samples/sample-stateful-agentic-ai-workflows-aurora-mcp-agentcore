# AgentCore and hosting notes

Behavior of AgentCore, Cedar and App Runner that shaped Meridian's code and
deployment steps. Each note names the code or step it explains.

## AgentCore Gateway and Runtime

- **A gateway needs targets.** Creating a gateway is not enough: `tools/call` fails until at least one target is attached.
- **Targets must be reachable from AWS.** The gateway runs in AWS, so a `localhost` endpoint cannot be a target; use Lambda, API Gateway or a public MCP server.
- **Tool names carry the target name.** Once a target is attached, a tool is called as `<TargetName>___<toolName>`, for example `MeridianCatalog___hybrid_trip_search`.
- **Runtime session IDs have a minimum length.** `runtimeSessionId` must be at least 33 characters; `_build_runtime_session_id` in `backend/agentcore/runtime.py` builds one from the conversation ID.
- **Embedding dimensions must match the database.** Cohere Embed v4 can return 1536 dimensions unless `output_dimension=1024` is set, which the pgvector columns require.
- **Keep the resources in one Region.** The runtime, gateway and Lambda targets are deployed in the Aurora cluster's Region.
- **The runtime owns the tool loop.** In Strands, `MCPClient(url=..., auth_provider=GatewaySigV4(...))` signs MCP requests with the runtime's execution role. In `jwt` mode the client sends the caller's access token as `Authorization: Bearer` instead (`gateway_client_arguments` in `gateway_auth.py`). The CDK app sets `AGENTCORE_GATEWAY_<NAME>_URL` and `MEMORY_<NAME>_ID` on the runtime and grants `bedrock-agentcore:InvokeGateway` and the memory permissions.
- **Observability needs two settings.** The CLI wraps the entrypoint with `opentelemetry-instrument`; `AGENT_OBSERVABILITY_ENABLED=true`, `OTEL_PYTHON_DISTRO=aws_distro` and `OTEL_PYTHON_CONFIGURATOR=aws_configurator` send spans and logs, with the trace ID, to the runtime's log group (`spans` and `otel-rt-logs` streams).
- **`GetGateway` returns the policy engine under `policyEngineConfiguration.arn`**, not `policyEngineArn`.
- **A renamed target is a replacement.** Create the new target, then delete the old.
- **A Cedar rule is validated against the tools that exist,** so a release that renames a target deploys the new target first and the rules second.
- **Cedar sees arguments, not rows.** `loyalty_balance` is bound to the token's traveler by the argument, and the holds Lambda checks the grant and reads under RLS.
- **`agentcore deploy` of an existing Gateway cannot change its authorizer type.**
- **Run the pinned CLI, never the unscoped `npx agentcore`.** Unscoped `npx` can resolve an older cached CLI whose bundled CDK toolkit cannot read the cloud assembly schema the project's `aws-cdk-lib` emits. The release tools run `@aws/agentcore@1.7.0` from `tools/agentcore-cli`, installed by `npm ci` from its lockfile, because the 1.x package ships no shrinkwrap.
- **CLI 1.x does not record resource IDs.** It keeps only the stack's ARN in `agentcore/.cli/deployed-state.json` and reads IDs from the stack's exports when it needs one, keeping whatever 0.x entries the file already had, unchanged. The render reads its stage from those entries, so `release_identity.py deploy` rewrites them from the stack's outputs after each deploy, `release_identity.py record` does it on demand, and `sync_agentcore_env.py` does it before it writes `.env`.
- **CLI 1.x manages the CDK app's dependencies unless told not to.** With its default settings, `agentcore deploy` pins `aws-cdk-lib` back to the release it vends, or refuses a newer pin. `agentcore config disableDependencyManagement true` turns that off; the release tool checks it.
- **CLI 1.x adds notices after `--version`.** Its first run for a user prints a usage-analytics notice, and a run after npm has a newer release prints `Update available`, both on stderr after the version line. `AGENTCORE_TELEMETRY_DISABLED=true` stops the data, not the notice. CI compares stdout only, and the release tool takes the line shaped like a version.
- **A stack refactor mints a Runtime version.** `agentcore migrate --yes` renames logical IDs with a CloudFormation stack refactor; CloudFormation rewrites each resource's `aws:cloudformation:logical-id` tag, and AgentCore Runtime records that as a new version with the same configuration (15 Dec 2026: Workflow 24 to 25, Concierge 39 to 40, every field identical, `DEFAULT` moved to the new version, still V1).
- **`agentcore migrate --yes` rewrites the project.** Besides the stack refactor, it writes the converted project files and the CLI's own CDK app over the project and runs `npm install` there. Meridian ran it once, in a scratch copy of the 0.x project; the repo's 1.x app was then deployed by `release_identity.py deploy`.
- **The V1 check reads the deployed template.** The pinned botocore (1.43.72) has no `platformVersion` in `GetAgentRuntime`'s model, so the client drops the field even when the service sends it, and a check that reads it reports `None` for a Runtime on V1. `release_identity.py deploy` reads `PlatformVersion` from the stack's deployed template instead, as the runbook does, and its tests answer through a real client stubbed to the pinned model, which refuses a field the model does not have.
- **CLI 1.7.0 turns on Transaction Search for the account.** When it is off, `agentcore deploy` sends X-Ray trace segments to CloudWatch Logs and sets the `Default` indexing rule to 100 percent, which is billed past the free 1 percent. It changes nothing when Transaction Search is already active, as it is in Meridian's account.
- **Every synth leaves the Runtimes' code zips in the OS temp folder.** `@aws/agentcore-cdk` (`PythonBundledCodeZipAsset`, the same in 0.1.0-alpha.47 and 1.0.0) writes `<AgentName>-<uuid>.zip` there and never deletes it, about 80 MB for Meridian's two Runtimes and the holds target. `deploy_order.run_command` gives each `agentcore build`, `cdk diff` and `agentcore deploy` run its own temp folder and removes it, and the CDK app's Jest run does the same in `test/temp-folder.setup.js`. A hand-run `agentcore deploy` still leaves them; delete the `Meridian*.zip` files in `$TMPDIR` afterwards.

## Cedar policies

- **Cedar has no floating-point type.** Every amount a policy compares is an integer number of cents (`totalCents`, `budgetCeilingCents`).
- **`context.input.<arg>` needs a required argument.** The policy validator accepts only arguments the tool schema marks `required`, so every argument a policy names is required.
- **Do not deploy a `forbid` next to its `permit` in one update.** CloudFormation creates policies in parallel; the forbid is validated before the permit exists and `FAIL_ON_ANY_FINDINGS` rejects it as overly restrictive. One permit with all conditions in `when` deploys reliably, and the default deny covers every other call.
- **An unconditional `permit` needs `IGNORE_ALL_FINDINGS`.** Since December 2026 (it deployed cleanly on 2 December), AgentCore Policy rejects a `permit` with no `when` or `unless` under `FAIL_ON_ANY_FINDINGS`, the service default, with "Overly Permissive: Policy Engine will allow every request for the specified principal, action and resource combination". `meridian_read_tools` is that breadth on purpose, so it alone uses `IGNORE_ALL_FINDINGS`; schema checks still run in that mode, and a permit naming an unpublished action still fails with "unrecognized action". Every conditional permit and every `forbid` keeps `FAIL_ON_ANY_FINDINGS`. Never add a tautological `when` to satisfy the analyzer. `test_only_the_unconditional_permit_skips_the_overly_permissive_finding` holds the list. [Policy validation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-validation-overview.html).
- **Policies need the gateway and its tools first.** A policy names the gateway ARN and is validated against the gateway's tool schema, so a new deployment creates the gateway and targets before the policy engine. `scripts/render_agentcore_config.py` leaves the policies out until the gateway exists. The CDK constructs grant the gateway role `GetPolicyEngine`, `AuthorizeAction` and `PartiallyAuthorizeActions`.
- **The model retries a refused hold.** Without a guard, the model called the hold tool repeatedly after a deny. The runtime hook settles the hold once per turn, cancels further attempts, and replaces the raw gateway error with the explained decision so the reply names the reason.

## Gateway Lambda targets

- **A CDK-built `lambda` target has no environment variables.** The holds Lambda reads the cluster ARN, secret ARN and database name from SSM Parameter Store (`scripts/publish_gateway_parameters.py`), and its `iamPolicy` in the template is scoped to those parameters, the cluster and the secret.
- **The gateway Lambda is a workload.** Its execution role needs its own row in `traveler_identity_bindings` (`scripts/bind_gateway_workload.py`). The subject is the role's `RoleId`, the first part of `sts:GetCallerIdentity`'s `UserId` inside the function.
- **Phase 5 holds go through the gateway too.** The workflow node passes its saved `holdRequestId`, `bookingId` and `executionId`; the Lambda re-checks the worker lease with `SELECT ... FOR UPDATE` inside the write transaction, so Cedar sees every hold and a restarted worker replays the same booking.
- **A cold worker needs a lease longer than its first nodes.** The search and availability nodes block the event loop for several seconds, so the first heartbeat is late; `scripts/kill_and_resume_proof.py` defaults to a 20-second lease; the runner itself uses 60 seconds with a 10-second heartbeat.

## Workflow Runtime

- **A Runtime session id outlives its microVM.** The backend derives the session id from the traveler and thread (`workflow_session_id`), so a stopped session that is resumed starts a new microVM on the same id. Nothing on the microVM is state; the newest row in `workflow_snapshots` is.
- **Strands saves the answer before it deactivates the interrupt.** In Strands 1.57.2, a worker killed in the node after a traveler's answer leaves a snapshot that asks for the answers again. `ResumableStorage` repairs it on read, which is why `strands-agents` is pinned to `1.57.2` and `tests/test_strands_pin.py` checks the pin.
- **A retried step can leave the Graph marked failed.** The runner reports success only when `synthesize` is among the completed nodes.
- **The workflow runs as its own login.** `meridian_workflow` is NOBYPASSRLS and owns nothing, so each snapshot statement pins the traveler in its own transaction and the RLS policies decide what it sees. Re-running `scripts/provision_workflow_login.py` rotates its password.
- **Publishing needs the Runtime READY.** `scripts/publish.py` refuses to publish unless `MeridianWorkflow` is READY.

## App Runner hosting

- **Pin the CDK Region.** `infra/bin/meridian-web.ts` uses `MERIDIAN_WEB_REGION` (default `us-east-1`) instead of the shell's default Region.
- **App Runner needs the complete secret ARN**, with its six-character suffix, to read a Secrets Manager value at deployment; a partial ARN fails with "unable to retrieve secret from asm".
- **App Runner roles must exist before the service deploys.** A service whose instance or ECR access role was created seconds earlier failed with "Failed to deploy your application image" and no application log. The roles live in their own stack (`MeridianWebRoles`), which `scripts/publish.py` deploys first, and the publisher waits another 30 seconds for IAM changes to propagate before it updates the service.
- **The port must open quickly.** On one vCPU the backend needs close to thirty seconds to import its dependencies, and App Runner failed deployments whose port opened that late. `backend/launch.py` binds port 8000 immediately and hands the socket to uvicorn with `--fd`; early connections wait in the kernel backlog until startup completes.
- **App Runner does not run the start command through a shell.** Quotes are literal and `sh -c '...'` fails.
- **CloudTrail shows what CloudFormation sends.** `lookup-events` on `CreateService` shows the fields the resource handler adds, which helps when a service created by a stack fails and the same service created by the CLI works. The App Runner service itself is managed outside CloudFormation; `scripts/publish.py` updates it through the SDK.

## Gateway authorizer: what the first three windows showed

- **An existing Gateway's authorizer type can never change.** The first window failed when
  `agentcore deploy -y` reported "Authorizer type cannot be updated for an existing gateway"; the
  third window got the same words from `UpdateGateway`. The CloudFormation resource specification lists no
  property of the Gateway as causing replacement, so a name change does not help either: only a new
  construct id (a new Gateway name in the specification) creates a new Gateway.
- **The stack cannot hold the old and the new Gateway.** Two Gateways with the same target names fail
  synthesis (the CDK adds target outputs at stack scope under one construct id), and the holds Lambda is named
  `<project>-MeridianHolds`, so a single deploy that swaps Gateways would create the new function before it
  deletes the old one. The jwt Gateway is therefore built in four deploys, and the old Gateway is deleted by the
  first. A target name is the prefix of every tool name, so renaming targets to avoid this was not chosen.
- **A rule is validated against the tools that exist**, so the holds target is deployed before the Cedar rules.
- **The interceptor is outside the template.** The installed `@aws/agentcore-cdk` never sets
  `InterceptorConfigurations`, and an update that omits it detaches the interceptor (harness check C5). It is
  attached after the last stage; `check` is the drift read after any later deploy that updates the Gateway.
- **The jwt deploy takes `InvokeGateway` off the Runtime roles** (the CDK adds it only for `AWS_IAM`
  Gateways), and `UpdateAgentRuntime` does not put it back, so a rollback to IAM needs the staged IAM render.
  `check --expect iam` reads both roles.
- **The holds role is new**, so the holds Lambda needs `bind_gateway_workload.py` again, and it reads the
  gateway secret from the moment stage two creates it; the SSM parameter moves after that stage.
- **The deploy plan is text.** CLI 1.x has no `deploy --diff`, so the release tool runs `agentcore build` and then
  the CDK CLI's `cdk diff --method template` on that cloud assembly; the plan gate reads the CDK diff lines
  (the format seen live for the complete stage with CLI 0.31.2, saved masked in `tests/fixtures/real_plans/`;
  stages 1 to 3 not yet seen).

## Gateway identity: what the harness measured

The throwaway-Gateway harness (`scripts/run_gateway_harness.py`) answered the questions the design depended on, on a
separate Gateway that it created and deleted, before anything was released. The rows are the harness's own.

| Row | Question | Measured |
| --- | --- | --- |
| Q1 | Does the interceptor run before Cedar? | Yes. Cedar saw the rewritten traveler id, the deny rule passed, and the target ran with the decoy's id. |
| Q2 | Does the Gateway re-validate rewritten arguments against the tool schema? | Not measured (UNKNOWN). Cedar denies a retyped or removed `travelerId` first, which masks the schema check. A required argument omitted by the caller is not rejected before the interceptor. Measuring it needs a Gateway whose engine holds only `permit_all`. |
| Q3 | Does any token claim reach the Lambda? | No. The target event is the argument object (`note`, `travelerId`); the client context holds only `bedrockAgentCore*` ids. No claim or token reaches the target. |
| Q4 | Does the interceptor replace a traveler the caller named? | PASS. A decoy token naming Jordan's id reached the target with the decoy's id. |
| Q5 | Does Cedar alone deny the decoy? | Yes. Cedar alone denied the decoy's call naming Jordan's id, so a Cedar-only release is available. |
| C1 | Does Jordan's own token reach the target as Jordan? | PASS |
| C2 | Does the Gateway accept the interceptor's refusal shape? | PASS. A 200 result with `isError` reaches the MCP client as a tool error whose text begins `Identity Check Failed: `. |
| C3 | Does the Policy validator accept the traveler-binding rule? | PASS. It accepts `forbid ... unless { hasTag && has travelerId && getTag != "" && getTag == input }` under `FAIL_ON_ANY_FINDINGS`. It rejected the earlier `!(hasTag) \|\| ...` form: the validator cannot carry the guard through the negated `\|\|`. |
| C4 | Do `initialize` and `tools/list` still work? | PASS. Both pass through the interceptor. |
| C5 | Does an update without the interceptor detach it? | PASS. `update_gateway` without `interceptorConfigurations` leaves no interceptor attached, so one call is the rollback. |

The design that shipped is `both`, with `MERIDIAN_GATEWAY_ENFORCEMENT` unset: the interceptor replaces `travelerId`
with the token's traveler, and Cedar denies a mismatch if the interceptor is detached. While it is attached, Cedar
sees only the rewritten id (Q1). Cedar alone (`cedar`) is a valid fallback because of Q5. The
Cedar denial text was not stored by the run; it is known only as `Tool Execution Denied` in an `isError` result, so
the identity proof attributes a Gateway refusal by the change in `traveler_access_audit` deny rows or by a
recognised refusal text or code, and counts nothing else as a refusal. The identity proof records, in every receipt, which part of the
Gateway refused the decoy.

## Why two directories

- `meridian/` is the application: backend, frontend, tests and scripts.
- `meridian/meridian_agentcore/` is the AgentCore CLI project: the declarative
  configuration, the runtime and gateway target code, and the CDK app that
  deploys them.

The application reads deployed IDs from `.env` or from the CLI's deployment
state at run time.
