"""The Strands runner against live Aurora: snapshots and the lease survive a killed process."""

import asyncio
import json
import os
import signal
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from strands.types.exceptions import StorageError

from backend.agents.phase_05_workflow.finished import snapshot_finished
from backend.agents.phase_05_workflow.graph import fold_snapshot, next_nodes
from backend.agents.phase_05_workflow.runner import WorkflowCommand, WorkflowConflictError
from backend.agents.phase_05_workflow.service import build_workflow_runner
from backend.agents.phase_05_workflow.snapshot_storage import AuroraSnapshotStorage
from backend.db.rds_data_client import get_rds_data_client
from tests.live_support import delete_unaudited_fixture
from tests.phase5_support import GatewayFake, fake_availability, fake_search
from tests.test_workflow_runtime_local_aurora import final, turn

pytestmark = pytest.mark.database
MERIDIAN = Path(__file__).resolve().parents[1]
TRAVELER = "trv_meridian_demo"


@pytest_asyncio.fixture
async def thread():
    client = get_rds_data_client()
    thread_id = f"wfr-{uuid.uuid4().hex[:10]}"
    yield client, thread_id
    rows = await client.execute(
        "SELECT journey_id FROM journey_threads WHERE thread_id = %s", (thread_id,),
    )
    await client.execute("DELETE FROM workflow_snapshots WHERE session_id = %s", (thread_id,))
    await client.execute("DELETE FROM journey_executions WHERE thread_id = %s", (thread_id,))
    await client.execute(
        "UPDATE journeys SET active_thread_id = NULL WHERE active_thread_id = %s", (thread_id,),
    )
    await client.execute("DELETE FROM journey_threads WHERE thread_id = %s", (thread_id,))
    for row in rows:
        await delete_unaudited_fixture(client, journey_ids=[row["journey_id"]])


async def worker(thread_id: str, mode: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.workflow_process", thread_id, mode,
        cwd=MERIDIAN, stdout=asyncio.subprocess.PIPE, env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )


async def next_event(process) -> dict:
    while line := await asyncio.wait_for(process.stdout.readline(), timeout=120):
        if line.startswith(b"{"):
            return json.loads(line)
    raise AssertionError("worker exited without an event")


@pytest.mark.parametrize("lose_synthesis", [False, True])
async def test_success_after_a_failed_final_save_needs_durable_synthesis(
    thread, monkeypatch, lose_synthesis,
):
    client, thread_id = thread
    gateway = GatewayFake(journey_id="jrn_live")
    runner = build_workflow_runner(
        search_fn=fake_search, availability_fn=fake_availability, gateway_call=gateway,
    )
    runner._nodes._prepare_governed_hold = AsyncMock(return_value=("jrn_live", 400000))
    runner._nodes._committed_hold = gateway.committed_hold
    runner._nodes._booking_status = AsyncMock(return_value=None)
    start = WorkflowCommand(
        query="Rework my Tokyo trip and check availability.", traveler_id=TRAVELER,
        thread_id=thread_id, recovery=True, travelers_count=2,
    )
    assert (await runner.run(start))["workflow_status"] == "paused"
    resume = WorkflowCommand(
        query="Resume workflow", traveler_id=TRAVELER, thread_id=thread_id, resume=True,
    )
    write = AuroraSnapshotStorage.write
    failed = []

    async def interrupt(storage, key, data):
        state = json.loads(data)["data"]["state"]
        if state["status"] == "completed" or (
            lose_synthesis and "synthesize" in state["completed_nodes"]
        ):
            failed.append(key)
            raise StorageError("final save interrupted")
        await write(storage, key, data)

    with monkeypatch.context() as scope:
        scope.setattr(AuroraSnapshotStorage, "write", interrupt)
        if lose_synthesis:
            with pytest.raises(StorageError):
                await runner.run(resume)
        else:
            assert (await runner.run(resume))["workflow_status"] == "resumed"
    assert failed
    [row] = await client.execute(
        "SELECT s.snapshot::text AS snapshot, e.status FROM workflow_snapshots s "
        "JOIN journey_executions e ON s.execution_id = e.execution_id "
        "WHERE s.session_id = %s AND e.attempt = 2 ORDER BY snapshot_seq DESC LIMIT 1",
        (thread_id,),
    )
    snapshot = json.loads(row["snapshot"])
    if lose_synthesis:
        assert row["status"] == "failed" and next_nodes(snapshot) == ["synthesize"]
        assert (await runner.run(resume))["hold_id"] == gateway.calls[0]["bookingId"]
    else:
        assert row["status"] == "succeeded" and snapshot_finished(snapshot)
        with pytest.raises(WorkflowConflictError, match="already finished"):
            await runner.run(resume)
    assert len(gateway.calls) == 1 and not gateway.releases


async def test_memory_search_saves_the_gateway_call_and_the_exact_grant(thread):
    client, thread_id = thread
    result = final(await turn(
        thread_id, "start", f"memory-{uuid.uuid4().hex}",
        recall="Recall my Tokyo plan and saved preferences",
    ))
    assert result["workflow_status"] == "complete"
    [row] = await client.execute(
        "SELECT s.snapshot::text AS snapshot, e.status, a.decision "
        "FROM workflow_snapshots s JOIN journey_executions e USING (execution_id) "
        "JOIN traveler_access_audit a ON a.audit_id = e.access_audit_id "
        "WHERE s.session_id = %s AND a.requested_traveler_id = %s "
        "ORDER BY s.snapshot_seq DESC LIMIT 1",
        (thread_id, TRAVELER),
    )
    assert (row["status"], row["decision"]) == ("succeeded", "allow")
    state = fold_snapshot(json.loads(row["snapshot"]))
    assert not state.get("hold_id")
    spans = {span["title"]: span for span in state["activities"]}
    call = spans["Gateway tool: MeridianCatalog___hybrid_trip_search"]
    assert call["telemetry"]["status"] == "ok"
    recall = spans["Workflow node: memory_recall"]
    fields = {f["label"]: f["value"] for f in recall["telemetry"]["fields"]}
    assert int(fields["memory_records"]) > 0
    assert int(fields["packages"]) == len(result["packages"])


async def test_a_killed_worker_is_replaced_and_the_hold_runs_once(thread):
    client, thread_id = thread
    first = await worker(thread_id, "start")
    assert (await next_event(first))["status"] == "paused"
    await first.wait()

    holder = await worker(thread_id, "hold")
    paused = await next_event(holder)
    assert paused["event"] == "paused"
    os.kill(holder.pid, signal.SIGKILL)
    await holder.wait()

    snapshots = await client.execute(
        "SELECT status, worker_id FROM workflow_snapshots "
        "WHERE session_id = %s ORDER BY snapshot_seq",
        (thread_id,),
    )
    assert snapshots[-1]["status"] == "interrupted"

    runner = build_workflow_runner(
        search_fn=fake_search, availability_fn=fake_availability,
        gateway_call=GatewayFake(journey_id="jrn_live"), lease_seconds=15, heartbeat_seconds=3,
    )
    runner._nodes._prepare_governed_hold = AsyncMock(return_value=("jrn_live", 400000))
    runner._nodes._committed_hold = AsyncMock(return_value=None)
    runner._nodes._booking_status = AsyncMock(return_value=None)
    command = WorkflowCommand(
        query="Resume workflow", traveler_id=TRAVELER, thread_id=thread_id, resume=True,
    )
    for _ in range(30):
        try:
            result = await runner.run(command)
            break
        except WorkflowConflictError:  # the dead worker's lease must expire first
            await asyncio.sleep(2)
    else:
        raise AssertionError("the dead worker's lease never cleared")

    assert result["workflow_status"] == "resumed"
    assert result["resumed_after_restart"] is True
    executions = await client.execute(
        "SELECT status FROM journey_executions WHERE thread_id = %s ORDER BY attempt", (thread_id,),
    )
    assert [row["status"] for row in executions] == ["paused", "abandoned", "succeeded"]
    hold_spans = [a for a in result["activities"] if a["title"] == "Workflow node: hold"]
    assert len(hold_spans) == 1, "the replacement must not run the committed hold again"
    count = await client.execute(
        "SELECT COUNT(*) AS n FROM workflow_snapshots WHERE session_id = %s", (thread_id,),
    )
    assert int(count[0]["n"]) >= 7
