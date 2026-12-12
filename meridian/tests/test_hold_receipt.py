"""Readback must report the persisted TTL, including after a node replay.

These tests use an in-memory stand-in for the database, with no AWS calls.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from backend.agents.phase_05_workflow.nodes import (
    COMMITTED_HOLD_SQL,
    JOURNEY_LOCK_SQL,
    WorkflowNodes,
)
from backend.db.journey_document import _hold, _pending_decision, _recommendations, _selected_plan


SAVED_SNAPSHOT = {"status": "committed", "thread_id": "thread-test", "snapshot_id": "cp-test"}
HOLD_INTENT = {"hold_request_id": "request-test", "package_id": "PKG-1"}


async def unused_step(*_args, **_kwargs):
    raise AssertionError("the hold node must not search")


@pytest.mark.parametrize("completed", [
    {"hold_id": "booking-test"},
    {"workflow_status": "complete"},
    {"workflow_status": "resumed"},
])
def test_completed_intent_is_not_a_pending_decision(completed):
    values = {"hold_intent": HOLD_INTENT, **completed}
    result = _pending_decision(
        SAVED_SNAPSHOT, values, workflow_status=values.get("workflow_status")
    )
    assert result["status"] == "unavailable"


def test_prepared_intent_remains_pending_and_identifies_selected_package():
    values = {"hold_intent": HOLD_INTENT, "workflow_status": "paused"}
    decision = _pending_decision(SAVED_SNAPSHOT, values, workflow_status=values["workflow_status"])
    assert decision["status"] == "observed"
    assert decision["hold_request_id"] == "request-test"
    selection = _selected_plan(SAVED_SNAPSHOT, values)
    assert selection["package_id"] == "PKG-1"
    assert selection["source"].endswith("#channel:hold_intent")


def test_completed_hold_keeps_its_selection_without_a_pending_decision():
    values = {"hold_id": "booking-test", "hold_package": "PKG-1", "hold_intent": HOLD_INTENT}
    assert _pending_decision(SAVED_SNAPSHOT, values)["status"] == "unavailable"
    selection = _selected_plan(SAVED_SNAPSHOT, values)
    assert selection["package_id"] == "PKG-1"
    assert selection["source"].endswith("#channel:hold_package")


def test_legacy_selection_is_preserved_but_recommendations_are_not_a_selection():
    selection = _selected_plan(SAVED_SNAPSHOT, {"selected_package": "PKG-1"})
    assert selection["package_id"] == "PKG-1"
    assert selection["source"].endswith("#channel:selected_package")
    plan = _selected_plan(SAVED_SNAPSHOT, {"packages": [{"product_id": "PKG-1"}]})
    assert plan["status"] == "unavailable"


@pytest.mark.parametrize("channel", ["packages", "recommendations"])
def test_recommendation_evidence_cites_its_actual_snapshot_channel(channel):
    packages = [{"product_id": "PKG-1"}]
    result = _recommendations(SAVED_SNAPSHOT, {channel: packages})
    assert result["items"] == packages
    assert result["source"].endswith(f"#channel:{channel}")


@pytest.mark.parametrize("replayed", [False, True])
def test_hold_reports_the_gateway_receipt_even_when_it_is_old(monkeypatch, replayed):
    """The node asks the gateway for the hold and reports the receipt it returns."""
    gateway_calls = []
    reads = []
    receipt = {
        "status": "held",
        "createdAt": "2026-09-06 12:00:00+00",
        "expiresAt": "2026-09-06 12:15:00+00",
        "observedAt": "2026-09-06 12:10:00+00",
        "holdRequestId": "request-test", "packageId": "PKG-1", "duration": "2 nights",
        "travelers": 2, "totalAmount": "200.00",
    }

    @asynccontextmanager
    async def scoped_session(**kwargs):
        assert kwargs["traveler_id"] == "traveler-test"
        yield "transaction-test"

    async def execute(sql, params, **kwargs):
        assert "create_courtesy_hold" not in sql, "the node must not write the hold itself"
        if sql in (JOURNEY_LOCK_SQL, COMMITTED_HOLD_SQL):
            reads.append(params)
            return []
        assert "journey_executions" in sql and params == ("exe-test",)
        return [{"execution_id": "exe-test"}]

    async def recall_budget(traveler_id, transaction_id):
        assert (traveler_id, transaction_id) == ("traveler-test", "transaction-test")
        return [{"key": "budget_cap", "value": "$3,200"}]

    def call_tool(name, arguments):
        gateway_calls.append((name, arguments))
        return {"jsonrpc": "2.0", "id": "1", "result": {"isError": False, "content": [{
            "type": "text",
            "text": json.dumps({
                "hold": {"bookingId": "HLD-TEST", "journeyId": "journey-test",
                         "replayed": replayed, "seatsRemaining": None if replayed else 5,
                         **receipt},
                "governance": {"decision": "allow", "subject": "AROA-holds-lambda"},
            }),
        }]}}

    monkeypatch.setattr("backend.db.rds_data_client.get_rds_data_client", lambda: SimpleNamespace(scoped_session=scoped_session, execute=execute))
    monkeypatch.setattr("backend.agentcore.identity.get_agentcore_identity", lambda: SimpleNamespace(authorization_context=lambda: {}))
    monkeypatch.setattr(
        "backend.memory.store.get_memory_store",
        lambda: SimpleNamespace(recall_budget=recall_budget),
    )
    monkeypatch.setattr("backend.agentcore.gateway.get_agentcore_gateway", lambda: SimpleNamespace(call_tool=call_tool))
    nodes = WorkflowNodes(unused_step, unused_step)
    result = asyncio.run(nodes.hold({
        "traveler_id": "traveler-test", "conversation_id": "thread-test", "journey_id": "journey-test",
        "packages": [{"product_id": "PKG-1", "price": 100, "available_sizes": ["2 nights"]}],
        "hold_intent": {"package_id": "PKG-1", "duration": "2 nights", "quantity": 2, "unit_price": 100, "hold_request_id": "request-test", "booking_id": "HLD-TEST", "fingerprint": "test"},
    }, {"configurable": {"execution_id": "exe-test", "traveler_confirmed": True}}))
    assert reads == [("thread-test",), ("journey-test", "request-test")], (
        "the step looks for a committed hold under the journey lock before the call"
    )
    name, arguments = gateway_calls[0]
    assert name == "MeridianHolds___create_courtesy_hold"
    assert arguments["holdRequestId"] == "request-test"
    assert arguments["bookingId"] == "HLD-TEST"
    assert arguments["executionId"] == "exe-test"
    assert arguments["journeyRef"] == "thread-test"
    assert arguments["totalCents"] == 20000
    assert arguments["budgetCeilingCents"] == 640000
    assert arguments["travelerConfirmed"] is True
    assert result["hold_id"] == "HLD-TEST"
    assert result["journey_id"] == "journey-test"
    assert result["hold_expires_at"] == receipt["expiresAt"]
    assert result["hold_created_at"] == receipt["createdAt"]
    assert result["hold_observed_at"] == receipt["observedAt"]
    assert result["hold_seats_remaining"] == (None if replayed else 5)
    fields = {f["label"]: f["value"] for f in result["activities"][0]["telemetry"]["fields"]}
    assert fields["expires_at"] == receipt["expiresAt"]
    assert fields["replayed"] == ("yes" if replayed else "no")
    assert fields["cedar_decision"] == "allow"
    assert fields["workload"] == "AROA-holds-lambda"


def test_a_policy_denial_leaves_the_plan_unheld(monkeypatch):
    @asynccontextmanager
    async def scoped_session(**kwargs):
        yield "transaction-test"

    async def recall_budget(traveler_id, transaction_id):
        return []

    def call_tool(name, arguments):
        return {"jsonrpc": "2.0", "id": "1", "result": {"isError": True, "content": [{
            "type": "text", "text": "Tool Execution Denied: [No policy applies (denied by default).]",
        }]}}

    async def execute(sql, params, **kwargs):
        return []

    monkeypatch.setattr("backend.db.rds_data_client.get_rds_data_client", lambda: SimpleNamespace(scoped_session=scoped_session, execute=execute))
    monkeypatch.setattr("backend.agentcore.identity.get_agentcore_identity", lambda: SimpleNamespace(authorization_context=lambda: {}))
    monkeypatch.setattr(
        "backend.memory.store.get_memory_store",
        lambda: SimpleNamespace(recall_budget=recall_budget),
    )
    monkeypatch.setattr("backend.agentcore.gateway.get_agentcore_gateway", lambda: SimpleNamespace(call_tool=call_tool))
    nodes = WorkflowNodes(unused_step, unused_step)
    result = asyncio.run(nodes.hold({
        "traveler_id": "traveler-test", "conversation_id": "thread-test", "journey_id": "journey-test",
        "packages": [{"product_id": "PKG-1", "price": 100, "available_sizes": ["2 nights"]}],
        "hold_intent": {"package_id": "PKG-1", "duration": "2 nights", "quantity": 2, "unit_price": 100, "hold_request_id": "request-test", "booking_id": "HLD-TEST", "fingerprint": "test"},
    }))
    assert "hold_id" not in result
    denial = result["activities"][0]
    assert denial["telemetry"]["status"] == "denied"
    assert "Cedar policy refused" in denial["details"]
    assert result["activities"][-1]["telemetry"]["fields"]


def test_evidence_document_exposes_the_booking_timestamps():
    async def query(sql, params):
        assert params == ("journey-test",)
        return [{"status": "held", "hold_request_id": "req-1", "booking_id": "booking-1", "execution_id": "exec-1",
                 "hold_created_at": "2026-09-06 12:00:00+00", "hold_expires_at": "2026-09-06 12:15:00+00",
                 "observed_at": "2026-09-06 12:05:00+00", "package_id": "PKG-1", "duration": "2 nights",
                 "travelers_count": 2, "unit_price": "100.00", "total_amount": "200.00"}]
    hold = asyncio.run(_hold(query, "journey-test", {}))
    assert hold["hold_created_at"] == "2026-09-06T12:00:00+00:00"
    assert hold["hold_expires_at"] == "2026-09-06T12:15:00+00:00"
    assert hold["observed_at"] == "2026-09-06T12:05:00+00:00"
    assert hold["created_by_execution_id"] == "exec-1"
    assert hold["unit_price"] == "100.00"
    assert hold["total_amount"] == "200.00"
