"""Regression tests for the Phase 4 -> Workflow handoff prompt."""

import asyncio

import pytest
from pydantic import ValidationError

from backend.http_auth import HttpPrincipal
from backend.routers.chat import (
    BookingRequest,
    ChatRequest,
    OrderRequest,
    Product,
    chat,
)
from backend.routers.chat_phases import _needs_saved_step_workflow, _workflow_handoff_message

PRINCIPAL = HttpPrincipal(
    subject_id="test-client",
    traveler_id="trv_meridian_demo",
    authentication="test",
)


@pytest.mark.parametrize(("model", "params"), [
    (ChatRequest, {"message": "Hello", "phase": 4}),
    (OrderRequest, {"product_id": "PKG-1", "phase": 4}),
    (BookingRequest, {"booking_id": "hold-1", "phase": 4}),
])
def test_phase_four_enforces_the_persisted_conversation_limit(model, params):
    model(**params, conversation_id="a" * 50)
    with pytest.raises(ValidationError, match="50"):
        model(**params, conversation_id="a" * 51)


def test_workflow_threads_can_still_use_the_full_request_limit():
    request = ChatRequest(message="Plan", phase=5, conversation_id="a" * 128)
    assert len(request.conversation_id) == 128


def test_concierge_offers_recovery_without_teaching_instructions_or_starting_work(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(
        "backend.routers.chat._catalog_destinations", AsyncMock(return_value=["Tokyo"])
    )
    production = AsyncMock(side_effect=AssertionError("No unrelated production search"))
    workflow = AsyncMock(side_effect=AssertionError("Opening chat does not authorize recovery"))
    monkeypatch.setattr("backend.routers.chat.production_search", production)
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    prompt = "My flight was canceled. Rework my Tokyo trip, then check availability."
    response = asyncio.run(chat(ChatRequest(
        message=prompt, phase=4, experience="concierge", conversation_id="current-chat",
    ), PRINCIPAL))
    assert response.recovery_request == prompt
    assert response.conversation_id == "current-chat"
    assert "hold" in response.message
    assert not any(word in response.message.lower() for word in ["workflow", "phase", "checkpoint"])
    production.assert_not_called()
    workflow.assert_not_called()


def test_concierge_review_request_reaches_the_workflow_without_resuming(monkeypatch):
    from unittest.mock import AsyncMock
    workflow = AsyncMock(return_value=(
        [], [], "Shortlist ready for review.", "recovery-thread", "paused", False, None))
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    response = asyncio.run(chat(ChatRequest(
        message="Rework my trip and check availability", phase=5, review_only=True,
        conversation_id="recovery-thread", travelers_count=2,
    ), PRINCIPAL))
    assert response.workflow_status == "paused"
    assert workflow.call_args.kwargs["review_only"] is True
    assert workflow.call_args.kwargs["resume"] is False
    assert workflow.call_args.kwargs["travelers_count"] == 2


def test_the_recovery_intent_reaches_the_workflow_and_words_alone_do_not(monkeypatch):
    from unittest.mock import AsyncMock
    workflow = AsyncMock(return_value=(
        [], [], "Shortlist ready for review.", "recovery-thread", "paused", False, None))
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    prompt = "My flight was canceled. Rework my Tokyo trip, then check availability."
    asyncio.run(chat(ChatRequest(
        message=prompt, phase=5, conversation_id="recovery-thread", intent="recovery",
    ), PRINCIPAL))
    assert workflow.call_args.kwargs["recovery"] is True
    asyncio.run(chat(ChatRequest(
        message=prompt, phase=5, conversation_id="recovery-thread",
    ), PRINCIPAL))
    assert workflow.call_args.kwargs.get("recovery", False) is False


def test_an_intent_is_refused_on_any_other_phase_and_on_a_resume(monkeypatch):
    from fastapi import HTTPException
    from pydantic import ValidationError
    from unittest.mock import AsyncMock
    workflow = AsyncMock()
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    with pytest.raises(ValidationError):
        ChatRequest(message="Rework my trip", phase=4, intent="recovery")
    with pytest.raises(ValidationError):
        ChatRequest(message="Rework my trip", phase=5, intent="hold")
    with pytest.raises(HTTPException) as error:
        asyncio.run(chat(ChatRequest(
            message="Resume workflow from the saved step", phase=5, resume=True,
            conversation_id="recovery-thread", intent="recovery",
        ), PRINCIPAL))
    assert error.value.status_code == 422
    workflow.assert_not_called()


def test_review_only_cannot_resume_into_an_inventory_action(monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import AsyncMock
    workflow = AsyncMock()
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    with pytest.raises(HTTPException) as error:
        asyncio.run(chat(ChatRequest(
            message="Resume workflow from checkpoint", phase=5, review_only=True,
            conversation_id="recovery-thread",
        ), PRINCIPAL))
    assert error.value.status_code == 422
    workflow.assert_not_called()


def test_a_resume_passes_the_chosen_package_to_the_workflow(monkeypatch):
    from unittest.mock import AsyncMock
    workflow = AsyncMock(return_value=(
        [], [], "Held.", "recovery-thread", "resumed", False, "pkg_kyoto"))
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    monkeypatch.setattr(
        "backend.routers.chat._load_workflow_memory_facts", AsyncMock(return_value=[])
    )
    response = asyncio.run(chat(ChatRequest(
        message="Resume workflow from the saved step", phase=5, resume=True,
        conversation_id="recovery-thread", selected_package_id="pkg_kyoto",
    ), PRINCIPAL))
    assert workflow.call_args.kwargs["selected_package_id"] == "pkg_kyoto"
    assert workflow.call_args.kwargs["resume"] is True
    assert response.workflow_plan_package_id == "pkg_kyoto"


def test_a_package_choice_on_a_fresh_request_is_refused(monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import AsyncMock
    workflow = AsyncMock()
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", workflow)
    with pytest.raises(HTTPException) as error:
        asyncio.run(chat(ChatRequest(
            message="Rework my trip and check availability", phase=5,
            conversation_id="recovery-thread", selected_package_id="pkg_kyoto",
        ), PRINCIPAL))
    assert error.value.status_code == 422
    workflow.assert_not_called()


def test_disruption_replan_bridges_to_workflow() -> None:
    query = (
        "My JFK-to-Tokyo flight was cancelled. Rework the trip, then check "
        "duration availability for the best three options."
    )

    assert _needs_saved_step_workflow(query)
    assert _workflow_handoff_message("Tokyo") == (
        "I can plan this for Tokyo, but it needs two dependent steps: rework the "
        "itinerary, then check duration availability for the best three options. "
        "Switch to Workflow so each step is explicit, saved and resumable."
    )
    assert "your trip" in _workflow_handoff_message(None)


def test_kyoto_extension_still_bridges_to_workflow() -> None:
    query = (
        "Plan the Kyoto extension: find matching packages, then verify "
        "available duration options."
    )

    assert _needs_saved_step_workflow(query)


def test_simple_availability_query_does_not_bridge_to_the_workflow() -> None:
    assert not _needs_saved_step_workflow("What dates are available for Tokyo?")


@pytest.mark.parametrize("message", [
    "Recall my October Tokyo plan and use my saved preferences to recommend the next step.",
    "What durations are available for Tokyo Culture & Cuisine?",
    "My flight was cancelled. Rework the trip, then check duration availability.",
])
def test_phase4_memory_off_stops_before_recall_or_writeback(monkeypatch, message) -> None:
    called = False

    async def unexpected_production_search(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("production_search must not run while memory is disabled")

    monkeypatch.setattr(
        "backend.routers.chat.production_search",
        unexpected_production_search,
    )
    response = asyncio.run(
        chat(
            ChatRequest(
                phase=4,
                customer_id="trv_meridian_demo",
                memory_enabled=False,
                message=message,
            ),
            PRINCIPAL,
        )
    )

    assert not called
    assert response.products is None
    assert response.memory_facts is None
    assert "Traveler context is off" in response.message
    assert "Nothing was read from or written to memory" in response.message
    assert any(
        activity.title == "Traveler memory disabled for this run"
        for activity in response.activities
    )


@pytest.mark.parametrize("message", [
    "Recall my Tokyo plan and recommend the next step.",
    "What durations are available for Tokyo Culture & Cuisine?",
])
def test_phase4_returns_managed_runtime_decision_without_local_rewrite(
    monkeypatch, message,
) -> None:
    runtime_message = "Managed Runtime selected Tokyo Culture using Jordan's saved context."

    async def fake_production_search(*args, **kwargs):
        return (
            [
                Product(
                    product_id="CTY-002",
                    name="Tokyo Culture & Cuisine",
                    brand="Meridian Partner",
                    price=2499.0,
                    description="Tokyo culture trip",
                    image_url="",
                    category="City Breaks",
                    similarity=0.71,
                )
            ],
            [],
            runtime_message,
            "conv-runtime",
            [],
        )

    monkeypatch.setattr(
        "backend.routers.chat.production_search",
        fake_production_search,
    )

    response = asyncio.run(
        chat(
            ChatRequest(
                phase=4,
                customer_id="trv_meridian_demo",
                message=message,
            ),
            PRINCIPAL,
        )
    )

    assert response.message == runtime_message
    assert response.conversation_id == "conv-runtime"


def test_workflow_receipt_is_not_rewritten_by_a_prose_model(monkeypatch):
    from unittest.mock import AsyncMock
    saved = "Aurora recorded courtesy hold hold-one. Flight seats have not been reserved."
    monkeypatch.setattr("backend.routers.chat.run_workflow_turn", AsyncMock(
        return_value=([], [], saved, "saved-thread", "resumed", True, None)))
    monkeypatch.setattr(
        "backend.routers.chat._load_workflow_memory_facts", AsyncMock(return_value=[])
    )
    response = asyncio.run(chat(ChatRequest(phase=5, message="Resume workflow from checkpoint",
                                             conversation_id="saved-thread"), PRINCIPAL))
    assert response.message == saved
