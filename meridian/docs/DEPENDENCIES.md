# Dependency maintenance

Application Python dependencies are hash-locked in `requirements.txt`, generated
from `requirements.in`. Node projects keep their own `package-lock.json`; there
is no Node package at `meridian/` itself.

`requirements-runtime-tests.txt` (hash-locked from `requirements-runtime-tests.in`, built with
`-c requirements.txt`) holds one package, `bedrock-agentcore`, at the version the Concierge
Runtime pins. It is for tests only: CI installs it after the main lock with `--no-deps` so the
Runtime tests that use its Memory session manager run instead of skipping, and the production
backend image never installs it. A test fails when its version differs from the Runtime's pin,
and when it lists any package that `requirements.txt` also locks, because the second install would
move that package off the main lock. After any change to `requirements.txt`, compile the file again
with the command in its header and keep only the packages the main lock does not have (today, only
`bedrock-agentcore`). Audit it together with the main lock,
`python -m pip_audit -r requirements.txt -r requirements-runtime-tests.txt`: on its own, pip-audit's
hash check rejects `bedrock-agentcore`'s unpinned dependencies, which the main lock pins.

The version match covers the SDK only. The Runtime tests still run on the main lock's `mcp`
1.30.0 and `botocore` 1.43.72, while the Runtime ships `mcp` 2.3.0 and `botocore` 1.43.107
(`meridian_agentcore/app/MeridianConcierge/pyproject.toml`, whose `constraint-dependencies` pin the
rest of its set). The backend-integrated Runtime tests need the backend's 1.x MCP server. A separate
`runtime-contracts` CI job installs each Runtime's committed lock (see below) in an isolated
environment, verifies the installed versions and runs `scripts/check_runtime_contract.py`.
It exercises MCP stdio listing/calls, trusted argument binding, hold result/uncertainty handling,
and Strands Graph pause/resume over retained storage. It blocks TCP in both processes.
This complements the backend suite; live Gateway and Aurora acceptance are still required.

## Runtime locks

Each Runtime has a hashed lock outside its `codeLocation`, so the lock is not packaged into the
deployed code zip: `meridian_agentcore/runtime-locks/MeridianConcierge.requirements.lock` and
`MeridianWorkflow.requirements.lock`. They cover every package in the Runtime's resolution (118
each), with the `mcp==2.3.0` override applied. The `runtime-contracts` job installs the lock for its
Runtime with `uv pip install --no-deps --require-hashes`, then runs `check_runtime_contract.py`.

A lock is compiled from the Runtime's `pyproject.toml` with uv 0.13.6, the version CI pins:

```sh
cd meridian_agentcore/app/<Runtime>
uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.13 \
  --only-binary :all: --output-file ../../runtime-locks/<Runtime>.requirements.lock
```

`--universal` makes one lock for every platform: it carries the hashes of the x86_64 wheels CI
installs and the aarch64 wheels the Runtime runs, and marks the packages that only some platforms
need (`pywin32`, `httpx2-jsfetch`). `--only-binary :all:` matches the AgentCore CLI, which installs
wheels only. Because the output file already exists, uv keeps its versions and changes only what the
`pyproject.toml` requires; use `--upgrade-package <name>` to move one package.

The job has a `Runtime lock is current` step that runs the same command and fails on any diff
(`git diff --exit-code`), so a `pyproject.toml` change without a lock update fails CI.
`tests/test_runtime_locks.py` checks offline that every `==` pin, override and constraint in the
`pyproject.toml` agrees with the lock, that every lock entry has a hash, and that CI installs and
checks the lock.

Deploy does not read these locks. The AgentCore CLI (1.7.0, through `@aws/agentcore-cdk`) runs
`uv pip install -r pyproject.toml --target <staging> --python-version 3.13 --python-platform
aarch64-manylinux2014 --only-binary :all:` (retrying `aarch64-manylinux_2_28` and
`aarch64-manylinux_2_34`), which resolves from `pyproject.toml` with its `[tool.uv]` overrides and
constraints. A `uv.lock` beside a Runtime's `pyproject.toml` would change that: 1.x exports it and
installs the exported requirements instead. The Runtime folders have none, and must not get one
without a decision to deploy from it. Those constraints pin every package, so deploy and the lock
resolve the same versions today (the lock adds the two platform-marked packages above). They agree
because of the pins, not because deploy reads the lock.

## Audit status - December 15, 2026

Twelve open Dependabot alerts on December 15, 2026. All twelve are fixed: eight by the first change,
four by moving both CDK projects to `aws-cdk-lib` 2.279.0 with the AgentCore CLI 1.7.0.

- `examples/langgraph`: `langgraph` 1.2.11 to 1.2.25 (GHSA-3fx2-cqw9-xr3c, fixed in 1.2.14), which
  moves `langgraph-prebuilt` to 1.1.3. `langgraph-sdk` 0.4.17 was already past the fix.
- Frontend: ESLint 8 to 10.17.0 with a flat config (`eslint.config.js`), `typescript-eslint` 8.76.0,
  `eslint-plugin-react-hooks` 7.1.1 (only its two classic rules, as before) and
  `eslint-plugin-react-refresh` 0.5.8. This removes `glob` 7 and `rimraf` 3 (GHSA-c6wh-w8c3-cv3g) and
  leaves `minimatch` 11.0.13 only (GHSA-c859-jr93-m5j4, GHSA-g3hv-75wg-m249). ESLint 10's recommended
  set adds `preserve-caught-error`, so `src/api/client.ts` passes the caught error as `cause`.
  `npm audit` reports nothing.
- AgentCore CDK: `@aws-sdk/xml-builder` 3.972.45 no longer depends on `fast-xml-parser`, so
  GHSA-7cfw-w2rf-f3jc and GHSA-474x-hrwr-fgx4 leave the lock with it.
- AgentCore CDK overrides `glob` to 14.0.9 and `minimatch` to 11.0.13 (GHSA-c6wh-w8c3-cv3g,
  GHSA-qxr8-q827-836c). Only those majors are fixed, and Jest 30.5.2 and `test-exclude` 8.0.0, the
  latest releases, still ask for `glob` 13 and `minimatch` 10. Both run only under Jest. Drop each
  override when Jest and `test-exclude` accept the fixed major.
- The last four, GHSA-c859-jr93-m5j4 and GHSA-g3hv-75wg-m249 in both CDK projects, were the
  `minimatch` 10.2.5 that `aws-cdk-lib` 2.273.0 bundles; an override cannot reach a bundled package.
  `aws-cdk-lib` 2.279.0 bundles `minimatch` 11.0.12, and both projects now pin it with the CDK CLI
  `aws-cdk` 2.1150.0 (2.1126.0 refuses its cloud assembly schema 55). The AgentCore CLI 0.31.2
  could not read schema 55, so the AgentCore project moved with it:
  - `@aws/agentcore` 1.7.0 (npm's `latest` tag, a stable release) and `@aws/agentcore-cdk` 1.7.0,
    which replaces the pre-release 0.1.0-alpha.47 and its named exception. The CLI ships no
    shrinkwrap, so `tools/agentcore-cli` installs it from a lockfile, with overrides that move
    `zod` to 4.6.7 and the OpenTelemetry JS packages to 2.10.0 and 0.221.0; its `npm audit`
    reports nothing.
  - The project is in the 1.x format (`"version": 2`, `"migratedFrom": "v1"`, which keeps the
    physical names 0.x created), and each Runtime names `platformVersion: V1` in it.
  - CLI 1.x writes no resource IDs into its state file, so the release tool writes them from the
    stack's outputs (`stack_state.py`); it plans with `agentcore build` and `cdk diff`, since
    `deploy --diff` is gone, and deploys with `--skip-bootstrap`.
  - With its default settings the CLI would pin `aws-cdk-lib` back to the release it vends;
    `agentcore config disableDependencyManagement true` turns that off, and the release tool
    refuses to deploy without it.
- `aws-cdk-lib` 2.279.0 checks every synthesized template against CloudFormation rules and prints
  the findings as warnings. The web infrastructure acknowledges three, each on its construct with
  the reason: W3697 on the App Runner service (the rule says App Runner is in maintenance mode since
  March 31, 2026; the Amazon ECS Express Mode stack is the way off it), W3010 on the Aurora reader
  (its zone is chosen at deploy time) and F0001 on `MeridianWebBackend` (it has no resources only
  when built outside the CDK CLI, as in the tests). The Aurora reader's dependency on the writer
  moves from the deprecated `addDependency` to `addResourceDependency`; the templates are
  unchanged.

## Audit status - November 15, 2026

- Backend lock: GHSA-mf5v-w3w3-f6cg (CVE-2026-126360), slow `traceparent` parsing in
  `opentelemetry-api` before 1.45.2, is fixed by moving the OpenTelemetry release set together:
  `opentelemetry-api` and `opentelemetry-sdk` 1.45.1 to 1.45.2, and `opentelemetry-semantic-conventions`,
  `opentelemetry-instrumentation` and `opentelemetry-instrumentation-threading` 0.66b1 to 0.66b2, the
  versions `opentelemetry-sdk` 1.45.2 requires. No other line of `requirements.txt` changed. All three
  `pip_audit` lines report no known vulnerabilities, and the `-m "not database"` suite passes.
- Runtime manifests: the same advisory is fixed by the same matched release set. `aws-opentelemetry-distro`
  0.22.0, the newest release, still pins 1.45.1 / 0.66b1, so on the owner's decision (15 Nov 2026) each
  Runtime overrides its 59 OpenTelemetry packages to 1.45.2 / 0.66b2 in `[tool.uv] override-dependencies`
  (the two packages that version on their own, `opentelemetry-propagator-aws-xray` and
  `opentelemetry-sdk-extension-aws`, stay). Moving the whole set keeps every package on the versions its
  neighbours declare; the distro logs a version-mismatch warning at start and still configures tracing,
  exports spans and round-trips `traceparent` (checked against the installed lock). Both locks change only
  OpenTelemetry lines, `scripts/audit_runtime_dependencies.py` reports no known vulnerabilities and ignores
  nothing, and the runtime contract passes for both Runtimes.
  `tests/test_runtime_dependencies.py` fails when the distro moves: then take its pins and drop these overrides.

## Advisory updates - December 22, 2026

- Frontend development tools: `vite` 7.3.7 to 7.3.8 (GHSA-p4f5-76q4-ffq7, critical), `jsdom` 23.2.0 to
  29.1.1 so that `parse5` moves to 8.1.1 (GHSA-wp8c-jm64-5g84, high), and `semver` 6.3.1 to 6.3.2
  (GHSA-rfgr-cjwv-66j6). None of them ships in the built site. `npm audit` reports nothing.
- `pillow`: removed from `requirements.in` and the production image. CVE-2026-137940
  (GHSA-rr9w-vmjp-9cg9, medium) had no fixed release, and only `scripts/install_catalog_images.py`, a
  one-off artwork tool, uses it. Install Pillow in a separate environment to run that script or its test;
  the test skips without it.

## Audit status - November 7, 2026

- Backend plus Runtime-test lock: no known vulnerabilities reported by `pip_audit`.
- Both complete Runtime manifests: no known vulnerabilities reported by the separate auditor.
- Frontend: six moderate transitive development-tool findings, rooted in `minimatch`.
- AgentCore CDK: four low and eighteen moderate findings across `deepmerge`, `glob`, `minimatch`
  and their dependents. These are synthesis/test tooling, not packages in the Python Runtime.
- Both Node projects pass the repository's high/critical severity gate. The findings above
  remain visible; a passing gate does not mean an empty advisory report. Do not use
  `npm audit fix --force`, which proposes breaking Jest/parser downgrades. Resolve them through
  a compatible parent-package/CLI update and revalidate synthesis, preserving schema 54 until
  the AgentCore CLI is upgraded.

## CDK projects - November 3, 2026

- Web and AgentCore CDK projects: `npm audit --audit-level=high` reports no high or critical
  finding after moving `aws-cdk-lib` from 2.265.0 to 2.273.0, which bundles the patched
  `brace-expansion` 5.0.12 (GHSA-qhr7-859c-m2p7, GHSA-6j4f-fj2g-mc7p, GHSA-q2hr-2g5m-vwhr). Both
  CI jobs run a plain `npm audit --audit-level=high` again; the exception script is gone.
- One moderate finding remains: the `minimatch` that `aws-cdk-lib` bundles (10.2.5) is in the
  range of GHSA-g3hv-75wg-m249 (`<11.0.1`), and no `aws-cdk-lib` release through 2.275.0 bundles
  `minimatch` 11. It runs only while CDK synthesizes, over paths written in this repository.
- `aws-cdk-lib` stays at 2.273.0. From 2.274.0 it writes cloud assembly schema 55, and the CDK
  toolkit inside the AgentCore CLI 0.31.2 pinned then reads only schema 54, so every AgentCore deploy
  would fail. `tests/test_version_pins.py` keeps both CDK apps on one release and the AgentCore
  app on schema 54. Move past 2.273.0 together with the AgentCore CLI.

## Audit status - October 22, 2026

- Frontend: `npm audit --audit-level=high` reports 0 vulnerabilities after moving `vite` 7.3.6 to 7.3.7 and `vitest` 4.1.11 to 4.1.12, which moves `@vitest/mocker` and the other `@vitest/*` packages to 4.1.12. Lint, typecheck, unit tests, build and the accessibility suite pass.
- Backend: `python -m pip_audit -r requirements.txt` reports no known vulnerabilities. On October 22, 2026, before these changes, it reported 34 advisories in four packages. `certifi` moved from 2026.7.22 to 2026.10.19 and `mcp` from 1.29.0 to 1.30.0 (the 1.x line, within the `<2` pin). `strands-agents-tools` was removed from `requirements.in`: the application never imported `strands_tools`, and its `pillow<13.0.0` bound blocked the Pillow fix. `aiohttp` and the other packages only it required left the lock with it. `pillow` is now a direct requirement at 13.0.0, because `scripts/install_catalog_images.py` uses it. `examples/langgraph/requirements.txt` audits clean. Backend lint, the `-m "not database"` tests and `pip check` pass.

Both AgentCore Runtime manifests are audited separately by
`python scripts/audit_runtime_dependencies.py`, also run in Application CI.
Both use `mcp` 2.3.0 and `certifi` 2026.10.19. On the 2.x line, `mcp` below 2.2.0
is affected by [CVE-2026-59951](https://github.com/advisories/GHSA-84m7-p3x7-pcfv)
and by three advisories in client code that the Strands `MCPClient` runs
(GHSA-5h93-6whr-6q8j, GHSA-rwrf-2pqf-9j8j and GHSA-qx49-fqc8-xw99), all fixed in 2.2.0.
Every `strands-agents` release through 1.62.0 declares `mcp<2.2`, so each manifest
overrides that bound with `[tool.uv] override-dependencies`, which
`uv pip install -r pyproject.toml` honors. With Strands 1.57.2 and `mcp` 2.3.0, listing
tools, calling a tool and the agent's tool stream were checked against a Streamable
HTTP server with bearer-token and SigV4 authentication. Remove the override once a
Strands release allows `mcp` 2.3 (strands-agents/harness-sdk#5264).

Earlier status, October 1, 2026:

- Frontend: clean after updating transitive `brace-expansion` to 1.1.21 and 5.0.12.
- Backend: clean after updating `urllib3` to 2.8.0 and `PyJWT` to 2.15.1.
- Web and AgentCore CDK projects: open upstream finding. `aws-cdk-lib` bundled `brace-expansion` 5.0.9 through 2.272.0, and CI allowed exactly those three advisories through an exception script until 2.273.0 shipped the fix (see November 3, 2026).

Only trusted repository paths and deployment inputs should reach CDK.

## Update and verify

1. Resolve a targeted dependency update, preserving unrelated lock entries. Use `uv pip compile --generate-hashes --upgrade-package <name> --output-file requirements.txt requirements.in` for Python.
2. Install the lock and rerun the affected unit, type, lint and build checks.
3. Run `python -m pip_audit -r requirements.txt` and `npm audit --audit-level=high` in each Node project.
4. For infrastructure updates, synthesize and review the complete CDK diff before deployment. A dependency-only change can still change deployed resources.

Audit results are point-in-time evidence; run them again before you deploy.
