"""Translate Phase 5 commands, saved progress and recovery errors for the chat API."""

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from fastapi import HTTPException, status

from backend.activity import ActivityEntry, Product, TraceTelemetry, create_activity
from backend.agentcore.errors import CallerCredentialError
from backend.agents.phase_05_workflow.governed_hold import HoldOutcomeUnknown
from backend.authorization import TravelerAuthorizationError
from backend.logging_config import log_activity_entry, log_error
from backend.routers.chat_models import ChatRequest, ChatResponse, MemoryFact
from backend.routers.chat_suggestions import generate_follow_ups, is_workflow_resume_query
from backend.token_expiry import credential_error
from backend.trace_names import WORKFLOW_CODE

logger = logging.getLogger(__name__)
WorkflowResult = tuple[list[Product], list[ActivityEntry], str, str, str, bool, str | None]
LoadPreferences = Callable[[str], Awaitable[list[MemoryFact]]]


def _refuse_unusable_workflow_request(request: ChatRequest, resume: bool) -> None:
    """A review starts a plan and a package choice answers one; neither fits the other's turn."""
    if request.review_only and resume:
        raise HTTPException(
            status_code=422,
            detail=(
                "A review starts a new plan. Read the saved recovery before choosing to resume it."
            ),
        )
    if request.selected_package_id and not resume:
        raise HTTPException(
            status_code=422, detail="A package is chosen when resuming a reviewed recovery."
        )
    if request.intent and resume:
        raise HTTPException(
            status_code=422,
            detail="A recovery is declared when it starts; a resume continues the saved one.",
        )


def _hold_note(error: BaseException) -> str:
    """What the Runtime reported about the hold when the run failed, in plain words."""
    from backend.agentcore.workflow_runtime import hold_release_sentence

    return hold_release_sentence(error)


async def run_workflow_turn(
    query: str,
    traveler_id: str,
    conversation_id: Optional[str] = None,
    *,
    resume: bool = False,
    travelers_count: int = 1,
    review_only: bool = False,
    recovery: bool = False,
    selected_package_id: Optional[str] = None,
) -> WorkflowResult:
    """Run the governed workflow and preserve its saved response and plan selection."""
    from backend.agentcore.errors import AgentCoreNotConfiguredError
    from backend.agentcore.workflow_runtime import WorkflowCallerTokenError, get_workflow_runtime
    from backend.agents.phase_05_workflow.runner import (
        WorkflowCommand,
        WorkflowConflictError,
        WorkflowRequestError,
    )
    from backend.agents.phase_05_workflow.state import WorkflowAuthorizationError
    from backend.db.journey_store import ExecutionLeaseLostError

    command = WorkflowCommand(
        query=query,
        traveler_id=traveler_id,
        thread_id=conversation_id or f"phase5-{uuid.uuid4().hex[:12]}",
        resume=resume,
        travelers_count=travelers_count,
        review_only=review_only,
        recovery=recovery,
        selected_package_id=selected_package_id,
    )
    try:
        final_state = await get_workflow_runtime().run(command)
    except CallerCredentialError as exc:
        raise credential_error(exc) from exc
    except AgentCoreNotConfiguredError as exc:
        raise HTTPException(
            status_code=503,
            detail=("The workflow Runtime is not configured: set AGENTCORE_WORKFLOW_RUNTIME_ARN "
                    "or deploy MeridianWorkflow."),
        ) from exc
    except WorkflowAuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except WorkflowRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkflowCallerTokenError as exc:
        logger.error("workflow Runtime had no caller token to forward: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=("The workflow Runtime did not pass your sign-in on to the Gateway. "
                    "Your session is fine; this is a server fault. Try again, and report it "
                    "if it repeats."),
        ) from exc
    except (WorkflowConflictError, ExecutionLeaseLostError) as exc:
        detail = " ".join(part for part in (str(exc), _hold_note(exc)) if part)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc

    return _workflow_result(final_state)


def _workflow_result(final_state: dict) -> WorkflowResult:
    raw_activities = final_state.get("activities", []) or []
    activities = [_dict_to_activity_entry(a) for a in raw_activities]
    for act in activities:
        log_activity_entry(act)
    packages = [
        package
        if isinstance(package, Product)
        else Product(**package)
        for package in (final_state.get("packages", []) or [])
    ]
    response = final_state.get("response") or "Workflow finished."
    conv_id = final_state.get("conversation_id") or ""
    workflow_status = final_state.get("workflow_status") or "complete"
    resumed_after_restart = bool(
        final_state.get("resumed_after_restart", False)
    )
    return (
        packages,
        activities,
        response,
        conv_id,
        workflow_status,
        resumed_after_restart,
        final_state.get("plan_package_id") or None,
    )


def _dict_to_activity_entry(activity: Any) -> ActivityEntry:
    if isinstance(activity, ActivityEntry):
        return activity
    if hasattr(activity, "model_dump"):
        activity = activity.model_dump()
    if not isinstance(activity, dict):
        return ActivityEntry(
            id=str(uuid.uuid4()),
            timestamp=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            activity_type="reasoning",
            title=str(activity),
        )
    activity = activity.copy()
    telemetry = activity.pop("telemetry", None)
    activity.setdefault("id", str(uuid.uuid4()))
    activity.setdefault("timestamp", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    activity.setdefault("activity_type", "reasoning")
    activity.setdefault("title", "(unnamed)")
    return ActivityEntry(
        **activity,
        telemetry=TraceTelemetry(**telemetry) if telemetry else None,
    )


async def _review_facts(
    traveler_id: str, activities: list[ActivityEntry], load: LoadPreferences,
) -> list[MemoryFact]:
    """A profile outage must not conceal a completed workflow."""
    try:
        facts = await load(traveler_id)
        if facts:
            activities.append(create_activity(
                activity_type="search", title="Aurora recall: recovery context",
                details="Saved traveler preferences read under RLS for review alongside "
                        "the recorded recovery",
                agent_name=WORKFLOW_CODE, agent_file="backend/memory/store.py",
            ))
        return facts
    except Exception as exc:
        log_error("workflow_memory_fetch", error=type(exc).__name__)
        return []


def _workflow_options(request: ChatRequest) -> dict:
    resume = request.resume or is_workflow_resume_query(request.message)
    _refuse_unusable_workflow_request(request, resume)
    options: dict[str, Any] = {
        "conversation_id": request.conversation_id,
        "travelers_count": request.travelers_count,
        "resume": resume,
    }
    if request.review_only:
        options["review_only"] = True
    if request.intent == "recovery":
        options["recovery"] = True
    if request.selected_package_id:
        options["selected_package_id"] = request.selected_package_id
    return options


async def workflow_reply(
    request: ChatRequest,
    execute: Callable[..., Awaitable[WorkflowResult]],
    load_preferences: LoadPreferences,
) -> ChatResponse:
    """A paused run offers one continuation. A finished run can show traveler context."""
    assert request.customer_id
    try:
        products, activities, message, thread, state, restarted, plan = await execute(
            request.message, traveler_id=request.customer_id, **_workflow_options(request),
        )
        if state == "paused":
            facts = []
            follow_ups = ["Resume workflow from the saved step"]
        else:
            facts = await _review_facts(request.customer_id, activities, load_preferences)
            follow_ups = generate_follow_ups(request.message, products, request.phase)
        return ChatResponse(
            message=message, products=products or None, activities=activities,
            follow_ups=follow_ups,
            conversation_id=thread, memory_facts=facts or None, workflow_status=state,
            workflow_resumed_after_restart=restarted, workflow_plan_package_id=plan,
        )
    except HTTPException:
        # Preserve authorization/conflict HTTP status from the workflow.
        raise
    except HoldOutcomeUnknown as e:
        log_error("run_workflow_turn", error=str(e))
        raise HTTPException(
            status_code=503,
            detail=" ".join(part for part in (
                f"{e} Re-read the saved journey before retrying.",
                _hold_note(e),
            ) if part),
        ) from e
    except TravelerAuthorizationError as e:
        log_error("workflow_authorization", error=str(e))
        raise HTTPException(status_code=403, detail=str(e)) from e
    except Exception as e:
        # Keep the stack in the log; show the user a stable reference,
        # not a Python exception string.
        error_ref = uuid.uuid4().hex[:8]
        logger.exception(
            "run_workflow_turn failed (ref=%s)", error_ref
        )
        log_error("run_workflow_turn", error=str(e), ref=error_ref)
        raise HTTPException(
            status_code=503,
            detail=" ".join(part for part in (
                "Recovery was interrupted. Re-read the saved journey before retrying. "
                f"Reference {error_ref}.",
                _hold_note(e),
            ) if part),
        ) from e
