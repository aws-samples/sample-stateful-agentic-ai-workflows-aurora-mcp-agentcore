# Meridian agent instructions

Read this at the start of every session. It covers what is specific to this repository; the
general contribution rules are in [CONTRIBUTING.md](../CONTRIBUTING.md).
Commands run from `meridian/` unless a line says otherwise. The Git root is one level up.

## 1. What this is and where things live

Meridian is a reference application for stateful agentic AI workflows with Amazon
Aurora, MCP and Amazon Bedrock AgentCore. A travel concierge climbs five phases: SQL, MCP,
retrieval, a production Concierge with memory, and a durable Workflow. Real sign-in
(Amazon Cognito) identifies the traveler at every hop. The request path and module roles are in
[STRUCTURE.md](STRUCTURE.md).

| Path | Contents |
| --- | --- |
| `backend/` | FastAPI app, routers, Strands agents (`agents/phase_01_sql` to `phase_05_workflow`), RDS Data API client in `db/`, MCP servers, AgentCore adapters |
| `frontend/` | React and Vite app; the `/showcase` surface; Vitest unit tests and Playwright in `e2e/` |
| `infra/` | CDK apps for the Aurora cluster and the hosted web app; Lambda sources in `infra/functions` |
| `meridian_agentcore/` | AgentCore CLI project: Runtimes `MeridianConcierge` and `MeridianWorkflow` in `app/`, the Gateway Lambda targets in `agentcore/gateway_targets` (`meridian_holds`, `meridian_catalog`), the Gateway request interceptor in `agentcore/interceptors`, the CDK app in `agentcore/cdk` |
| `scripts/` | Migrations in `scripts/migrations/`, provisioning and binding tools, release tools, identity proofs, the throwaway-Gateway harness in `scripts/gateway_harness/` |
| `tests/` | Pytest suite; `database`-marked tests need a live cluster |
| `docs/` | Operations, architecture, runbooks, learnings |
| `examples/` | SQL examples, plus `examples/langgraph/`, a persistence and pause/resume example (not the governed workflow) that the application never imports |
| `.local/` | Local scratch and receipts. Git-ignored. Never commit from it |

The Python version is 3.13 (the `Dockerfile` and CI). The local environment is `venv/`. Use
`venv/bin/python` and `venv/bin/ruff`, never the system Python.

## 2. Validation

The block below is what `.github/workflows/application-ci.yml` runs. A test
(`tests/test_agents_md.py`) fails when a line here is not a CI command, when a CI command is
missing here, or when a package script is missing.
Prefix Python tools with `venv/bin/` when running them locally.

```validation
# in .
python -m pip install pip==26.2.1
python -m pip install --require-hashes -r requirements-ci.txt
python -m pip install --require-hashes -r requirements.txt
python -m pip install --require-hashes --no-deps -r requirements-runtime-tests.txt
python -m pip install --require-hashes -r examples/langgraph/requirements.txt
ruff check backend scripts tests examples meridian_agentcore/app meridian_agentcore/agentcore/gateway_targets meridian_agentcore/agentcore/interceptors infra/functions
python -m pytest -m "not database" tests examples/langgraph/tests
python -m pip_audit -r requirements.txt --ignore-vuln CVE-2026-137940
python -m pip_audit -r requirements.txt -r requirements-runtime-tests.txt --ignore-vuln CVE-2026-137940
python -m pip_audit -r examples/langgraph/requirements.txt
python -m pip_audit -r requirements-ci.txt
python scripts/audit_runtime_dependencies.py
# Runtime contracts: CI runs the next block once per Runtime, ${{ matrix.runtime }} being
# MeridianConcierge, then MeridianWorkflow. Install uv 0.13.6 first (astral-sh/setup-uv).
python scripts/stage_concierge_runtime.py
python scripts/stage_workflow_runtime.py
uv venv .local/runtime-contract
uv pip install --python .local/runtime-contract/bin/python --no-deps --require-hashes -r meridian_agentcore/runtime-locks/${{ matrix.runtime }}.requirements.lock
.local/runtime-contract/bin/python scripts/check_runtime_contract.py ${{ matrix.runtime }}
# in meridian_agentcore/app/${{ matrix.runtime }}
uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.13 \
  --only-binary :all: \
  --output-file ../../runtime-locks/${{ matrix.runtime }}.requirements.lock
git diff --exit-code -- ../../runtime-locks/${{ matrix.runtime }}.requirements.lock
# in frontend
npm ci
npm run lint
npm run typecheck
npm run test:run
npm run build
npm audit --audit-level=high
npx playwright install --with-deps chromium
npm run test:accessibility
# in infra
npm ci
npm test
npm audit --audit-level=high
# in meridian_agentcore/agentcore/cdk
npm ci
npm run build
npm test -- --runInBand
npm run format:check
npm audit --audit-level=high
# in tools/agentcore-cli
npm ci
test "$(node_modules/.bin/agentcore --version)" = "$(node -p "require('./package.json').dependencies['@aws/agentcore']")"
npm audit --audit-level=high
# in ..
docker build --tag meridian-ci ./meridian
docker run --rm --network none --entrypoint python meridian-ci -m awslabs.postgres_mcp_server.server --help
test "$(docker run --rm --network none --entrypoint python meridian-ci -c 'import platform; print(platform.python_version())')" = "$(cat meridian/.python-version)"
```

- The `tools/agentcore-cli` lines run in the AgentCore CDK job, with
  `AGENTCORE_TELEMETRY_DISABLED=true` so the CLI sends no usage data from CI.
- The `docker` lines at the end are the `Dockerfile` build job: a network-less MCP server check
  and a check that the image runs the Python in `.python-version`. They run from the Git root.
- The Runtime contracts job runs once per Runtime with the staged copies, a lock check (a
  recompile with the pinned uv that must leave `meridian_agentcore/runtime-locks/` unchanged), a
  hashed install of that lock, and `scripts/check_runtime_contract.py`. To run it by hand, set
  `${{ matrix.runtime }}` to `MeridianConcierge`, then `MeridianWorkflow`; the lock check runs in
  the Runtime's folder under `meridian_agentcore/app/`.
- Every CI job sets `timeout-minutes`; the test fails when one does not.
- Dependencies: `requirements.in` is the source, `requirements.txt` the hashed lock. Update with
  `uv pip compile --generate-hashes --upgrade-package <name> --output-file requirements.txt
  requirements.in`. Run `venv/bin/pip check` after installing.
- `requirements-runtime-tests.txt` (from `requirements-runtime-tests.in`) holds only the
  Concierge Runtime's pinned `bedrock-agentcore`, so the Runtime tests that use its Memory session
  manager run in CI instead of skipping. Install it after the main lock with `--no-deps`; it never
  goes into `requirements.in`, which the production image installs. It must list no package the main
  lock also pins (a test fails otherwise): after changing `requirements.txt`, compile it again with
  the command in its header (`-c requirements.txt`) and keep only `bedrock-agentcore`.
- Complexity and line length are not in CI. Check files you touch with
  `venv/bin/ruff check --select C901,E501 --config 'lint.mccabe.max-complexity = 8' <files>`.
  The repository still has older violations; do not add new ones.
- Run only the tests that cover your change, then the `-m "not database"` suite before a commit.
  `venv/bin/python -m pytest --collect-only -q` lists tests offline. Unit tests get fake AWS
  credentials and no network from `tests/conftest.py`; never turn that off.
- `database`-marked tests need the live cluster. Tests for anything touching Aurora must read what
  the database holds afterwards, not a recorded call log: a fake has no column types,
  constraints or transactions, so it passes code that Aurora rejects.
- `-W error` cannot be used with pytest here. `pytest.ini` already filters one upstream warning.
- The Playwright suite runs ungated (`--mode e2e`) on port 4174 and never reads
  `frontend/.env.development.local`. The sign-in screen is covered by the `gated` project.
- If `npm` or `npx` is a shell alias that contains a `;` (some nvm setups), the `;` ends a
  chain such as `npm run a && npm run b`, so a failed gate is ignored. Call the real binary, run
  each gate as its own command, and read its exit status.
- `git apply` from a subdirectory silently skips paths outside it. From the Git root use
  `git apply --directory=meridian`, or use `patch -p1`.

## 3. Hard rules

Live tools. Anything that calls AWS needs explicit approval for that step from whoever owns the account. That covers
`scripts/release_identity.py`, `scripts/publish.py`, `scripts/prove_backend_login.py`,
`scripts/identity_proof.py`, `scripts/run_gateway_harness.py`, the provisioning, seed and bind
scripts, `scripts/sync_*` and `scripts/seed_*` tools, and `agentcore deploy`.

- Dry run first, read the plan, then ask. The bind scripts (`bind_current_identity.py`,
  `bind_gateway_workload.py`, `bind_web_backend_role.py`, `bind_workflow_runtime.py`) and
  `apply_rls_force_and_decoy.py` are dry runs unless given `--apply`. The provisioning, publish,
  release and harness tools need `--apply` plus `--i-understand-this-changes-aws` or
  `--i-understand-this-creates-aws-resources`. `seed_data.py` has no flag: a bare run is the setup
  route, and `require_empty_seed_tables` refuses a database that already holds packages or
  travelers (`--catalog-only` refreshes packages only).
  Never add a flag to skip a confirmation. Exit codes differ by tool; see `scripts/README.md`, and
  `docs/OPERATIONS.md#read-the-release-back` for `release_identity.py`.
- Run `scripts/apply_migrations.py` with `--pending` first and apply one migration at a time,
  with a rolled-back dry run before the real apply. With no flag it only lists and prints usage;
  nothing applies without `--only`.
- The AgentCore CLI is pinned to one release, `AGENTCORE_CLI_VERSION` in
  `scripts/identity_release/settings.py` (1.7.0, from npm's `latest` tag), installed from the
  lockfile in `tools/agentcore-cli` (`npm ci` there). The release tools run that copy and refuse to
  plan or deploy when `--version` reports anything else, or while the CLI's dependency management
  is on (`agentcore config disableDependencyManagement true`). Never run the unscoped
  `npx agentcore`, a global install, or a `-preview`, `rc` or `alpha` build. Never run
  `agentcore deploy` bare: CLI 1.x does not write the resource IDs the render reads, so
  `release_identity.py deploy` writes them after each deploy (`record` rebuilds them).
- Never run release or publish tools "to check". `check` subcommands that only read still call AWS.

Secrets and identifiers. Never print, log, paste into a doc or commit credentials, tokens, secret
values, Cognito pool or client ids, the hosted-UI host, or 12-digit AWS account ids.

- Mask an account id as `<acct>`. Fake ids in tests are 123456789012, 111122223333 and
  999999999999. Use only those.
- Tokens are minted into memory or an inherited pipe, never a file or an argument.
- Passwords live in AWS Secrets Manager and the macOS Keychain. `.env` is git-ignored.
- A receipt binds to the Git HEAD sha. A live proof needs a clean, committed tree, so commit the
  change, then run the proof (after approval).
- Do not write real receipts, screenshots with identifiers, or captured responses into tracked
  files. They belong in `.local/`.

## 4. Architecture facts not to break

- Identity path: a Cognito access token is verified at the backend, both Runtimes and the Gateway.
  The traveler comes from the verified claim, never from a request body or a tool argument. The
  browser path uses the alias `me`; `authorize_traveler` resolves it (`backend/http_auth.py`).
- RLS is pinned per transaction. `scoped_session` in `backend/db/rds_data_client.py` steps down to
  `meridian_app` with `SET LOCAL ROLE`. The master login is not subject to RLS even with FORCE, so
  any read outside a scoped session bypasses every policy. Test cleanup and seeding rely on that;
  deployed workloads must not, so they connect as the service logins below, never as the master.
- FORCE-RLS tables need `app.current_traveler_id` set; `bookings` also needs `app.agent_type`. A
  read without the pins silently matches zero rows, so an empty result is not proof of no data.
- Least-privilege logins: `meridian_backend`, `meridian_gateway`, `meridian_identity`,
  `meridian_catalog`, `meridian_workflow`. None bypasses RLS. The backend reads an admin count only
  through the definer function `backend_admin_count` (`backend/db/admin_counts.py`). Each login
  has statement, lock and idle-transaction timeouts (migration 031).
- The booking write functions are owned by `meridian_booking_owner` (migration 032), which RLS
  binds: its writes must pass the traveler-scope policies. Never move them back to the master.
- `MERIDIAN_AGENTCORE_AUTH` is `iam` (default, also when unset) or `jwt`. Only the files in
  `BRANCHING_FILES` in `tests/test_identity_switch_matrix.py` may branch on the mode. Add a row
  there with a test, or do not branch. `backend/agentcore/auth_mode.py` is the one definition.
- Phase 5 is a Strands Graph on the `MeridianWorkflow` Runtime. State is Aurora snapshots in
  `workflow_snapshots`, with a worker lease and fenced writes. A snapshot is capped at 900,000
  bytes (`backend/agents/phase_05_workflow/snapshot_storage.py`). The other graph framework appears only in
  `examples/langgraph/`; `tests/test_app_never_imports_langgraph.py` guards it.
- `meridian_agentcore/app/MeridianWorkflow/backend/` is generated by
  `scripts/stage_workflow_runtime.py`. Edit the source under `backend/`, not the copy.
- `meridian_agentcore/app/MeridianConcierge/concierge_definition.py` is generated by
  `scripts/stage_concierge_runtime.py`. Edit `backend/agents/concierge_definition.py`, not the copy.
- Data API limits, as measured: a response over 1 MB fails; the 64 KB row limit in
  some AWS posts does not apply. Size guards target the 1 MB response.
- Migrations in `scripts/migrations/` are append-only. Never edit or reorder an applied file; add
  the next number. Apply them to a live cluster only with approval, as above.
- The holds Lambda and every booking go through the governed Gateway path. No catalog agent
  writes a booking directly. The Phase 5 workflow searches the catalog through
  `MeridianCatalog___hybrid_trip_search` and gives a hold back through
  `MeridianHolds___release_hold`, as the caller (the access token in `jwt` mode). The
  release carries the run's execution id, and the Lambda refuses it when another worker owns
  the run. The workflow's availability, memory and read-back reads are scoped Aurora reads
  under the workflow login. `tests/test_no_direct_booking_writes.py` fails when application
  code writes booking rows itself.
- Each workflow run that starts attempts one final `agent_audit_log` row (`operation =
  'workflow_run'`) naming the verified Cognito subject (in `jwt` mode), the Gateway calls in `tool_calls` and
  the ending error in `turn_error`. A hard kill or audit-write failure can omit that row.
  The Gateway commits `booking_action_audit` with each successful booking action or target
  replay. It records application attribution and service correlation IDs, not a native Cedar
  decision. Gateway failures reach spans, snapshots, logs and the
  Runtime's error event as a code or a fixed phrase, never as the Gateway's own text.

## 5. Copy and style

These apply to user-facing text, docs, test names and test strings.

- No middle dots, em dashes or en dashes. Use a comma, a colon, a period or a hyphen.
- Write "Amazon Aurora" for Aurora, like the other services (Amazon Bedrock, Amazon Cognito).
  Aurora never takes the "AWS" prefix; the copy guards reject it.
- Never promise or call the product a demo or "demos".
- Phase 5 wording is "snapshot" or "saved step", not "checkpoint". LangGraph is never named
  outside `examples/langgraph/`.
- Plain, professional voice. No inflated or promotional phrasing, no filler.
- Enforced by `frontend/src/showcase/lib/__tests__/copyGuard.test.ts` (frontend sources) and
  `tests/test_docs_copy.py` (tracked Markdown, including this file). Fix the text, not the guard.
- Model replies get the same punctuation in `backend/concierge_voice.py` (`direct_reply` and its
  stream), before they are shown or saved; `tests/test_concierge_voice.py` covers every split.

## 6. Working conventions

- Tests first. Write the failing test, watch it fail for the right reason, then fix. Prove a
  safety test by breaking the guarded code (a mutation) and seeing it fail.
- Reviews are read-only. A reviewer reports; it does not edit.
- Another agent or person may share the working tree. Stage by explicit path, check
  `git diff --cached --name-only` first, and never run `git add -A` or `git add .`. Do not stash,
  reset or revert work you did not make.
- Commit subject: imperative mood, at most 72 characters. Add no tool-generated trailers or
  attribution lines.
- Contribute through pull requests, as [CONTRIBUTING.md](../CONTRIBUTING.md) describes. Never
  rewrite published history or force push.
- Leave scratch clean: stop servers you started and remove temp directories and worktrees you
  made.
- Do not widen scope. If you see adjacent breakage, report it.

## 7. Which document to open

| Need | Open |
| --- | --- |
| Request path and module roles | [STRUCTURE.md](STRUCTURE.md) |
| Setup, runbooks, sign-in, identity switch, proofs, publishing, troubleshooting | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| Runtime, Gateway, Memory and Cedar deployment steps | [docs/AGENTCORE_DEPLOY_RUNBOOK.md](docs/AGENTCORE_DEPLOY_RUNBOOK.md) |
| Snapshots, leases, memory, transactions, recovery | [docs/STATEFUL_ARCHITECTURE.md](docs/STATEFUL_ARCHITECTURE.md) |
| Whether Aurora should verify a signed traveler scope | [docs/SIGNED_SCOPE_EVALUATION.md](docs/SIGNED_SCOPE_EVALUATION.md) |
| AgentCore, Cedar and Lambda behavior that shaped the code | [docs/AGENTCORE_LEARNINGS.md](docs/AGENTCORE_LEARNINGS.md) |
| What each script writes, and each tool's exit codes | [scripts/README.md](scripts/README.md) |
| Dependency audit status and safe lock updates | [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) |
| Agent modules by phase | [backend/agents/README.md](backend/agents/README.md) |
| AgentCore project layout and rendered config | [meridian_agentcore/README.md](meridian_agentcore/README.md) |
| All other docs | [docs/README.md](docs/README.md) |
