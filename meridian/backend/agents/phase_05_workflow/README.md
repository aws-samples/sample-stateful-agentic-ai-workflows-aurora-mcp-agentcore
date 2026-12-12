# 05 - Workflow

Resume execution without duplicating the business action.

[All five capabilities](../README.md)

## Open this code

| Source | Role |
| --- | --- |
| [`graph.py`](graph.py) | Builds the Strands Graph, its edges and the review gate that pauses it, and folds saved snapshots back into workflow state. |
| [`runner.py`](runner.py) | Claims the execution lease, runs or resumes the graph, keeps the lease alive, and reports the outcome. |
| [`lease.py`](lease.py) | Binds a thread to its journey and claims, renews and releases the execution lease in Aurora. |
| [`nodes.py`](nodes.py) | The steps the graph runs: classify, search, availability, memory recall, prepare hold, hold and synthesize. |
| [`snapshot_storage.py`](snapshot_storage.py) | Appends each Strands snapshot to Aurora as a JSONB row, only while the writing execution still holds the thread. |
| [`runtime_entry.py`](runtime_entry.py) | The one event the MeridianWorkflow Runtime handles: turns a Runtime payload into a workflow command, runs it, and streams heartbeats, then one result or error. |
| [`service.py`](service.py) | Builds the runner the app, the scripts and the AgentCore Runtime use. |
| [`state.py`](state.py) | Defines the workflow state, the trace span shape and the stable hold identifier. |
| [`routing.py`](routing.py) | Decides the intent of a request, whether it is a recovery and whether it pauses after search. |
| [`hold_intent.py`](hold_intent.py) | Fixes the identity and terms of a hold before it runs so every retry reuses them. |
| [`governed_hold.py`](governed_hold.py) | Places the hold and gives it back through the AgentCore Gateway so Cedar policy decides both. |
| [`governed_tools.py`](governed_tools.py) | Calls the catalog search through the Gateway with the signed-in caller's token and keeps the list of Gateway calls a run made. |
| [`run_audit.py`](run_audit.py) | Writes one audit row per run, naming the verified Cognito subject (in `jwt` mode), the Gateway calls and the ending error. |
| [`packages.py`](packages.py) | Reads the ranked package and an available duration out of workflow state. |
| [`memory_recall.py`](memory_recall.py) | Reads saved preferences, session turns and similar trips from Amazon Aurora. The node passes selected trip topics to the same Gateway search as the other branches. |

## Inside the Runtime

The deployed workflow runs in the `MeridianWorkflow` AgentCore Runtime. The
render stages this package, with the backend modules it imports, into the
Runtime bundle, where it connects to Amazon Aurora as the `meridian_workflow` login.
`runtime_entry.py` is the only entry. The backend invokes the Runtime on a session
id derived from the thread. An operator can stop that session; the next resume
starts a new microVM on the same session id, which claims the next attempt and
restores the newest saved snapshot from Amazon Aurora, so no state lives on the microVM.

## Live check

> My JFK-to-Tokyo flight was canceled. Rework the trip, then check duration availability for the best three options.

Continue at Recovery desk and choose Stop runtime session on the continuity rail, then resume. The rail records whether the stop caught the run waiting, mid-run or already finished, with the last saved step, in `workflow_session_stops`, and a mid-run stop releases the lease. `POST /api/journeys/{id}/stop-session` is the endpoint behind the button. `scripts/kill_and_resume_proof.py` and `scripts/lost_response_proof.py` (with `--worker-login` to run the worker as the workflow login) prove the crash cases against live Aurora. System evidence should show the same thread and an actual persisted hold. The lost-response exercise additionally verifies the same booking ID and original expiry.

## Architectural takeaway

A snapshot and a business write are separate transactions. Combine resumable execution with idempotent actions and authoritative readback.

## What comes next

Open System evidence to see what Aurora recorded, then Solution briefing for the architecture.
