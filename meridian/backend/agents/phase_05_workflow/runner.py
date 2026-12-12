"""Run the Phase 5 graph once: claim the lease, run or resume, release it.

The runner owns what a single invocation needs that the snapshot does not:
who is asking, which execution holds the lease, and how the outcome is
reported. It raises domain errors, never HTTP ones, because the same code runs
inside AgentCore Runtime.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Set

from strands.session import SnapshotSessionManager
from strands.types.exceptions import StorageError

from backend.agents.phase_05_workflow.finished import run_finished, snapshot_finished
from backend.agents.phase_05_workflow.governed_hold import HoldOutcomeUnknown
from backend.agents.phase_05_workflow.graph import (
    CONFIRM_INTERRUPT,
    REVIEW_INTERRUPT,
    ResumableStorage,
    RunContext,
    build_graph,
    fold_snapshot,
    fold_state,
    next_nodes,
    node_spans,
    pause_point,
    pending_interrupts,
    run_task,
    snapshot_key,
)
from backend.agents.phase_05_workflow.governed_tools import tool_log_scope
from backend.agents.phase_05_workflow.nodes import WorkflowNodes
from backend.agents.phase_05_workflow.packages import review_shortlist
from backend.agents.phase_05_workflow.run_audit import (
    RunAuditor,
    RunAuditRecord,
    finish_write,
    turn_error_for,
)
from backend.agents.phase_05_workflow.state import (
    SNAPSHOT_STORE,
    WorkflowAuthorizationError,
    activity,
    hold_key,
)
from backend.audit_vocabulary import ToolCall
from backend.db.journey_store import ExecutionClaim, ExecutionLeaseLostError
from backend.db.rds_data_client import data_api_timeout

logger = logging.getLogger(__name__)

LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 10
WORKER_ID = f"worker-{uuid.uuid4().hex[:8]}"
# These budgets include the shielded SDK call and allowance for a transaction rollback.
AUDIT_WRITE_SECONDS = 10
PREVIOUS_WORKER_SECONDS = 10
# Missed beats a run survives before it stops: the heartbeat gives up this many beats before the
# lease would lapse. A renew that started at t extends the lease to at least t + LEASE_SECONDS,
# so the run stops at t + LEASE_SECONDS - 2 beats and has two beats (20 s at the defaults) to
# cancel its work before another worker may take the thread. That still allows three missed
# renews (the first retry is on the next beat, 10 s later) after the last good one.
HEARTBEAT_SAFETY_BEATS = 2
# Release retries: four attempts spaced 0.5, 1 and 2 s, all inside RELEASE_SECONDS, well under
# the 60 s lease, so a resume that follows a pause finds the lease released or about to lapse.
RELEASE_RETRY_DELAYS = (0.5, 1.0, 2.0)
RELEASE_SECONDS = 15
SNAPSHOT_PREFIX = "Snapshot saved: "
CONSENT_INTERRUPTS = frozenset({REVIEW_INTERRUPT, CONFIRM_INTERRUPT})

StorageFactory = Callable[[str, str, Optional[str], str, Callable[[int], None]], Any]
AfterPause = Callable[[Dict[str, Any], ExecutionClaim], Awaitable[None]]


class WorkflowRequestError(ValueError):
    """The request itself is unusable, whatever the thread's state."""


class WorkflowConflictError(RuntimeError):
    """The request conflicts with the thread's saved progress or live owner."""


@dataclass(frozen=True)
class WorkflowCommand:
    """One Phase 5 request.

    Attributes:
        query: The traveler's words.
        traveler_id: The authenticated traveler.
        thread_id: The workflow thread, also the snapshot session.
        resume: The traveler resumed the saved plan; this confirms the hold.
        travelers_count: Party size for a fresh run; a resume keeps the saved one.
        review_only: Pause after search for review. Only a recovery pauses; a read-only run
            finishes.
        recovery: The request is a recovery, set by the UI action that launches one. Only a
            recovery can reach the hold step; words in ``query`` never do. A fresh run saves it
            in its inputs, so a resume keeps it and cannot set it.
        selected_package_id: The reviewed alternative the traveler chose, sent with the
            resume that answers the review. None keeps the saved choice, or the
            top-ranked package when nothing was chosen.
        caller_subject: The verified Amazon Cognito subject of the signed-in caller, recorded in
            the run's audit row. None when no person signed in.
    """

    query: str
    traveler_id: str
    thread_id: str
    resume: bool = False
    travelers_count: int = 1
    review_only: bool = False
    recovery: bool = False
    selected_package_id: Optional[str] = None
    caller_subject: Optional[str] = None


class LeaseStore(Protocol):
    """Journey binding and the per-thread execution lease."""

    async def ensure_journey(self, traveler_id: str, thread_id: str) -> str: ...

    async def claim(
        self, traveler_id: str, journey_id: str, thread_id: str, worker_id: str, lease_seconds: int
    ) -> ExecutionClaim: ...

    async def renew(self, traveler_id: str, execution_id: str, lease_seconds: int) -> bool: ...

    async def release(
        self, traveler_id: str, journey_id: str, execution_id: str, status: str
    ) -> None: ...

    async def previous_worker(
        self, traveler_id: str, thread_id: str, execution_id: str
    ) -> Optional[str]: ...


def _usable_session_id(thread_id: str) -> bool:
    """The thread is the Strands session id, which must name one path segment."""
    return bool(thread_id.strip()) and thread_id not in (".", "..") and (
        os.path.basename(thread_id) == thread_id
    )


def _validate(command: WorkflowCommand) -> None:
    count = command.travelers_count
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise WorkflowRequestError("travelers_count must be an integer between 1 and 20")
    if not command.thread_id:
        raise WorkflowRequestError("thread_id is required")
    if not _usable_session_id(command.thread_id):
        raise WorkflowRequestError(
            f"thread_id {command.thread_id!r} cannot be used: it must be a single path segment, "
            "not blank, '.', '..' or containing '/'"
        )
    if command.recovery and command.resume:
        raise WorkflowRequestError(
            "A recovery is declared when starting one; a resume continues the saved intent."
        )
    if command.selected_package_id is not None and not command.resume:
        raise WorkflowRequestError(
            "A package is chosen when resuming a reviewed recovery, not when starting one."
        )


def _saved_inputs(prior: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The run's inputs as the saved task records them; an unreadable task records none."""
    task = prior["data"]["state"].get("current_task") if prior else None
    if not isinstance(task, str):
        return {}
    try:
        parsed = json.loads(task)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _legacy_keyword_recovery(query: str) -> bool:
    """LEGACY: the keyword rule that decided the hold before the typed ``recovery`` input.

    Used only by ``_legacy_recovery`` for a run saved before that input existed, so a recovery
    paused across the deploy still holds when its traveler resumes it. A new run never calls it.
    """
    q = (query or "").lower()
    disrupted = any(
        m in q for m in ("cancelled", "canceled", "disrupt", "stranded", "rebook", "missed")
    )
    reworking = any(m in q for m in ("rework", "rebuild", "replan", "re-plan", "recover"))
    return disrupted and reworking


def _legacy_recovery(prior: Optional[Dict[str, Any]]) -> Optional[bool]:
    """The recovery decision of a saved run with no ``recovery`` key, else None.

    An absent key is a run saved by the keyword-era code. A saved ``False`` is a decision and is
    never second-guessed.
    """
    if prior is None:
        return None
    inputs = _saved_inputs(prior)
    if "recovery" in inputs:
        return None
    return _legacy_keyword_recovery(str(inputs.get("query") or ""))


def _owner(prior: Optional[Dict[str, Any]]) -> str:
    """The traveler the saved task names; an unreadable task names no one."""
    return str(_saved_inputs(prior).get("traveler_id") or "")


def _plan_package(state: Dict[str, Any]) -> Optional[str]:
    """The package this run holds or is set to hold, kept apart from the ranking.

    The held package first, then the traveler's choice, then the saved intent. None while
    the run waits for the traveler and nothing is chosen.
    """
    intent = state.get("hold_intent") or {}
    package = state.get("hold_package") or state.get("selected_package") or intent.get("package_id")
    return str(package) if package else None


def _choice_to_record(prior: Optional[Dict[str, Any]], command: WorkflowCommand) -> Optional[str]:
    """The package choice this resume adds to the saved task, or None when nothing changes.

    A choice answers the review, so it is accepted only while the run waits for the
    traveler, and only for a package of the reviewed shortlist. Once the run went past
    the review, the saved choice stands.

    Raises:
        WorkflowRequestError: The package is not one of the reviewed alternatives.
        WorkflowConflictError: The run is not waiting for a review and saved another choice.
    """
    chosen = command.selected_package_id
    if chosen is None or prior is None:
        return None
    saved = _saved_inputs(prior).get("selected_package")
    waiting = any(item.get("name") in CONSENT_INTERRUPTS for item in pending_interrupts(prior))
    if not waiting:
        if chosen == saved:
            return None
        settled = saved or "its top-ranked package"
        raise WorkflowConflictError(
            f"This recovery is not waiting for a review, so its package cannot change now; it "
            f"continues with {settled}. Start a new recovery to choose again."
        )
    shortlist = review_shortlist(fold_snapshot(prior).get("packages"))
    if chosen not in shortlist:
        raise WorkflowRequestError(
            f"Choose one of the reviewed packages: {', '.join(shortlist)}."
        )
    return None if chosen == saved else chosen


def _check_thread_owner(prior: Optional[Dict[str, Any]], command: WorkflowCommand) -> None:
    """Refuse another traveler's thread, re-checked on every resume."""
    if prior is None:
        return
    owner = _owner(prior)
    if not owner:
        raise WorkflowAuthorizationError(
            f"Thread {command.thread_id} has no recorded owner and cannot be resumed."
        )
    if owner != command.traveler_id:
        raise WorkflowAuthorizationError(f"Thread {command.thread_id} belongs to another traveler.")


def _check_against(
    prior: Optional[Dict[str, Any]], command: WorkflowCommand, *, claimed: bool = False
) -> None:
    """Refuse a request the saved progress contradicts; ``claimed`` is the post-claim check."""
    if prior is not None and not command.resume:
        if claimed:
            raise WorkflowConflictError(
                "This recovery now has saved progress. Read its journey before resuming."
            )
        raise WorkflowConflictError(
            "This recovery already has saved progress. Read its journey and resume the same "
            "saved step, or start a new recovery."
        )
    if command.resume and not next_nodes(prior):
        if snapshot_finished(prior):
            raise WorkflowConflictError(
                "This workflow already finished, so it has no pending saved step to resume. "
                "Read its journey."
            )
        raise WorkflowConflictError("This workflow has no pending saved step to resume.")


def _traveler_confirmed(prior: Optional[Dict[str, Any]], command: WorkflowCommand) -> bool:
    """A resume confirms the hold only when the traveler answered a review or confirmation.

    That is: the saved run is waiting on a ``REVIEW_INTERRUPT`` or
    ``CONFIRM_INTERRUPT``, or it already got past ``prepare_hold``, which only
    runs after a confirmation. A ``pause_after`` pause is not an answer, and a
    run that crashed before any review was shown confirms nothing, so the gate
    stops it at ``prepare_hold`` and the traveler sees the plan first.
    """
    if not command.resume or prior is None:
        return False
    completed = set(prior["data"]["state"].get("completed_nodes") or [])
    return (
        any(item.get("name") in CONSENT_INTERRUPTS for item in pending_interrupts(prior))
        or _answered_review(prior)
        or "prepare_hold" in completed
    )


def _answered_review(prior: Dict[str, Any]) -> bool:
    """A worker died after the traveler answered a review or confirmation.

    Strands saved the answer with the interrupt state still activated.
    """
    internal = prior["data"]["state"].get("_internal_state") or {}
    interrupt_state = internal.get("interrupt_state") or {}
    interrupts = (interrupt_state.get("interrupts") or {}).values()
    return bool(interrupt_state.get("activated")) and any(
        item.get("name") in CONSENT_INTERRUPTS and item.get("response") is not None
        for item in interrupts
    )


def _timed(
    graph_state: Any, completed_before: Set[str], write_ms: List[int]
) -> List[Dict[str, Any]]:
    """Every span, with this invocation's measured snapshot writes attached in node order.

    One write follows each node that ran in this invocation, and Strands adds one more when
    the invocation ends. Fewer writes than nodes means a write cannot be matched to its node,
    so no time is shown rather than the wrong one.
    """
    per_node = node_spans(graph_state)
    fresh = [node_id for node_id, _ in per_node if node_id not in completed_before]
    timings = iter(write_ms if len(write_ms) >= len(fresh) else [])
    activities: List[Dict[str, Any]] = []
    for node_id, spans in per_node:
        took = next(timings, None) if node_id not in completed_before else None
        for span in spans:
            if (
                took is not None
                and str(span.get("title", "")).startswith(SNAPSHOT_PREFIX)
                and span.get("execution_time_ms") is None
            ):
                span = {**span, "execution_time_ms": took}
            activities.append(span)
    return activities


def _status_span(
    title: str, details: str, status: str, fields: List[Dict[str, str]]
) -> Dict[str, Any]:
    return activity(
        "result",
        title,
        details=details,
        telemetry={
            "category": "orchestration",
            "component": "Strands Graph",
            "status": status,
            "fields": [
                {"label": "snapshot_durable", "value": "true"},
                *fields,
                {"label": "snapshot_store", "value": SNAPSHOT_STORE},
                {"label": "durability", "value": "Aurora"},
            ],
        },
    )


class WorkflowRunner:
    """Claim, run or resume, and release one Phase 5 execution.

    Args:
        nodes: The graph's steps.
        storage_for: Builds the snapshot storage for a thread and execution.
        lease: Journey binding and the execution lease.
        worker_id: This worker's identity, recorded on the lease and every snapshot.
        lease_seconds: How long a claim survives without a heartbeat.
        heartbeat_seconds: How often the lease is renewed while the graph runs.
        pause_after: Stop after this node, before the next one starts. The scripted
            proofs set it; no request can.
        auditor: Writes one audit row per run. None writes none.

    Raises:
        ValueError: If ``pause_after`` names no node that another node follows.
    """

    def __init__(
        self,
        nodes: WorkflowNodes,
        *,
        storage_for: StorageFactory,
        lease: LeaseStore,
        worker_id: str = WORKER_ID,
        lease_seconds: int = LEASE_SECONDS,
        heartbeat_seconds: int = HEARTBEAT_SECONDS,
        pause_after: Optional[str] = None,
        auditor: Optional[RunAuditor] = None,
    ) -> None:
        self._auditor = auditor
        self._nodes = nodes
        self._storage_for = storage_for
        self._lease = lease
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._pause_after = pause_point(pause_after)

    async def run(
        self, command: WorkflowCommand, *, after_pause: Optional[AfterPause] = None
    ) -> Dict[str, Any]:
        """Run a fresh request or resume the saved one, and audit the run.

        One audit row is written unless the request was unusable or the thread is busy:
        nothing ran for that caller. A failed run, a refusal of another traveler's thread and a
        cancellation write their row too, with the error in ``turn_error``. See :meth:`_run`
        for the errors it raises.
        """
        with tool_log_scope() as calls:
            try:
                result = await self._run(command, after_pause)
            except (WorkflowRequestError, WorkflowConflictError):
                raise
            except (Exception, asyncio.CancelledError) as exc:
                await finish_write(self._audit(command, calls, rows=0, error=exc))
                raise
            rows = len(result.get("packages") or [])
            await finish_write(self._audit(command, calls, rows=rows, error=None))
            return result

    async def _run(
        self, command: WorkflowCommand, after_pause: Optional[AfterPause]
    ) -> Dict[str, Any]:
        """Validate, authorize, claim the lease, then run or resume the saved request.

        Raises:
            WorkflowRequestError: Invalid party size, or a thread id Strands cannot use.
            WorkflowAuthorizationError: The thread belongs to another traveler.
            WorkflowConflictError: Saved progress, nothing to resume, or a live owner.
            ExecutionLeaseLostError: Another worker took the thread mid-run.
            HoldOutcomeUnknown: The hold's outcome must be re-read before retrying.
        """
        _validate(command)
        prior = await self._read_snapshot(command)
        _check_thread_owner(prior, command)
        _check_against(prior, command)
        _choice_to_record(prior, command)
        try:
            journey_id = await self._lease.ensure_journey(command.traveler_id, command.thread_id)
        except PermissionError as exc:
            raise WorkflowAuthorizationError(
                "This workflow thread belongs to another journey."
            ) from exc
        claim = await self._lease.claim(
            command.traveler_id, journey_id, command.thread_id, self._worker_id, self._lease_seconds
        )
        if not claim.claimed:
            raise WorkflowConflictError(
                "This recovery is already running. Re-read its progress before resuming."
            )
        return await self._run_claimed(command, journey_id, claim, after_pause)

    async def _read_snapshot(self, command: WorkflowCommand) -> Optional[Dict[str, Any]]:
        # Decisions read the snapshot as saved; the graph itself reads it through
        # ResumableStorage. An answered-but-still-activated review is consent.
        storage = self._storage_for(
            command.thread_id, command.traveler_id, None, self._worker_id, lambda _ms: None
        )
        raw = await storage.read(snapshot_key(command.thread_id))
        return json.loads(raw) if raw else None

    async def _run_claimed(self, command, journey_id, claim, after_pause) -> Dict[str, Any]:
        terminal = "failed"
        work = asyncio.create_task(self._execute(command, journey_id, claim, after_pause))
        pulse = asyncio.create_task(self._heartbeat(command, claim))
        try:
            done, _ = await asyncio.wait((work, pulse), return_when=asyncio.FIRST_COMPLETED)
            if pulse in done:
                await pulse
            result = await work
            terminal = "paused" if result["workflow_status"] == "paused" else "succeeded"
            return result
        finally:
            for task in (work, pulse):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, pulse, return_exceptions=True)
            await self._release(command, journey_id, claim, terminal)

    async def _release(
        self, command: WorkflowCommand, journey_id: str, claim: ExecutionClaim, terminal: str
    ) -> None:
        """Release the lease, retrying briefly; a failure is logged, never raised.

        The release must land before the run reports ``paused``: a lease left ``running``
        refuses a resume as "already running" until it lapses. Attempts are spaced by
        ``RELEASE_RETRY_DELAYS`` and bounded together by ``RELEASE_SECONDS``. A dead process
        cannot run this at all: its lease expires and the next claimant marks it abandoned.
        """
        attempts = 0
        failure: Optional[Exception] = None
        try:
            async with data_api_timeout(RELEASE_SECONDS):
                for delay in (*RELEASE_RETRY_DELAYS, None):
                    attempts += 1
                    try:
                        await self._lease.release(
                            command.traveler_id, journey_id, claim.execution_id, terminal
                        )
                        return
                    except Exception as exc:
                        failure = exc
                        if delay is not None:
                            await asyncio.sleep(delay)
        except TimeoutError:
            logger.error(
                "execution_id=<%s>, thread_id=<%s>, status=<%s> | lease release failed: gave "
                "up after %d attempts in %d s; the lease lapses on its own within %g s, and a "
                "resume before then is refused as already running",
                claim.execution_id, command.thread_id, terminal, attempts, RELEASE_SECONDS,
                self._lease_seconds,
            )
            return
        logger.error(
            "execution_id=<%s>, thread_id=<%s>, status=<%s> | lease release failed after %d "
            "attempts; the lease lapses on its own within %g s, and a resume before then is "
            "refused as already running",
            claim.execution_id, command.thread_id, terminal, attempts, self._lease_seconds,
            exc_info=failure,
        )

    async def _audit(
        self, command: WorkflowCommand, calls: List[ToolCall], *, rows: int,
        error: Optional[BaseException],
    ) -> None:
        """Write the run's audit row; a failure is logged and never replaces the run's result."""
        if self._auditor is None:
            return
        try:
            record = RunAuditRecord(
                traveler_id=command.traveler_id, subject=command.caller_subject,
                tool_calls=tuple(calls), turn_error=turn_error_for(error), rows_returned=rows,
            )
            async with data_api_timeout(AUDIT_WRITE_SECONDS):
                await self._auditor.record(record)
        except Exception:
            logger.exception(
                "thread_id=<%s> | audit row could not be written; the run's own result stands",
                command.thread_id,
            )

    async def _heartbeat(self, command: WorkflowCommand, claim: ExecutionClaim) -> None:
        """Renew the lease every beat; raise when the lease is lost or cannot be confirmed.

        A renew that returns False means another worker took the thread: stop at once. A renew
        that raises is logged and tried again on the next beat. The run stops when no renew has
        succeeded since ``lease_seconds - HEARTBEAT_SAFETY_BEATS`` beats after the start of the
        last good one (or of the claim). Each renew runs as its own task and is never awaited
        past the deadline, because a database call that stalls cannot be interrupted.

        Raises:
            ExecutionLeaseLostError: The lease was taken over, or could not be renewed in time.
        """
        beat = self._heartbeat_seconds
        budget = max(beat, self._lease_seconds - HEARTBEAT_SAFETY_BEATS * beat)
        deadline = time.monotonic() + budget
        inflight: Optional[asyncio.Task] = None
        started = deadline
        try:
            while True:
                await asyncio.sleep(beat)
                if inflight is None:
                    started = time.monotonic()
                    inflight = asyncio.create_task(self._lease.renew(
                        command.traveler_id, claim.execution_id, self._lease_seconds
                    ))
                wait_for = max(0.0, min(beat, deadline - time.monotonic()))
                await asyncio.wait({inflight}, timeout=wait_for)
                if inflight.done():
                    renewed, inflight = _renewed(inflight, command.thread_id, claim), None
                    if renewed is False:
                        raise ExecutionLeaseLostError(
                            "The recovery worker lost its lease. Re-read the saved journey."
                        )
                    if renewed:
                        deadline = started + budget
                if time.monotonic() >= deadline:
                    raise ExecutionLeaseLostError(
                        "The recovery worker could not renew its lease in time and stopped. "
                        "Re-read the saved journey."
                    )
        finally:
            if inflight is not None and not inflight.done():
                inflight.cancel()
                inflight.add_done_callback(_consume_result)

    async def _execute(self, command, journey_id, claim, after_pause) -> Dict[str, Any]:
        # The pre-claim read only refuses obvious conflicts; every decision below
        # uses the snapshot as it stands now that this execution holds the lease.
        write_ms: List[int] = []
        storage = ResumableStorage(
            self._storage_for(
                command.thread_id,
                command.traveler_id,
                claim.execution_id,
                self._worker_id,
                write_ms.append,
            )
        )
        raw = await storage.read_after_claim(snapshot_key(command.thread_id))
        prior = json.loads(raw) if raw else None
        _check_thread_owner(prior, command)
        _check_against(prior, command, claimed=True)
        prior = await self._record_choice(storage, command, prior)
        # The choice is saved through this storage too, but it is not a node's snapshot.
        # Keeping its time would shift every later node onto its predecessor's write.
        write_ms.clear()
        session = SnapshotSessionManager(
            command.thread_id, storage=storage, multi_agent_save_latest_on="node"
        )
        run = RunContext(
            thread_id=command.thread_id,
            execution_id=claim.execution_id,
            traveler_confirmed=_traveler_confirmed(prior, command),
            review_requested=command.review_only,
            pause_after=self._pause_after,
            legacy_recovery=_legacy_recovery(prior) if command.resume else None,
        )
        graph = build_graph(self._nodes, run, session)
        completed_before = set(
            (prior or {}).get("data", {}).get("state", {}).get("completed_nodes") or []
        )
        await self._invoke(graph, self._task(command, journey_id, prior), command, claim, storage)
        previous = await self._previous_worker(command, claim) if command.resume else None
        result = self._outcome(
            command=command,
            graph=graph,
            prior=prior,
            previous_worker=previous,
            claim=claim,
            activities=_timed(graph.state, completed_before, write_ms),
        )
        if after_pause is not None and result["workflow_status"] == "paused":
            await after_pause(result, claim)
        return result

    async def _previous_worker(
        self, command: WorkflowCommand, claim: ExecutionClaim
    ) -> Optional[str]:
        """Restart telemetry must not change the outcome of an already saved run."""
        try:
            async with data_api_timeout(PREVIOUS_WORKER_SECONDS):
                return await self._lease.previous_worker(
                    command.traveler_id, command.thread_id, claim.execution_id
                )
        except Exception:
            logger.warning("execution_id=<%s> | previous worker unavailable", claim.execution_id)
            return None

    async def _invoke(
        self, graph: Any, task: Any, command: WorkflowCommand, claim: ExecutionClaim,
        storage: ResumableStorage,
    ) -> None:
        """After synthesis, preserve the hold and require durable evidence of completion."""
        try:
            await graph.invoke_async(task)
        except (ExecutionLeaseLostError, HoldOutcomeUnknown):
            raise
        except Exception as exc:
            completed = (node.node_id for node in graph.state.completed_nodes)
            if isinstance(exc, StorageError) and run_finished(completed):
                if await _saved_summary(storage, command):
                    logger.warning("execution_id=<%s> | verified saved summary after a "
                                   "final write error", claim.execution_id)
                    return
                if fold_state(graph.state).get("hold_id"):
                    _attach_release_note(exc, "hold left in place: the final save is unconfirmed")
                raise
            note = await self._compensate(graph, command.thread_id, claim.execution_id)
            if note is not None:
                _attach_release_note(exc, note)
            raise

    @staticmethod
    async def _record_choice(
        storage: Any, command: WorkflowCommand, prior: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Save the traveler's choice in the run's inputs before any step runs.

        The choice becomes part of the saved task, which every later snapshot carries,
        so a resume after a crash holds the package the traveler chose. The write is
        fenced by this execution's lease like every other snapshot write.
        """
        chosen = _choice_to_record(prior, command)
        if chosen is None:
            return prior
        inputs = {**_saved_inputs(prior), "selected_package": chosen}
        state = {**prior["data"]["state"], "current_task": run_task(**inputs)}
        recorded = {**prior, "data": {**prior["data"], "state": state}}
        await storage.write(snapshot_key(command.thread_id), json.dumps(recorded).encode("utf-8"))
        return recorded

    @staticmethod
    def _task(command: WorkflowCommand, journey_id: str, prior: Optional[Dict[str, Any]]) -> Any:
        pending = pending_interrupts(prior) if command.resume else []
        if pending:
            return [
                {"interruptResponse": {"interruptId": item["id"], "response": "approved"}}
                for item in pending
            ]
        if command.resume:
            return prior["data"]["state"]["current_task"]
        return run_task(
            query=command.query,
            traveler_id=command.traveler_id,
            conversation_id=command.thread_id,
            journey_id=journey_id,
            travelers_count=command.travelers_count,
            recovery=command.recovery,
        )

    async def _compensate(
        self, graph: Any, thread_id: str, execution_id: str
    ) -> Optional[str]:
        """Give back a hold this run committed before it failed.

        The release carries this run's execution id, so the holds Lambda refuses it, inside the
        same transaction as the update, when another worker has taken the run over. Returns a
        fixed phrase when a hold was left in place, else None.
        """
        state = fold_state(graph.state)
        intent = state.get("hold_intent") or {}
        package, duration = state.get("hold_package"), state.get("hold_duration")
        expected = intent.get("booking_id") or (
            hold_key(thread_id, str(package), str(duration)) if package and duration else None
        )
        self._nodes.release_note = None
        await self._nodes.release_hold(
            state, expected_hold_id=expected, execution_id=execution_id
        )
        return self._nodes.release_note

    def _outcome(
        self,
        *,
        command: WorkflowCommand,
        graph: Any,
        prior: Optional[Dict[str, Any]],
        previous_worker: Optional[str],
        claim: ExecutionClaim,
        activities: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        state = fold_state(graph.state)
        thread_id = command.thread_id
        base = {
            **state,
            "activities": activities,
            "conversation_id": thread_id,
            "execution_id": claim.execution_id,
            "worker_instance_id": self._worker_id,
            "plan_package_id": _plan_package(state),
        }
        finished = run_finished(node.node_id for node in graph.state.completed_nodes)
        if not finished:
            pending = sorted(node.node_id for node in graph.state.interrupted_nodes)
            if not pending:
                raise RuntimeError(
                    f"The graph for thread {thread_id} ended without finishing and nothing is "
                    "waiting for an answer. Re-read the saved journey before retrying."
                )
            return {
                **base,
                "workflow_status": "paused",
                "resumed_after_restart": False,
                "resumed_from_snapshot": None,
                "activities": activities + [_paused_span(thread_id, pending)],
                "response": (
                    f"Workflow paused after a saved step. Resume thread "
                    f"{thread_id} to continue with {', '.join(pending)}."
                ),
            }
        if not command.resume:
            return {
                **base,
                "workflow_status": "complete",
                "resumed_after_restart": False,
                "resumed_from_snapshot": None,
            }
        restarted = bool(previous_worker and previous_worker != self._worker_id)
        resumed_nodes = next_nodes(prior)
        return {
            **base,
            "workflow_status": "resumed",
            "resumed_after_restart": restarted,
            "resumed_from_snapshot": prior.get("created_at"),
            "activities": activities + [_resumed_span(thread_id, resumed_nodes, restarted)],
            "response": (
                f"Continued from the saved {', '.join(resumed_nodes)} step. "
                "The summary below describes the whole journey.\n\n" + state.get("response", "")
            ),
        }


async def _saved_summary(storage: ResumableStorage, command: WorkflowCommand) -> bool:
    """The last node save can succeed even when the later invocation-end save fails."""
    try:
        raw = await storage.read_for_execution(snapshot_key(command.thread_id))
        snapshot = json.loads(raw) if raw else None
        return snapshot_finished(snapshot) and not next_nodes(snapshot)
    except Exception:
        logger.warning("thread_id=<%s> | could not verify the final save", command.thread_id)
        return False


def _consume_result(task: "asyncio.Task[Any]") -> None:
    """Retrieve an abandoned renew's outcome so asyncio never reports it as unretrieved."""
    if not task.cancelled():
        task.exception()


def _renewed(task: "asyncio.Task[Any]", thread_id: str, claim: ExecutionClaim) -> Optional[bool]:
    """A finished renew's answer: True, False (lease lost), or None when it raised."""
    try:
        return bool(task.result())
    except Exception:
        logger.warning(
            "execution_id=<%s>, thread_id=<%s> | lease renewal failed; trying again on the "
            "next beat",
            claim.execution_id, thread_id, exc_info=True,
        )
        return None


def _attach_release_note(exc: BaseException, note: str) -> None:
    """Carry the fixed phrase about a hold left in place on the run's own error."""
    try:
        exc.hold_release = note  # type: ignore[attr-defined]
    except AttributeError:
        logger.warning("could not attach the hold release note to %s", type(exc).__name__)


def _paused_span(thread_id: str, pending: List[str]) -> Dict[str, Any]:
    return _status_span(
        "Workflow paused at a saved step",
        f"thread_id={thread_id}, next={', '.join(pending)}, store={SNAPSHOT_STORE}",
        "held",
        [
            {"label": "thread_id", "value": thread_id},
            {"label": "next_node", "value": ", ".join(pending)},
        ],
    )


def _resumed_span(thread_id: str, resumed: List[str], restarted: bool) -> Dict[str, Any]:
    observed = "observed" if restarted else "not observed"
    return _status_span(
        "Workflow resumed from a saved step",
        (
            f"thread_id={thread_id}, resumed={', '.join(resumed)}, "
            f"store={SNAPSHOT_STORE}, worker_restart={observed}"
        ),
        "ok",
        [
            {"label": "thread_id", "value": thread_id},
            {"label": "resumed_nodes", "value": ", ".join(resumed)},
            {"label": "worker_restart", "value": observed},
        ],
    )
