"""The runner: lease, ownership, conflicts, review, resume, replay, compensation, timings."""

import asyncio
import dataclasses
import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from strands.storage import InMemoryStorage

from backend.agents.phase_05_workflow.governed_hold import HoldOutcomeUnknown
from backend.agents.phase_05_workflow.graph import run_task, snapshot_key
from backend.agents.phase_05_workflow import runner as runner_module
from backend.agents.phase_05_workflow.nodes import WorkflowNodes
from backend.agents.phase_05_workflow.runner import (
    WorkflowCommand,
    WorkflowConflictError,
    WorkflowRequestError,
    WorkflowRunner,
)
from backend.agents.phase_05_workflow.state import WorkflowAuthorizationError
from backend.db.journey_store import ExecutionLeaseLostError
from backend.prompt_ladder import PROMPT_LADDER
from tests.phase5_support import GatewayFake, InMemoryLease, fake_availability, fake_search

@pytest.fixture(autouse=True)
def no_release_backoff(monkeypatch):
    """Release retries run at once so a failing release does not slow the suite."""
    monkeypatch.setattr(runner_module, "RELEASE_RETRY_DELAYS", (0.0, 0.0, 0.0))


CANONICAL = PROMPT_LADDER[5].works[0]
RECOVERY = "My flight was canceled. Rework my Tokyo trip and check availability."


class SnapshotAppearsOnClaim(InMemoryLease):
    """A lease whose claim lands after another request saved progress for the thread."""

    def __init__(self, storage, key, snapshot):
        super().__init__()
        self._storage, self._key, self._snapshot = storage, key, snapshot

    async def claim(self, *args, **kwargs):
        await self._storage.write(self._key, self._snapshot)
        return await super().claim(*args, **kwargs)


class ServedReads:
    """Storage whose snapshot reads return the given snapshots in order, then the last again."""

    def __init__(self, inner, snapshots):
        self._inner, self._snapshots = inner, snapshots

    async def read(self, key):
        return self._snapshots.pop(0) if len(self._snapshots) > 1 else self._snapshots[0]

    def __getattr__(self, name):
        return getattr(self._inner, name)


class World:
    """One storage and lease store shared by every 'process' in a test."""

    def __init__(self):
        self.storages = {}
        self.served = {}
        self.lease = InMemoryLease()
        self.gateway = GatewayFake()

    def storage_for(self, thread_id, traveler_id, execution_id, worker_id, on_write):
        storage = self.storages.setdefault(thread_id, InMemoryStorage())
        if thread_id in self.served:
            return ServedReads(storage, self.served[thread_id])
        return storage

    async def pause_at_review(self, thread):
        """Run a fresh recovery to its REVIEW pause."""
        await self.runner().run(command(RECOVERY, thread=thread))

    async def finish(self, thread):
        """Resume the thread until it completes."""
        for _ in range(5):
            state = await self.runner().run(command(RECOVERY, resume=True, thread=thread))
            if state["workflow_status"] != "paused":
                return
        raise AssertionError(f"Thread {thread} was still paused after 5 resumes")

    async def snapshot(self, thread):
        return await self.storages[thread].read(snapshot_key(thread))

    def serve_reads(self, thread, snapshots):
        """Make decision reads of ``thread`` return ``snapshots`` in order."""
        self.served[thread] = list(snapshots)

    def released_statuses(self, thread):
        return [e["status"] for e in self.lease.executions if e["thread_id"] == thread]

    def runner(
        self, worker_id="worker-a", *, gateway=None, release=None, synthesize=None,
        pause_after=None, ceiling=400000, lease_seconds=60, heartbeat_seconds=1,
    ):
        nodes = WorkflowNodes(fake_search, fake_availability, gateway_call=gateway or self.gateway)
        nodes._prepare_governed_hold = AsyncMock(return_value=("jrn_test", ceiling))
        nodes._committed_hold = self.gateway.committed_hold
        nodes._booking_status = AsyncMock(return_value=None)
        if release is not None:
            nodes.release_hold = release
        if synthesize is not None:
            nodes.synthesize = synthesize
        return WorkflowRunner(
            nodes,
            storage_for=self.storage_for,
            lease=self.lease,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
            pause_after=pause_after,
        )


def command(
    query=CANONICAL, *, resume=False, traveler="trv_x", thread="t1", recovery=None, **kw
):
    """A start is a recovery unless a test says otherwise; a resume never declares one."""
    return WorkflowCommand(
        query=query, traveler_id=traveler, thread_id=thread, resume=resume, travelers_count=2,
        recovery=(not resume) if recovery is None else recovery, **kw
    )


def read_command():
    """A free-text read: no typed recovery, so it can never reach the hold."""
    return command("Find me a romantic trip to Paris", recovery=False)


async def test_a_paused_run_releases_its_lease_as_paused():
    world = World()
    result = await world.runner().run(command())
    assert result["workflow_status"] == "paused"
    assert result["response"].startswith("Workflow paused after a saved step.")
    assert result["activities"][-1]["title"] == "Workflow paused at a saved step"
    assert [e["status"] for e in world.lease.executions] == ["paused"]
    assert world.gateway.calls == []


async def test_resume_on_another_worker_holds_once_and_reports_the_restart():
    world = World()
    await world.runner("worker-a").run(command())
    result = await world.runner("worker-b").run(command("Resume workflow", resume=True))
    assert result["workflow_status"] == "resumed"
    assert result["resumed_after_restart"] is True
    assert result["resumed_from_snapshot"]
    assert result["hold_id"] == world.gateway.calls[0]["bookingId"]
    assert result["response"].startswith("Continued from the saved availability step.")
    assert "checkpoint" not in result["response"].lower()
    assert result["activities"][-1]["title"] == "Workflow resumed from a saved step"
    assert [e["status"] for e in world.lease.executions] == ["paused", "succeeded"]


async def test_resume_on_the_same_worker_does_not_claim_a_restart():
    world = World()
    await world.runner("worker-a").run(command())
    result = await world.runner("worker-a").run(command("Resume workflow", resume=True))
    assert result["resumed_after_restart"] is False


async def test_another_traveler_cannot_resume_or_restart_the_thread():
    world = World()
    await world.runner().run(command())
    with pytest.raises(WorkflowAuthorizationError, match="another traveler"):
        await world.runner().run(command(resume=True, traveler="trv_other"))
    with pytest.raises(WorkflowAuthorizationError):
        await world.runner().run(command(traveler="trv_other"))


async def test_a_restart_telemetry_timeout_cannot_fail_a_completed_recovery():
    world = World()
    await world.runner().run(command(RECOVERY))
    world.lease.previous_worker = AsyncMock(side_effect=TimeoutError("telemetry"))
    result = await world.runner("worker-b").run(command(RECOVERY, resume=True))
    assert result["workflow_status"] == "resumed"
    assert not result["resumed_after_restart"]
    assert world.released_statuses("t1") == ["paused", "succeeded"]
    assert len(world.gateway.receipts) == 1
    assert not world.gateway.releases


async def test_an_unresponsive_restart_lookup_has_a_separate_deadline(monkeypatch):
    world = World()
    await world.runner().run(command(RECOVERY))
    monkeypatch.setattr(runner_module, "PREVIOUS_WORKER_SECONDS", 0.05)

    async def stalled(*args):
        await asyncio.sleep(30)

    world.lease.previous_worker = stalled
    result = await asyncio.wait_for(
        world.runner().run(command(RECOVERY, resume=True)), timeout=3,
    )
    assert not result["resumed_after_restart"]
    assert world.released_statuses("t1") == ["paused", "succeeded"]


async def test_saved_progress_cannot_be_overwritten_by_a_fresh_start():
    world = World()
    await world.runner().run(command())
    with pytest.raises(WorkflowConflictError, match="already has saved progress") as raised:
        await world.runner().run(command())
    assert "checkpoint" not in str(raised.value).lower()
    assert "saved step" in str(raised.value)


async def test_a_finished_run_has_nothing_to_resume():
    world = World()
    await world.runner().run(read_command())
    with pytest.raises(WorkflowConflictError, match="no pending"):
        await world.runner().run(command("Resume workflow", resume=True))


async def test_a_busy_thread_is_refused_before_any_work():
    world = World()
    world.lease.busy = True
    with pytest.raises(WorkflowConflictError, match="already running"):
        await world.runner().run(command())
    assert world.gateway.calls == []
    assert world.lease.executions == []
    storage = world.storages.get("t1")
    assert (
        storage is None
        or await storage.read("session/t1/scopes/multiAgent/phase5/snapshots/snapshot_latest.json")
        is None
    )


async def test_lease_loss_stops_the_run_and_records_failure():
    world = World()
    world.lease.renewals_left = 0

    async def slow(state, config=None):
        await asyncio.sleep(3)
        return {"response": "late", "activities": state["activities"]}

    with pytest.raises(ExecutionLeaseLostError):
        await world.runner(synthesize=slow).run(read_command())
    assert [e["status"] for e in world.lease.executions] == ["failed"]


async def test_a_lost_hold_reply_resumes_the_same_request_on_a_new_worker():
    world = World()
    await world.runner("worker-a").run(command(RECOVERY))

    def lose(name, arguments):
        world.gateway(name, arguments)
        raise TimeoutError("reply lost after the business write")

    with pytest.raises(HoldOutcomeUnknown):
        await world.runner("worker-a", gateway=lose).run(command(RECOVERY, resume=True))
    result = await world.runner("worker-b").run(command(RECOVERY, resume=True))
    assert result["workflow_status"] == "resumed"
    assert len({call["holdRequestId"] for call in world.gateway.calls}) == 1
    assert result["hold_id"] == world.gateway.calls[0]["bookingId"]
    assert [e["status"] for e in world.lease.executions] == ["paused", "failed", "succeeded"]


@pytest.mark.parametrize("damage", [
    None, {"bookingId": "unrelated"}, {"journeyId": "wrong"}, {"holdRequestId": "wrong"},
    {"packageId": "wrong"}, {"duration": "other"}, {"travelers": 1}, {"totalAmount": "0.01"},
    {"createdAt": None}, {"observedAt": "2026-10-06T19:59:59Z"}, {"expiresAt": "not a time"},
    {"observedAt": "2026-10-06T20:00:01"}, {"observedAt": "2026-10-06T20:15:00Z"},
    {"status": None}, {"status": "confirmed"}, {"status": "invented"}, {"replayed": "false"},
    {"error": "hold_failed"}, {"governance": {"allowed": False}},
])
async def test_an_inconsistent_reply_resumes_from_the_saved_request(damage):
    world = World()
    await world.runner().run(command(RECOVERY))

    def corrupt(name, arguments):
        response = world.gateway(name, arguments)
        block = response["result"]["content"][0]
        body = json.loads(block["text"])
        if damage is None:
            body["hold"] = {}
        elif "error" in damage or "governance" in damage:
            body.update(damage)
        else:
            body["hold"].update(damage)
        block["text"] = json.dumps(body)
        return response

    with pytest.raises(HoldOutcomeUnknown):
        await world.runner(gateway=corrupt).run(command(RECOVERY, resume=True))
    [committed] = world.gateway.receipts.values()
    assert not world.gateway.releases
    result = await world.runner("replacement").run(command(RECOVERY, resume=True))
    assert result["hold_id"] == committed["bookingId"]
    assert result["hold_expires_at"] == committed["expiresAt"]
    assert len(world.gateway.calls) == 1


@pytest.mark.parametrize("code", ["hold_outcome_unknown"])
async def test_a_commit_error_response_preserves_the_pending_action_for_reconciliation(code):
    world = World()
    await world.runner().run(command(RECOVERY))

    def lose_commit_ack(name, arguments):
        world.gateway(name, arguments)
        return {"result": {"content": [{"text": json.dumps({"error": code})}]}}

    with pytest.raises(HoldOutcomeUnknown):
        await world.runner(gateway=lose_commit_ack).run(command(RECOVERY, resume=True))
    [committed] = world.gateway.receipts.values()
    result = await world.runner("replacement").run(command(RECOVERY, resume=True))
    assert result["hold_id"] == committed["bookingId"]
    assert result["hold_expires_at"] == committed["expiresAt"]
    assert len(world.gateway.receipts) == 1
    assert len(world.gateway.calls) == 1


async def test_a_lost_hold_reply_is_reconciled_after_the_budget_was_lowered():
    """A refusal of the retry is no proof that the first attempt did not commit.

    The first attempt commits a $200 hold for two and loses its reply. The traveler then
    lowers the saved budget to $100 for the party, so Cedar would refuse the same call now.
    The resume must find the committed hold, not report that none exists.
    """
    world = World()
    await world.runner("worker-a").run(command(RECOVERY))

    def lose(name, arguments):
        world.gateway(name, arguments)
        raise TimeoutError("reply lost after the business write")

    with pytest.raises(HoldOutcomeUnknown):
        await world.runner("worker-a", gateway=lose).run(command(RECOVERY, resume=True))
    [committed] = world.gateway.receipts.values()
    assert world.gateway.calls[0]["totalCents"] == 20000

    result = await world.runner("worker-b", ceiling=10000).run(command(RECOVERY, resume=True))
    assert result["workflow_status"] == "resumed"
    assert result["hold_id"] == committed["bookingId"]
    assert result["hold_expires_at"] == committed["expiresAt"]
    assert len(world.gateway.receipts) == 1, "no second reservation"
    assert world.gateway.denied == [], "the retry was reconciled, never refused"
    assert "No courtesy hold was recorded" not in result["response"]
    assert f"Aurora recorded courtesy hold {committed['bookingId']}" in result["response"]


async def test_a_new_hold_above_a_lowered_budget_is_still_refused():
    world = World()
    await world.runner("worker-a").run(command(RECOVERY))
    result = await world.runner("worker-a", ceiling=10000).run(command(RECOVERY, resume=True))
    assert "hold_id" not in result or not result.get("hold_id")
    assert len(world.gateway.denied) == 1 and world.gateway.receipts == {}
    assert "Cedar policy refused the hold" in "".join(
        span.get("details") or "" for span in result["activities"]
    )


async def test_a_resume_after_a_crash_before_review_does_not_hold():
    """Owner requirement: the resume of a run that never showed the review confirms nothing."""
    world = World()

    async def crash(state, config=None):
        raise RuntimeError("worker died in availability")

    nodes_crash = world.runner()
    nodes_crash._nodes.availability = crash
    with pytest.raises(RuntimeError, match="worker died"):
        await nodes_crash.run(command(RECOVERY))
    result = await world.runner("worker-b").run(command(RECOVERY, resume=True))
    assert result["workflow_status"] == "paused"
    assert world.gateway.calls == []


async def test_a_failure_after_the_hold_releases_only_this_runs_booking():
    world = World()
    released = []

    async def release(state, *, expected_hold_id=None, execution_id=None):
        released.append((state.get("hold_id"), expected_hold_id))
        return True

    async def explode(state, config=None):
        raise RuntimeError("synthesis exploded")

    await world.runner().run(command(RECOVERY))
    with pytest.raises(RuntimeError, match="synthesis exploded"):
        await world.runner(release=release, synthesize=explode).run(command(RECOVERY, resume=True))
    booking = world.gateway.calls[0]["bookingId"]
    assert released == [(booking, booking)]


async def test_snapshot_spans_carry_the_measured_write_time():
    world = World()
    timings = iter([111, 222, 333, 444])

    class Timed:
        """Delegates to the shared storage and reports each write to this call's callback."""

        def __init__(self, inner, on_write):
            self._inner, self._on_write = inner, on_write

        async def write(self, key, data):
            await self._inner.write(key, data)
            self._on_write(next(timings))

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def storage_for(thread_id, traveler_id, execution_id, worker_id, on_write):
        inner = world.storages.setdefault(thread_id, InMemoryStorage())
        return Timed(inner, on_write)

    runner = world.runner()
    runner._storage_for = storage_for
    result = await runner.run(command())
    snapshot_spans = [a for a in result["activities"] if a["title"].startswith("Snapshot saved: ")]
    assert [span["execution_time_ms"] for span in snapshot_spans] == [111, 222]


@pytest.mark.parametrize("count", [0, 21, True, 1.5])
async def test_party_size_is_validated(count):
    world = World()
    with pytest.raises(ValueError, match="travelers_count"):
        await world.runner().run(
            WorkflowCommand(
                query=CANONICAL, traveler_id="trv_x", thread_id="t1", travelers_count=count
            )
        )


async def test_a_snapshot_without_a_recorded_owner_cannot_be_resumed():
    world = World()
    ownerless = run_task(
        query=CANONICAL, conversation_id="t1", journey_id="j", travelers_count=2
    )
    envelope = {
        "data": {
            "state": {
                "current_task": ownerless,
                "next_nodes_to_execute": ["availability"],
            }
        }
    }
    storage = world.storages.setdefault("t1", InMemoryStorage())
    await storage.write(snapshot_key("t1"), json.dumps(envelope).encode())
    with pytest.raises(WorkflowAuthorizationError, match="no recorded owner"):
        await world.runner().run(command("Resume workflow", resume=True))
    assert world.lease.executions == []
    assert world.gateway.calls == []


async def test_a_thread_bound_to_another_travelers_journey_is_refused_without_a_snapshot():
    world = World()
    world.lease.traveler_threads["t1"] = "trv_other"
    with pytest.raises(WorkflowAuthorizationError, match="another journey"):
        await world.runner().run(command())
    assert world.lease.executions == []
    assert world.gateway.calls == []


async def test_progress_saved_between_the_read_and_the_claim_conflicts_and_fails_the_claim():
    world = World()
    await world.runner().run(command(thread="donor"))
    donor = world.storages["donor"]
    snapshot = await donor.read(snapshot_key("donor"))
    storage = world.storages.setdefault("t1", InMemoryStorage())
    world.lease = SnapshotAppearsOnClaim(storage, snapshot_key("t1"), snapshot)
    with pytest.raises(WorkflowConflictError, match="now has saved progress"):
        await world.runner().run(command())
    assert [e["status"] for e in world.lease.executions] == ["failed"]
    assert world.gateway.calls == []


async def test_a_resume_keeps_the_saved_party_size():
    world = World()
    start = WorkflowCommand(
        query=RECOVERY, traveler_id="trv_x", thread_id="t1", travelers_count=3, recovery=True
    )
    await world.runner().run(start)
    resume = WorkflowCommand(
        query="Resume workflow", traveler_id="trv_x", thread_id="t1", resume=True,
        travelers_count=1,
    )
    await world.runner("worker-b").run(resume)
    assert [call["travelers"] for call in world.gateway.calls] == [3]


async def test_resuming_a_pause_after_pause_is_not_consent_to_the_hold():
    """Owner requirement: only an answered review or confirmation lets a hold through."""
    world = World()
    paused = await world.runner(pause_after="classify").run(command(RECOVERY))
    assert paused["workflow_status"] == "paused"
    assert world.gateway.calls == []

    stopped = await world.runner().run(command(RECOVERY, resume=True))
    assert stopped["workflow_status"] == "paused"
    assert "prepare_hold" in stopped["response"]
    assert world.gateway.calls == []

    placed = await world.runner().run(command(RECOVERY, resume=True))
    assert placed["workflow_status"] == "resumed"
    assert len(world.gateway.calls) == 1
    assert world.gateway.calls[0]["travelerConfirmed"] is True


async def test_a_pause_after_pause_taken_after_confirm_resumes_without_asking_again():
    """The kill-and-resume path: CONFIRM, then pause_after=hold, then a plain resume."""
    world = World()
    await world.runner().run(command(RECOVERY))
    held = await world.runner(pause_after="hold").run(command(RECOVERY, resume=True))
    assert held["workflow_status"] == "paused"
    assert len(world.gateway.calls) == 1

    done = await world.runner().run(command(RECOVERY, resume=True))
    assert done["workflow_status"] == "resumed"
    assert len(world.gateway.calls) == 1
    assert done["hold_id"] == world.gateway.calls[0]["bookingId"]


class LeaseLostAfterFirstWrite:
    """A storage whose second snapshot write finds that another worker took the thread."""

    def __init__(self, inner):
        self._inner, self._writes = inner, 0

    async def write(self, key, data):
        self._writes += 1
        if self._writes > 1:
            raise ExecutionLeaseLostError("exe_t1_1 no longer runs thread t1")
        await self._inner.write(key, data)

    def __getattr__(self, name):
        return getattr(self._inner, name)


async def test_a_snapshot_write_refused_for_a_lost_lease_stops_the_run_as_lease_loss():
    world = World()
    ran, released = [], []

    async def release(state, *, expected_hold_id=None, execution_id=None):
        released.append(expected_hold_id)
        return True

    runner = world.runner(release=release)
    for name in ("classify", "search", "availability", "prepare_hold", "hold", "synthesize"):
        original = getattr(runner._nodes, name)

        async def spy(state, config=None, _original=original, _name=name):
            ran.append(_name)
            return await _original(state, config)

        setattr(runner._nodes, name, spy)
    runner._storage_for = lambda *args: LeaseLostAfterFirstWrite(
        world.storages.setdefault("t1", InMemoryStorage())
    )
    with pytest.raises(ExecutionLeaseLostError, match="no longer runs thread t1"):
        await runner.run(command(RECOVERY))
    assert ran == ["classify", "search"]
    assert world.gateway.calls == []
    assert released == []
    assert [e["status"] for e in world.lease.executions] == ["failed"]


@pytest.mark.parametrize("thread", ["a/b", "../x", "..", ".", "   "])
async def test_a_thread_id_strands_rejects_is_refused_before_any_claim(thread):
    world = World()
    with pytest.raises(WorkflowRequestError, match="thread_id"):
        await world.runner().run(command(thread=thread))
    assert world.lease.traveler_threads == {}
    assert world.lease.executions == []
    assert world.storages == {}


async def test_a_failed_release_does_not_hide_the_lease_loss():
    world = World()
    world.lease.renewals_left = 0

    async def release(*args, **kwargs):
        raise RuntimeError("aurora blip during release")

    world.lease.release = release

    async def slow(state, config=None):
        await asyncio.sleep(3)
        return {"response": "late", "activities": state["activities"]}

    with pytest.raises(ExecutionLeaseLostError):
        await world.runner(synthesize=slow).run(read_command())


async def test_a_failed_release_is_logged_with_its_execution(caplog):
    world = World()

    async def release(*args, **kwargs):
        raise RuntimeError("aurora blip during release")

    world.lease.release = release
    with caplog.at_level(logging.ERROR, logger="backend.agents.phase_05_workflow.runner"):
        result = await world.runner().run(read_command())
    assert result["workflow_status"] == "complete"
    assert any(
        "exe_t1_1" in record.getMessage() and "t1" in record.getMessage()
        for record in caplog.records
    )


class _Node:
    def __init__(self, node_id):
        self.node_id = node_id


def _unfinished_graph(*, interrupted=()):
    state = SimpleNamespace(
        completed_nodes=set(), interrupted_nodes={_Node(n) for n in interrupted},
        task="{}", execution_order=[], results={},
    )
    return SimpleNamespace(state=state)


async def test_a_graph_that_ended_unfinished_with_nothing_waiting_is_an_error():
    runner = World().runner()
    with pytest.raises(RuntimeError, match="ended without finishing"):
        runner._outcome(
            command=command(), graph=_unfinished_graph(), prior=None, previous_worker=None,
            claim=SimpleNamespace(execution_id="exe_1"), activities=[],
        )


async def test_a_graph_waiting_on_an_interrupt_is_reported_paused():
    runner = World().runner()
    result = runner._outcome(
        command=command(), graph=_unfinished_graph(interrupted=["prepare_hold"]), prior=None,
        previous_worker=None, claim=SimpleNamespace(execution_id="exe_1"), activities=[],
    )
    assert result["workflow_status"] == "paused"
    assert "continue with prepare_hold." in result["response"]


async def test_a_corrupt_current_task_means_no_recorded_owner():
    world = World()
    envelope = {"data": {"state": {
        "current_task": "{not json", "next_nodes_to_execute": ["availability"],
    }}}
    storage = world.storages.setdefault("t1", InMemoryStorage())
    await storage.write(snapshot_key("t1"), json.dumps(envelope).encode())
    with pytest.raises(WorkflowAuthorizationError, match="no recorded owner"):
        await world.runner().run(command("Resume workflow", resume=True))
    assert world.lease.executions == []
    assert world.gateway.calls == []


async def test_cancelling_the_run_inside_the_hold_fails_the_lease_and_a_resume_replays_it():
    """A cancelled run did not finish and its hold outcome is unknown, so the lease is
    released as ``failed``: that frees the thread at once and records no success. No
    compensation runs, because the hold may have committed; the resume replays it."""
    world = World()
    await world.runner("worker-a").run(command(RECOVERY))
    entered, proceed, done = threading.Event(), threading.Event(), threading.Event()

    def blocked(name, arguments):
        entered.set()
        proceed.wait(5)
        try:
            return world.gateway(name, arguments)
        finally:
            done.set()

    task = asyncio.create_task(
        world.runner("worker-a", gateway=blocked).run(command(RECOVERY, resume=True))
    )
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    proceed.set()
    await asyncio.to_thread(done.wait, 5)
    assert [e["status"] for e in world.lease.executions] == ["paused", "failed"]

    result = await world.runner("worker-b").run(command(RECOVERY, resume=True))
    assert result["workflow_status"] == "resumed"
    assert len({call["holdRequestId"] for call in world.gateway.calls}) == 1
    assert len(world.gateway.receipts) == 1
    assert result["hold_id"] == world.gateway.calls[0]["bookingId"]
    assert [e["status"] for e in world.lease.executions] == ["paused", "failed", "succeeded"]


def test_the_command_carries_no_pause_point():
    assert "pause_after" not in {f.name for f in dataclasses.fields(WorkflowCommand)}


def test_a_runner_refuses_a_pause_point_that_never_pauses():
    world = World()
    with pytest.raises(ValueError, match="synthesize"):
        WorkflowRunner(
            world.runner()._nodes, storage_for=world.storage_for, lease=InMemoryLease(),
            pause_after="synthesize",
        )


async def test_a_resume_decides_from_the_snapshot_saved_after_its_claim():
    """The first read shows a paused review; by the claim another worker finished the thread."""
    world = World()
    await world.pause_at_review("t-race")
    paused = await world.snapshot("t-race")
    await world.finish("t-race")
    finished = await world.snapshot("t-race")
    calls_before = len(world.gateway.calls)
    statuses_before = len(world.released_statuses("t-race"))
    world.serve_reads("t-race", [paused, finished])

    with pytest.raises(WorkflowConflictError, match="no pending saved step"):
        await world.runner().run(command(RECOVERY, resume=True, thread="t-race"))
    assert len(world.gateway.calls) == calls_before
    released = world.released_statuses("t-race")
    assert len(released) == statuses_before + 1
    assert released[-1] == "failed"


LEAK = "arn:aws:iam::123456789012:role/x Bearer abc.def.ghi"


def _failing_gateway(monkeypatch, kind):
    from backend.agentcore import gateway as gateway_module

    class Gateway:
        def call_tool(self, tool, arguments):
            if kind == "transport":
                raise RuntimeError(f"Gateway HTTP 403: denied for {LEAK}")
            return {"result": {"isError": True, "content": [
                {"type": "text", "text": f"Tool Execution Denied: {LEAK}"}]}}

    monkeypatch.setattr(gateway_module, "get_agentcore_gateway", lambda: Gateway())


def _gateway_search_runner(world):
    from backend.agents.phase_05_workflow.governed_tools import gateway_search

    nodes = WorkflowNodes(gateway_search, fake_availability, gateway_call=world.gateway)
    nodes._prepare_governed_hold = AsyncMock(return_value=("jrn_test", 400000))
    return WorkflowRunner(
        nodes, storage_for=world.storage_for, lease=world.lease, worker_id="worker-a",
        heartbeat_seconds=1,
    )


@pytest.mark.parametrize("kind", ["transport", "envelope"])
async def test_a_gateway_failure_survives_the_graph_with_its_code_and_leaks_no_text(
    monkeypatch, kind
):
    from backend.agents.phase_05_workflow import runtime_entry as entry
    from backend.agents.phase_05_workflow.governed_tools import GatewayToolError

    _failing_gateway(monkeypatch, kind)
    world = World()
    with pytest.raises(GatewayToolError) as raised:
        await _gateway_search_runner(world).run(command(RECOVERY, thread="leak"))
    assert raised.value.tool == "MeridianCatalog___hybrid_trip_search"

    payload = {"event": "workflow_turn", "mode": "start", "thread_id": "leak2",
               "traveler_id": "trv_x", "query": RECOVERY, "travelers_count": 2}
    events = [e async for e in entry.workflow_turn(
        payload, session_id="s", runner_factory=lambda wid: _gateway_search_runner(world))]
    assert events[-1]["code"] == "gateway_tool"

    stored = ""
    for thread, storage in world.storages.items():
        stored += json.dumps(await storage.read(snapshot_key(thread)), default=repr)
    assert stored, "the failed node should have been snapshotted"
    for text in (stored, json.dumps(events), repr(raised.value)):
        assert "123456789012" not in text and "abc.def.ghi" not in text


async def test_a_cedar_denial_envelope_reaches_no_snapshot_event_or_response():
    from backend.agents.phase_05_workflow import runtime_entry as entry

    denial = {"result": {"isError": True, "content": [{"type": "text", "text": (
        f"AuthorizeActionException - Tool Execution Denied: role {LEAK} account 123456789012")}]}}
    world = World()
    await world.pause_at_review("deny")
    runner = world.runner(gateway=lambda name, arguments: denial)
    events = [e async for e in entry.workflow_turn(
        {"event": "workflow_turn", "mode": "resume", "thread_id": "deny", "traveler_id": "trv_x",
         "query": RECOVERY, "travelers_count": 2},
        session_id="s", runner_factory=lambda wid: runner)]
    assert events[-1]["type"] == "result"
    assert any(s["title"] == "Workflow node: hold not placed"
               for s in events[-1]["state"]["activities"])
    stored = json.dumps(await world.snapshot("deny"), default=repr)
    for text in (stored, json.dumps(events)):
        assert "123456789012" not in text and "arn:aws" not in text
        assert "abc.def.ghi" not in text


@pytest.mark.parametrize("query", [CANONICAL, RECOVERY])
async def test_recovery_words_without_the_typed_intent_never_hold_in_a_full_run(query):
    """Old keyword-only path: start, answer the pauses, resume. No hold is ever requested."""
    world = World()
    await world.runner().run(command(query, recovery=False))
    for _ in range(2):
        try:
            result = await world.runner("worker-b").run(command("Resume", resume=True))
        except WorkflowConflictError:
            break
        assert "hold_id" not in result or result["hold_id"] is None
    assert world.gateway.calls == []


async def test_a_resume_cannot_declare_a_recovery():
    world = World()
    with pytest.raises(WorkflowRequestError, match="recovery"):
        await world.runner().run(command("Resume", resume=True, recovery=True))
    assert world.gateway.calls == []


async def resave_inputs(world, thread="t1", **changes):
    """Rewrite the saved task's inputs: a value sets a key, ``None`` removes it.

    A run paused before the typed intent shipped has no ``recovery`` key at all.
    """
    key = snapshot_key(thread)
    snapshot = json.loads(await world.storages[thread].read(key))
    inputs = json.loads(snapshot["data"]["state"]["current_task"])
    for name, value in changes.items():
        inputs.pop(name, None) if value is None else inputs.__setitem__(name, value)
    snapshot["data"]["state"]["current_task"] = json.dumps(inputs, sort_keys=True)
    await world.storages[thread].write(key, json.dumps(snapshot).encode("utf-8"))


async def resume_from_review(world, query, **changes):
    """Pause after search for review, rewrite the saved inputs, then resume.

    The hold edge is read when availability finishes, so only a run paused before that point
    (at the review) is decided by the saved inputs.
    """
    await world.runner().run(command(query, recovery=True, review_only=True))
    await resave_inputs(world, **changes)
    return await world.runner("worker-b").run(command("Resume", resume=True))


async def test_a_legacy_run_with_recovery_wording_still_holds_on_resume():
    """Paused before the deploy: no recovery key, so the old keyword rule decides, once."""
    world = World()
    await resume_from_review(world, RECOVERY, recovery=None)
    assert [call["travelerConfirmed"] for call in world.gateway.calls] == [True]


async def test_a_legacy_run_without_recovery_wording_does_not_hold():
    world = World()
    result = await resume_from_review(world, "Find me another way to Tokyo.", recovery=None)
    assert world.gateway.calls == []
    assert result["workflow_status"] != "paused"


async def test_a_saved_recovery_of_false_never_holds_even_with_recovery_wording():
    world = World()
    await resume_from_review(world, RECOVERY, recovery=False)
    assert world.gateway.calls == []


async def test_a_legacy_rule_does_not_rewrite_the_saved_inputs():
    world = World()
    await resume_from_review(world, RECOVERY, recovery=None)
    snapshot = json.loads(await world.snapshot("t1"))
    assert "recovery" not in json.loads(snapshot["data"]["state"]["current_task"])


async def test_a_new_start_without_the_intent_never_holds_whatever_it_says():
    world = World()
    await world.runner().run(command(RECOVERY, recovery=False))
    assert world.gateway.calls == []


async def _slow_synthesize(state, config=None):
    await asyncio.sleep(3)
    return {"response": "late", "activities": state["activities"]}


async def test_a_renew_that_raises_once_is_retried_on_the_next_beat():
    world = World()
    real = world.lease.renew
    calls = []

    async def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Data API throttled")
        return await real(*args, **kwargs)

    world.lease.renew = flaky
    result = await world.runner(synthesize=_slow_synthesize).run(read_command())
    assert result["workflow_status"] == "complete"
    assert len(calls) >= 2
    assert [e["status"] for e in world.lease.executions] == ["succeeded"]


async def test_a_renew_that_returns_false_still_stops_the_run_at_once():
    world = World()
    world.lease.renewals_left = 0
    started = time.monotonic()
    with pytest.raises(ExecutionLeaseLostError):
        await world.runner(synthesize=_slow_synthesize, heartbeat_seconds=0.1).run(read_command())
    assert time.monotonic() - started < 1.5


async def test_a_renew_that_never_returns_stops_the_run_within_the_lease():
    world = World()

    async def stalled(*args, **kwargs):
        await asyncio.sleep(3600)

    world.lease.renew = stalled
    started = time.monotonic()
    with pytest.raises(ExecutionLeaseLostError, match="lease"):
        await world.runner(
            synthesize=_slow_synthesize, lease_seconds=1.5, heartbeat_seconds=0.25
        ).run(read_command())
    assert time.monotonic() - started < 2.0
    assert [e["status"] for e in world.lease.executions] == ["failed"]


async def test_renews_that_keep_raising_stop_the_run_at_the_deadline(caplog):
    world = World()

    async def throttled(*args, **kwargs):
        raise RuntimeError("Data API throttled")

    world.lease.renew = throttled
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="backend.agents.phase_05_workflow.runner"):
        with pytest.raises(ExecutionLeaseLostError):
            await world.runner(
                synthesize=_slow_synthesize, lease_seconds=1.5, heartbeat_seconds=0.25
            ).run(read_command())
    assert time.monotonic() - started < 2.0
    assert any("lease renewal failed" in r.getMessage() for r in caplog.records)


async def test_a_release_that_fails_twice_is_retried_and_settles_the_lease():
    world = World()
    real = world.lease.release
    attempts = []

    async def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= 2:
            raise RuntimeError("aurora blip during release")
        await real(*args, **kwargs)

    world.lease.release = flaky
    result = await world.runner().run(command())
    assert result["workflow_status"] == "paused"
    assert len(attempts) == 3
    assert [e["status"] for e in world.lease.executions] == ["paused"]


async def test_a_release_that_always_fails_is_bounded_and_logged(caplog, monkeypatch):
    monkeypatch.setattr(runner_module, "RELEASE_RETRY_DELAYS", (0.05, 0.05, 0.05))
    world = World()
    attempts = []

    async def broken(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("aurora blip during release")

    world.lease.release = broken
    started = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="backend.agents.phase_05_workflow.runner"):
        result = await world.runner().run(command())
    assert result["workflow_status"] == "paused"
    assert len(attempts) == 4
    assert time.monotonic() - started < 2.0
    assert any(
        "exe_t1_1" in r.getMessage() and "lease release failed" in r.getMessage()
        and "4 attempts" in r.getMessage()
        for r in caplog.records
    )


async def test_a_release_that_hangs_is_cut_off_by_the_overall_timeout(monkeypatch):
    monkeypatch.setattr(runner_module, "RELEASE_SECONDS", 0.3)
    world = World()

    async def hung(*args, **kwargs):
        await asyncio.sleep(3600)

    world.lease.release = hung
    started = time.monotonic()
    result = await world.runner().run(command())
    assert result["workflow_status"] == "paused"
    assert time.monotonic() - started < 2.0
