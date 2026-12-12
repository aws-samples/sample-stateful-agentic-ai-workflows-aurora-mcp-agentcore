# Stateful architecture

Meridian is stateful because its agents write conversational, operational,
governance and workflow state to durable stores. It does not depend on a
long-lived database connection, or on a process staying alive, to remember
prior work.

> Statefulness lives in durable stores, not database connections or processes.

## State and transport

| State | Durable store | Access path |
| --- | --- | --- |
| Traveler profile, preferences, conversations, and interactions | Amazon Aurora PostgreSQL | RDS Data API |
| Operational records, authorization bindings, and audit evidence | Amazon Aurora PostgreSQL | RDS Data API |
| Managed session and semantic memory across turns, when configured | Amazon Bedrock AgentCore Memory | AgentCore APIs |
| Phase 5 workflow state: one Strands Graph snapshot per node, append-only JSONB | Amazon Aurora PostgreSQL table `workflow_snapshots` | The `MeridianWorkflow` Runtime, as the `meridian_workflow` login, over the RDS Data API |
| Journey ownership, execution leases, and hold-request identity | Amazon Aurora PostgreSQL | Scoped RDS Data API transactions |
| Operator stops of a Runtime session | Amazon Aurora PostgreSQL table `workflow_session_stops` | `POST /api/journeys/{journey_id}/stop-session`, in a scoped Data API transaction |
| Courtesy holds, from the Phase 4 agent and the Phase 5 workflow | Amazon Aurora PostgreSQL | AgentCore Gateway tool under Cedar policy, then the `MeridianHolds` Lambda in one scoped Data API transaction; the workflow passes its saved request ID, booking ID and execution ID so the Lambda checks the worker's lease and a resumed worker replays the same booking |
| Phase 4 agent conversation | Amazon Bedrock AgentCore Memory | The Runtime's Strands session manager |
| In-turn model reasoning | AgentCore Runtime microVM | Transient by design; spans and the trace ID persist in CloudWatch |

The RDS Data API remains a connectionless, IAM-authorized HTTPS transport. It
uses database credentials stored in Secrets Manager to read and write durable
Aurora state. A Data API transaction ID keeps `SET LOCAL ROLE`, traveler GUCs,
and one read or write unit together; it is not long-lived workflow state.
Phase 4 commits its authorized read unit before calling AgentCore or Gateway.
Once the Runtime returns, it reauthorizes for two short write units: an audit
unit that commits the turn's `agent_audit_log` row, then a memory unit that
stores the turn. A turn whose Runtime call fails still commits its audit row,
listing the calls the Runtime reported before its error or recording them as
unknown, and then reports the error. That row names the error in `turn_error`,
so its `authorization_decision` is `deny` or `error`, never `allow`, even when
every call it reported succeeded. A turn that fails after the Runtime returned
and before its audit row, such as in the trace forwarding or the catalog
refresh, names its error in the same way. `turn_error` stays NULL only for a
turn that completed, or one that failed after its row was committed (the memory
step and the trace entries that follow it). A turn that does not complete is not
stored in Aurora conversation memory, and any streamed text stays provisional;
the Runtime's AgentCore Memory session keeps its own copy.

Phase 4 prepares one document embedding for the combined user and assistant turn
before the memory transaction. Semantic recall searches `trip_interactions`.
Conversation history reads the individual messages in time order.

The memory view ranks one value per normalized preference key. Traveler edits
take precedence over seeded facts. Budget enforcement reads the effective
budget keys separately from the display limit, in this order of priority:
`budget_cap`, `budget`, `budget_ceiling`, `budget_range`, `per_person_range`.
The application and Holds target use the upper bound of one positive USD
amount or an ascending range, per traveler. They accept a dollar sign, US$,
USD or bare figures, with optional thousands separators, cents and a k suffix.
An unclear value, including a negative amount or a different currency, blocks
the write. The whole-trip default applies only if all five keys are absent.

MCP is orthogonal to the database transport. It defines governed tool contracts;
an MCP server can use the Data API or PostgreSQL wire protocol internally.

## Phase contract

| Phase | State and transport contract |
| --- | --- |
| SQL | Parameterized catalog reads through the Data API |
| MCP | Governed tools whose current database implementation uses the Data API |
| Retrieval | Structured, pgvector, and full-text retrieval from durable Aurora data |
| Production | Authorized, RLS-scoped Aurora memory and audit around an AgentCore Runtime turn; the agent's tools come from AgentCore Gateway, Cedar policy decides each call, and the governed hold is one scoped Data API transaction in the gateway Lambda |
| Workflow | A Strands Graph, built with `GraphBuilder`, in its own AgentCore Runtime. It saves a snapshot to Aurora after every node and places its hold through Gateway and Cedar |

## Phase 5: a Strands Graph in its own Runtime

Phase 5 is a Strands 1.57.2 Graph that runs in the `MeridianWorkflow` AgentCore
Runtime. The FastAPI backend does not run it. The backend invokes the Runtime on
a session ID derived from the traveler and thread, and relays the result. The
backend keeps one control of its own, the stop endpoint described below.

### Nodes

`graph.py` builds the Graph from seven nodes: `classify`, `search`,
`availability`, `memory_recall`, `prepare_hold`, `hold` and `synthesize`. Each
node is a deterministic step in `nodes.py`. Its result carries a JSON delta of
the state keys it changed and the spans it emitted. Folding the saved node
results rebuilds the workflow state in any process, so nothing lives on the
microVM between runs.

The memory branch counts effective preferences, recent messages and similar
interactions separately from catalog matches. For an open-ended query it can
add up to three catalog topics from preferences and the traveler's prior
requests. Only allowlisted topics pass into the search. The current query
takes precedence when it already specifies a topic or an exclusion.

Only a request that declares a recovery can reach `prepare_hold`. The Recovery desk sends
`intent: "recovery"` on the chat request, the backend forwards it in the Runtime payload, and a
fresh run saves it in its inputs, so a resume keeps it and cannot set it. Words in the prompt never
do: free text routes to the read steps only, and a canceled-flight sentence typed into the composer
ends at `synthesize`. Only the launching actions send it: Start recovery, Run to saved step,
Review recovery, the "Run this in Workflow" chip, and the two ladder prompts that tell the recovery
story (the finale starter and "Continue in Workflow"). Only a recovery pauses after `search`, so a
pause always means a hold is coming and the desk's "Resume and request hold" never appears for a
read-only run. The declaration is a routing input, not an authorization: the traveler's
confirmation, the Gateway's Cedar policy and Aurora still decide whether a hold is written.

A run saved before the field existed has no `recovery` in its inputs. When it is resumed, and only
then, the runner decides once from the saved query with the old keyword rule (kept as a private
legacy function in `runner.py`) and saves nothing new. A saved `false` is final, and a new start
without the intent never holds. Deploy order is in the
[runbook](AGENTCORE_DEPLOY_RUNBOOK.md#deploy-order-for-the-typed-recovery-intent).

A review gate pauses the Graph with an interrupt where the traveler must answer
before work continues: after `search` when the request is a recovery or asks for
review, and before `prepare_hold` on every route. A resume is the answer, and
the runner counts it as consent only when the saved snapshot shows a pending or answered review or
confirmation, or a run that already got past `prepare_hold`.

The answer can name the package to hold. `selected_package_id` on the resume must
be one of the first three ranked packages, the shortlist the traveler reviewed and
the availability step checks. The runner accepts it only while the run waits for
that answer, and saves it in the run's inputs before any step runs, so every later
snapshot carries it and a resume after a crash holds the same package. Without a
choice, the hold is for the top-ranked package. `prepare_hold` takes the first
duration of that package with places for the whole party; when no duration has
enough, it prepares no hold and says why. The run's result names the package it holds
or will hold as `plan_package_id`, apart from the ranking in `packages`, and the journey
document's `selected_plan` gives the same package after a refresh, so the Recovery desk
reviews the plan the traveler chose rather than the first-ranked one.

### Snapshots

`SnapshotSessionManager` saves the Graph state after every node.
`AuroraSnapshotStorage` in `snapshot_storage.py` appends each save as a row of
`workflow_snapshots`. The table keeps every node boundary of a run, and the
newest row for a storage key is what a resume restores. Rows are stamped with the
traveler, execution and worker that trusted code supplies after the lease claim,
never with values read from the snapshot. A snapshot over 900,000 bytes is
refused, because the Data API refuses results over 1 MB, and the storage refuses
deletes. Each node's spans end with a `Snapshot saved` span, and the runner attaches the
measured write time to the node it belongs to; when it cannot match the writes to the
nodes it shows no time.

### The `meridian_workflow` login

The Runtime connects to Aurora as its own login, `meridian_workflow`, created by
migration 015 and given a password by `scripts/provision_workflow_login.py`. The
role is NOBYPASSRLS and NOINHERIT, owns nothing, and reaches `meridian_app`
privileges only through `SET ROLE` inside a scoped session. The workflow no longer
runs as the cluster master role.

Each snapshot read and write opens its own transaction and pins
`app.current_traveler_id` before the statement. These RLS policies on
`workflow_snapshots` then decide what the login sees and appends:

- `workflow_snapshots_workflow_select` and `workflow_snapshots_workflow_insert`
  apply to `meridian_workflow`. Both require the row's traveler to match the
  pinned traveler and the session to be a bound journey thread.
- `workflow_snapshots_traveler_select` gives `meridian_app` read access only, so
  the System evidence view can read snapshots under the same rule.

The login has `SELECT` on the journey tables and the catalog, `SELECT` and
`INSERT` on `workflow_snapshots`, and an insert policy on
`traveler_access_audit` for the grant check. Migration 019 adds `UPDATE` on the
single column `journey_executions.lease_expires_at`, because PostgreSQL locks a row
for a role only when it can update a column of the table. The grant lets the
login change that one column on its own traveler's executions, which it could
already do through `SET ROLE meridian_app`; the workflow code never does.

### The lease and fenced writes

`journey_executions` holds one running execution per thread, enforced by a unique
index on `thread_id` where `status = 'running'`. The runner claims it before the
Graph starts, renews it every 10 seconds against a 60-second lease, and releases
it when the run ends. A dead worker cannot release, so its lease expires and the
next claimant marks the execution abandoned. A claim and cleanup without an
execution ID take the same transaction-scoped journey lock. Lease checks use
`clock_timestamp()` so time spent waiting for locks counts. The claim records
its authorization audit ID for the journey reader. A later profile read cannot
replace that evidence.

The runner shares the read made after claiming the lease with the Graph's
initial restore. A final save error always triggers a fresh read. The previous
worker lookup supplies restart information only. The lookup and audit write
each have ten seconds and lease release has fifteen. These operations use
short Data API connection and read timeouts with a single SDK attempt and
reserve time for a rollback.

Snapshot writes are fenced on that row. The insert statement reads the execution
`FOR SHARE` and inserts only while it is still the thread's running one and its
lease has not lapsed. The lock is held until the write commits, so a takeover, a
stop or a release either finishes first, and the write then finds the changed row
and inserts nothing, or waits for the write. A claim skips a locked row, so a
takeover never abandons an execution whose write is in flight. A worker that
stalled past its lease writes nothing, and the storage raises
`ExecutionLeaseLostError` instead of appending an older state after another worker
took the thread. `tests/test_snapshot_storage_aurora.py` drives both orders on the
live cluster.

### The hold

The `prepare_hold` node fixes the hold's request ID and booking ID before the
`hold` node runs. The request ID is `hrq_` plus a random UUID fragment, generated
once, and the booking ID is `hold_` plus the same fragment. Both are saved in the
snapshot, so every replay presents the same key because it was saved, not
derived, and the primary key on `bookings` rejects a duplicate. Before it calls the
Gateway, the `hold` node reads `hold_requests` under the traveler's scope for a booking
its saved request already placed. It first takes the journey lock the Lambda holds for
its whole transaction, so a hold still in flight from an attempt whose reply was lost
finishes before the read. A found booking is reported with its original expiry and
nothing new is reserved: after a budget change, the policy would refuse the same call,
and that refusal says nothing about the earlier attempt. Otherwise the `hold` node calls
the Gateway tool, so Cedar decides it and the `MeridianHolds` Lambda checks the worker's
lease inside the write transaction. A snapshot and a business write are separate transactions. The
design makes the write idempotent and the run resumable; it does not claim
exactly-once execution.

`trip_packages.availability` is each duration's capacity. `create_courtesy_hold`
counts confirmed bookings and unexpired holds against it and never changes the
column, so every read that tells a traveler how many places are left calls
`package_places_left(package_id)` (migration 020) instead of reading the column.
The function runs as its owner, because bookings are scoped per traveler, and it
returns counts only. Hybrid retrieval computes availability when hydrating
the combined candidates. The lexical query ranks package IDs. The hold
function locks the catalog row and verifies price, total and capacity together
before a new reservation. A replay keeps the stored terms.

Before reporting a hold, the workflow checks the returned request, booking
and journey IDs, trip terms, replay flag, status and timestamps against the
saved request. An incomplete or contradictory receipt leaves the outcome
unknown. Resume reconciles the same request under the journey lock.

### Governed tools, compensation and the audit row

The workflow searches the catalog, places holds and gives holds back through the Gateway, as the signed-in caller. `governed_tools.py` and `governed_hold.py` make the call with the caller's access token in `jwt` mode and sign it with the Runtime role in `iam` mode. The availability, memory recall and read-back reads are scoped Aurora reads under the workflow login, not Gateway calls.

- Both `search` and `memory_recall` call `MeridianCatalog___hybrid_trip_search`. The trace shows one Gateway span in place of the embedding, vector, lexical and rerank spans, because those steps run inside the catalog Lambda. A refusal or an outage fails the run with a code or a fixed phrase (the Runtime's `gateway_tool` error). The Gateway's own text goes only to a masked, shortened log line, and the workflow never searches in process instead.
- `hold` calls `MeridianHolds___create_courtesy_hold`, as above. A refusal shows as a fixed phrase such as `the Gateway policy denied the call`, not the Gateway's message.
- When a later step fails, the runner calls `MeridianHolds___release_hold` with the saved request ID, the journey ID and this run's execution ID, for the hold this run placed. In one transaction the Lambda sets the traveler's row security scope, claims the worker's lease for that journey, reads the hold and releases it only while it is held. Another traveler's hold reads as `hold_not_found`; a confirmed booking is refused as `booking_not_held`; a lapsed lease or a lease on another journey answers `execution_lease_lost` or `journey_not_owned` and leaves the hold in place. A release that names no execution is refused as `execution_lease_held` while the journey has a running execution with an unexpired lease, and is allowed once the run ended (the cleanup scripts rely on this).
- A release that did not happen never replaces the error that triggered it. The Runtime's error event for the failed run carries a `hold_release` phrase (the backend copies it onto the error it raises and adds one plain sentence about the hold to the 409 or 503 the traveler sees; the journey read shows the booking status): `hold not released: <code>` for a refusal, `hold left in place: another worker owns this run`, `hold not released: the release call was not sent`, `hold not released: the saved state has no hold request id` or `hold not released: the saved state has no journey id` (no call is made), or `hold release unconfirmed: the release call failed` when the outcome is not known. A run that lost its lease, or whose hold outcome is unknown, makes no release call. An unreleased hold lapses at its expiry.
- Each run that starts writes one `agent_audit_log` row through `MemoryStore.write_audit`, when the run ends: `operation = 'workflow_run'`, `authorization_subject` is the verified Cognito subject in `jwt` mode (in `iam` mode, the Runtime role's workload identity), `tool_calls` lists every Gateway call in the order it finished under its bare tool name with how it ended (`allowed`, `refused` by `policy`, `identity_check`, `workload_grant`, `database_guard`, `business_rule` or `runtime_guard`, or `error`), and `turn_error` names the error that ended a failed run, with credentials and account ids masked. `authorization_decision` follows from those two by `audit_vocabulary.authorization_decision`: `deny`, `error` or `allow`. A malformed request and a thread another run holds write no row. A thread that belongs to another traveler writes a row for the caller with no calls and `WorkflowAuthorizationError` in `turn_error`. A cancelled run writes its row. The write is bounded at 10 seconds; a failed or timed out write is logged and does not change the run's result. A process that dies hard writes no row, and a Gateway call still running when a run is cancelled is missing from it.

### Resume gaps closed in the code

Two Strands 1.57.2 behaviors would otherwise break a resume, and they are handled in
different places:

- Strands saves the snapshot of the node that consumed the traveler's answer
  before it deactivates the interrupt state. A worker that dies in the next node
  leaves that snapshot as the latest, with every interrupt answered but the state
  still active, and a restore asks for the answers again. This one is a repair on
  read: `ResumableStorage` rewrites that state to the deactivated shape Strands
  saves one node later, and the runner reads such a snapshot as the traveler's
  consent.
- A step that was retried can leave the Graph result marked failed even though
  its work completed. This is not repaired on read. The runner decides the outcome
  with one rule, `run_finished` in `backend/agents/phase_05_workflow/finished.py`:
  a run is finished when `synthesize` is among the completed nodes, whatever the
  Graph's own status says. The same rule guards a resume (a finished thread answers
  "already finished", not "no pending saved step"), and it decides what a failed
  save means. If the final save fails, the runner reads the newest snapshot again.
  It reports success only if this execution saved a completed `synthesize` with no
  pending step. Otherwise it preserves the hold and asks the traveler to re-read
  the journey. A resume can finish the summary without placing another hold.
  A failed save before `synthesize` gives the hold back as before.

### The Strands pin

The pin is `strands-agents==1.57.2` in `requirements.in`, and both AgentCore
Runtimes use the same release. `tests/test_strands_pin.py` fails when the
installed version differs. The pin matters because `ResumableStorage` depends on
Strands internals: when the snapshot is saved, and the shape of its interrupt
state. Upgrade by reading those internals again, then run the live recovery
proofs.

### Stopping a session

`POST /api/journeys/{journey_id}/stop-session` stops the Runtime session for the
journey's active thread. The thread comes from the journey under RLS, never from
the request. The backend locks the execution first, then reads the newest
snapshot in a separate statement. Under Read Committed it sees a final
save that committed while it waited. It records one of these states in
`workflow_session_stops`.

- `waiting`: the execution was paused, neither running nor finished, usually
  waiting for the traveler's review.
- `running`: a worker was mid-run. The stop closes its lease as abandoned, so a
  resume claims at once.
- `finished`: the saved snapshot shows the synthesize step completed (the run
  finished, even if a retried hold left its status `failed`) and only the lease
  release was outstanding. The stop closes the execution as succeeded.

A stop that closes a running execution also settles the journey's status with the
workflow's own release rule: the execution's outcome, unless another execution is
still running. A claim that abandons an expired lease settles the journey the same way.

The record includes the last saved step. A stopped worker cannot save another
snapshot, because the insert is fenced on a running execution, and it cannot
place a hold, because the Lambda checks the lease. The next resume starts a new
microVM on the same session, claims the next attempt and restores the newest
snapshot.

Where a mid-run stop lands depends on when it is pressed. It can land before
the hold, after the hold committed but before its snapshot was saved, or after
the run finished, which is recorded as `finished`. The `--during running` proof
can miss that window and then exits 2 with "missed the window"; run it again.
Only the local kill-and-resume proof stops at an exact step.

### The persistence and pause/resume example

The application does not import the other graph framework. A persistence and pause/resume example, with
its Data API saver and its own tests, is in
[`examples/langgraph/`](../examples/langgraph/README.md).

## Identity: five hops

In `jwt` mode, a signed-in person is the only source of the traveler. The Amazon Cognito access token
carries a `traveler_id` claim, copied from the user's active `cognito` row in `traveler_identity_bindings` by a
pre-token-generation trigger. Each hop below checks the token itself; none trusts the one before it.
With `MERIDIAN_AGENTCORE_AUTH` unset the mode is `iam`, the other
supported mode, and the Runtimes and the Gateway use IAM authorizers (see
[Switch the AgentCore identity mode](OPERATIONS.md#switch-the-agentcore-identity-mode)).

| Hop | What happens | What a refusal looks like |
| --- | --- | --- |
| Browser | Inline Cognito authentication over HTTPS, with hosted authorization code and PKCE for additional verification. Tokens live in memory and refresh a minute before expiry | The sign-in screen |
| Backend | FastAPI verifies signature, issuer, `token_use`, client and expiry, then takes the traveler from the claim. A request that names another traveler is refused | 401 `sign_in_required` or `token_expired`; 403 for another traveler |
| Runtimes | Both Runtimes have a JWT authorizer and allowlist `Authorization`. The traveler comes from the claim, and a payload that names someone else is refused | A coded `authorization` event |
| Gateway | The Gateway verifies the token (`CUSTOM_JWT`; the `jwt` release replaced the `AWS_IAM` Gateway with a new one, because an authorizer type cannot change, see [AGENTCORE_LEARNINGS.md](AGENTCORE_LEARNINGS.md#gateway-authorizer-what-the-first-three-windows-showed)). Which layers pin the traveler depends on the design, recorded in each receipt's `design` field: `both` (an interceptor replaces `travelerId` with the token's traveler; Cedar denies a mismatch if the interceptor is detached), `cedar` or `interceptor`. The shipped design is `both`, the default of `MERIDIAN_GATEWAY_ENFORCEMENT`. The measured behavior is in [AGENTCORE_LEARNINGS.md](AGENTCORE_LEARNINGS.md#gateway-identity-what-the-harness-measured) | A tool error; a deny row in `traveler_access_audit` when the Holds Lambda refused |
| Amazon Aurora | The Lambda sets `app.current_traveler_id` from the argument and steps down to `meridian_app`. Row-level security filters every row to that traveler | Zero rows; a grant denial before any scope is set |

`scripts/identity_proof.py` records, for each layer, that a second signed-in user (the decoy) is refused and that
Jordan is allowed (see [Prove the decoy is refused](OPERATIONS.md#prove-the-decoy-is-refused)); all 21 of its
probes passed on 2026-10-28 and 2026-10-31. One limit stays. Aurora cannot see the token behind the Data API, so the traveler setting is pinned by our
code. Having the database verify a signed scope was evaluated and not shipped; see
[SIGNED_SCOPE_EVALUATION.md](SIGNED_SCOPE_EVALUATION.md).

## Production guidance

- Apply the tracked migrations before starting the application, and run
  `scripts/provision_workflow_login.py --apply --i-understand-this-changes-aws` so the Runtime has its own login.
  Do not use the cluster master role as the workflow's database role.
- Keep database transactions short. Do not hold an RLS transaction open while
  waiting for model or external service calls.
- Treat snapshots and business side effects as separate consistency domains.
  The sample persists a hold-request identity and stable booking ID across
  retries, uses worker leases, and limits compensation to the current intent, which it gives back
  through the Gateway's `release_hold` tool like any other governed write.
  These controls do not turn package holds into airline ticket issuance.
- Publish only when `MeridianWorkflow` is READY. `scripts/publish.py` refuses
  otherwise.
- Export the audit rows. `agent_audit_log`, `traveler_access_audit` and `booking_action_audit`
  are rows in Aurora, and the master login can edit or delete them. The optional audit export
  (`infra/functions/audit_export`, [Operations](OPERATIONS.md#audit-export)) copies new rows every
  five minutes to an S3 bucket with Object Lock, as a SHA-256 hash chain, through a read-only login,
  and `scripts/verify_audit_export.py` finds edited or deleted rows and objects. Its limits: a row
  changed before its export, and anything the master login did before then, is exported as it
  stood, and removing the newest objects shows only against a chain head you recorded elsewhere.

## Verifying recovery

A Phase 5 recovery is verified when you:

1. Run a multi-node workflow and pause it after a saved step.
2. Stop the Runtime session with the stop endpoint, or kill the worker.
3. Resume with the same `thread_id`.
4. Show that execution continues from the newest row in `workflow_snapshots`.
5. Read the execution records and `workflow_session_stops` to verify that the
   replacement worker succeeded. An additional attempt alone is insufficient.
6. For the hold check, show one booking for the request, with the same booking
   ID and original 15-minute expiry before and after replacement.

## Summary

The Data API stays connectionless, but every turn reads and writes durable
state in Aurora. AgentCore Memory adds managed conversational context. When
execution becomes multi-step, the Strands Graph in the `MeridianWorkflow`
Runtime saves a snapshot to Aurora after every node. A session can be stopped,
and a new microVM resumes from the newest snapshot; the execution, snapshot and
stop records show the continuity.

These statements are not accurate descriptions of the design:

- "The Data API becomes stateful."
- "The Data API is IAM-only."
- "All five phases run entirely over the Data API."
- "RDS Proxy is always preferred."
- "A microVM keeps the workflow's state between runs."
