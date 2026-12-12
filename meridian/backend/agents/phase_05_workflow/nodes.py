"""The Phase 5 workflow's seven steps.

Each step takes the folded workflow state and returns the keys it changes,
including the span list with its own spans appended. ``graph.Step`` turns
that output into the delta Strands persists.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from backend.agentcore.caller_claims import CallerClaimsError
from backend.agentcore.caller_credential import current_caller_token
from backend.agentcore.errors import (
    AgentCoreNotConfiguredError,
    CallerCredentialError,
    CallerTokenExpired,
    CallerTokenMissing,
)
from backend.agents.budget import budget_ceiling_from_facts
from backend.agents.phase_05_workflow.governed_hold import (
    HOLD_TOOL,
    LEASE_LOST_ERRORS,
    REFUSED_BY_IDENTITY,
    REFUSED_BY_POLICY,
    GovernedHold,
    NO_RELEASE_RECEIPT,
    UNREADABLE_RESULT,
    HoldOutcomeUnknown,
    hold_arguments,
    place_governed_hold,
    release_arguments,
    release_governed_hold,
)
from backend.agents.phase_05_workflow.governed_tools import (
    GatewayToolError,
    invoke_gateway_tool,
    recording,
)
from backend.agents.phase_05_workflow.hold_intent import prepare_hold_intent
from backend.agents.phase_05_workflow.hold_status import effective_hold_status
from backend.agents.phase_05_workflow.packages import package_to_dict
from backend.agents.phase_05_workflow.routing import classify_intent
from backend.agents.phase_05_workflow.state import (
    HOLD_MINUTES,
    SNAPSHOT_STORE,
    activity,
    coerce_activity,
    hold_key,
    utc_now,
)
from backend.db.journey_store import ExecutionLeaseLostError, ScopedDb, ensure_journey
from backend.search_utils import numbered_sql
from backend.trace_names import AVAILABILITY_CODE

logger = logging.getLogger(__name__)

RELEASE_LEASE_LOST = "hold left in place: another worker owns this run"
RELEASE_NOT_SENT = "hold not released: the release call was not sent"
RELEASE_NO_REQUEST = "hold not released: the saved state has no hold request id"
RELEASE_NO_JOURNEY = "hold not released: the saved state has no journey id"
RELEASE_UNCONFIRMED = "hold release unconfirmed: the release call failed"

StepFn = Callable[..., Awaitable[Any]]
GatewayCall = Callable[[str, Dict[str, Any]], Dict[str, Any]]
BOOKING_STATUS_SQL = (
    "SELECT status, (hold_expires_at <= clock_timestamp()) AS lapsed "
    "FROM bookings WHERE booking_id = %s"
)
# The holds Lambda takes this lock for its whole transaction, so a read that takes it first
# waits for any hold still in flight on the journey, then sees it committed or gone.
JOURNEY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"
COMMITTED_HOLD_SQL = """
SELECT hr.booking_id, hr.fingerprint, b.status,
       b.hold_expires_at::TEXT AS expires_at,
       b.created_at::TIMESTAMPTZ::TEXT AS created_at,
       statement_timestamp()::TEXT AS observed_at,
       (b.hold_expires_at <= statement_timestamp()) AS lapsed
  FROM hold_requests hr JOIN bookings b ON b.booking_id = hr.booking_id
 WHERE hr.journey_id = %s AND hr.hold_request_id = %s
"""


# A 401 or 429 arrives before any tool runs, so no hold exists. Other codes may follow a run.
CLEAR_REJECTION_CODES = frozenset({"unauthorized", "throttled"})
UNSENT_ERRORS = (CallerCredentialError, CallerClaimsError, AgentCoreNotConfiguredError)
UNKNOWN_ANSWERS = (UNREADABLE_RESULT, NO_RELEASE_RECEIPT)


def hold_has_lapsed(expires_at: Any, now: datetime) -> bool:
    """True when the hold's expiry is at or before ``now``; an unreadable expiry has not lapsed."""
    try:
        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= now


def _unreleased_note(error: Optional[str]) -> str:
    """A fixed phrase for a release answer that did not confirm a release."""
    if error in UNKNOWN_ANSWERS:
        return f"hold release unconfirmed: {error}"
    return f"hold not released: {error}"


class WorkflowNodes:
    """The graph's steps and the hold's helpers.

    Every step takes ``(state, config=None)`` and returns the keys it changes,
    including the span list with its own spans appended. ``config["configurable"]``
    carries ``thread_id``, ``execution_id`` and ``traveler_confirmed``.

    Args:
        search_fn: Hybrid trip search, ``(query, limit=5) -> (packages, spans)``.
        availability_fn: Duration availability,
            ``(query, package_id=None) -> (packages, spans, message)``.
        memory_recall_fn: Saved-context recall for the memory branch, or None to skip it.
        gateway_call: The Gateway ``tools/call`` transport. Defaults to the configured gateway.
    """

    def __init__(
        self,
        search_fn: StepFn,
        availability_fn: StepFn,
        memory_recall_fn: Optional[StepFn] = None,
        *,
        gateway_call: Optional[GatewayCall] = None,
    ) -> None:
        self.search_fn = search_fn
        self.availability_fn = availability_fn
        self.memory_recall_fn = memory_recall_fn
        self._gateway_call = recording(gateway_call or self._configured_gateway)
        self.release_note: Optional[str] = None

    @staticmethod
    def _configured_gateway(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return invoke_gateway_tool(name, arguments, caller_token=current_caller_token() or "")

    @staticmethod
    def _snapshot_activity(node: str) -> Dict[str, Any]:
        """Announce the snapshot Strands appends after this node.

        The write runs after the node returns, so this span cannot time it; the
        runner attaches the measured write time. The title prefix is the contract
        the runner and the showcase parse.
        """
        return activity(
            "tool_call",
            "Snapshot saved: AuroraSnapshotStorage.write",
            details=f"Workflow snapshot appended after the {node} node",
            sql_query=(
                "WITH fence AS (\n"
                "  SELECT execution_id FROM journey_executions\n"
                "   WHERE execution_id = $1 AND thread_id = $2\n"
                "     AND status = 'running' AND lease_expires_at > clock_timestamp()\n"
                "     FOR SHARE)\n"
                "INSERT INTO workflow_snapshots\n"
                "  (storage_key, session_id, traveler_id,\n"
                "   execution_id, worker_id, snapshot)\n"
                "SELECT $3, $2, $4, fence.execution_id, $5, $6::jsonb FROM fence;"
            ),
            telemetry={
                "category": "memory_short",
                "component": "Aurora workflow_snapshots",
                "status": "ok",
                "fields": [
                    {"label": "snapshot_store", "value": SNAPSHOT_STORE},
                    {"label": "snapshot_durable", "value": "true"},
                    {"label": "snapshot_table", "value": "workflow_snapshots"},
                    {"label": "durability", "value": SNAPSHOT_STORE},
                ],
            },
        )

    async def classify(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Entry node: classify the query into an intent that drives routing.

        A request that carries the typed ``recovery`` input always takes the plan route, so
        the hold path never depends on its wording. Writes `intent` into state; the
        conditional edge out of this node reads it to fan out to search / availability /
        memory_recall (or the 'plan' path, which enters at search and chains into
        availability).
        """
        start = utc_now()
        recovery = bool(state.get("recovery"))
        intent = "plan" if recovery else classify_intent(state["query"])
        elapsed = int((utc_now() - start).total_seconds() * 1000)
        activities = list(state.get("activities", []))
        activities.append(
            activity(
                "reasoning",
                f"Workflow node: classify → {intent}",
                details=f"intent={intent}",
                execution_time_ms=elapsed,
                telemetry={
                    "category": "orchestration",
                    "component": "Strands Graph",
                    "status": "ok",
                    "fields": [
                        {"label": "node", "value": "classify"},
                        {"label": "intent", "value": intent},
                        {"label": "recovery", "value": str(recovery).lower()},
                        {"label": "snapshot_store", "value": SNAPSHOT_STORE},
                    ],
                },
            )
        )
        activities.append(self._snapshot_activity("classify"))
        return {"intent": intent, "activities": activities}

    async def search(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Worker node: run trip discovery through the Gateway's ``hybrid_trip_search``.

        Saves a snapshot to Aurora after returning. On the 'plan' path this is
        step 1 of 2 — the conditional edge then routes to the availability node.
        """
        start = utc_now()
        raw_packages, search_activities = await self.search_fn(
            state["query"],
            limit=5,
        )
        packages = [package_to_dict(package) for package in raw_packages]
        elapsed = int((utc_now() - start).total_seconds() * 1000)
        activities = list(state.get("activities", []))
        activities.append(
            activity(
                "delegation",
                "Workflow node: search",
                details=f"{len(packages)} packages",
                execution_time_ms=elapsed,
                telemetry={
                    "category": "orchestration",
                    "component": "Strands Graph → AgentCore Gateway: hybrid_trip_search",
                    "status": "ok",
                    "fields": [
                        {"label": "node", "value": "search"},
                        {"label": "packages", "value": str(len(packages))},
                    ],
                },
            )
        )
        for sa in search_activities:
            activities.append(coerce_activity(sa))
        activities.append(self._snapshot_activity("search"))
        return {"packages": packages, "activities": activities}

    async def availability(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Worker node: check duration inventory (delegates to Package fn).

        On the 'plan' path this runs AFTER search (step 2 of 2) and layers
        availability onto the prior trip results; for a standalone 'availability'
        intent it surfaces the availability rows directly. Saves a snapshot after return.
        """
        start = utc_now()
        is_plan = state.get("intent") == "plan"
        prior = [
            package_to_dict(package)
            for package in (state.get("packages", []) or [])
        ]

        if is_plan:
            targets = [
                package
                for package in prior[:3]
                if package.get("product_id") or package.get("package_id")
            ]

            async def check_target(
                package: Dict[str, Any],
            ) -> tuple[List[Any], List[Any], str]:
                package_id = str(
                    package.get("product_id")
                    or package.get("package_id")
                    or ""
                )
                return await self.availability_fn(
                    state["query"],
                    package_id=package_id,
                )

            target_results = (
                await asyncio.gather(
                    *(check_target(package) for package in targets)
                )
                if targets
                else []
            )
            availability_by_id: Dict[str, Dict[str, Any]] = {}
            sub_activities: List[Any] = []
            for avail_packages, target_activities, _msg in target_results:
                sub_activities.extend(target_activities)
                for package in avail_packages:
                    normalized = package_to_dict(package)
                    package_id = str(
                        normalized.get("product_id")
                        or normalized.get("package_id")
                        or ""
                    )
                    if package_id:
                        availability_by_id[package_id] = normalized

            packages = self._merge_availability(prior, availability_by_id)
            availability_checks = len(target_results)
            availability_rows = len(availability_by_id)
        else:
            raw_available, sub_activities, _msg = await self.availability_fn(
                state["query"]
            )
            packages = [
                package_to_dict(package) for package in raw_available
            ]
            availability_checks = 1 if packages else 0
            availability_rows = len(packages)

        elapsed = int((utc_now() - start).total_seconds() * 1000)
        activities = list(state.get("activities", []))
        activities.append(
            self._availability_span(
                fan_out=is_plan and bool(prior),
                is_plan=is_plan,
                checks=availability_checks,
                rows=availability_rows,
                elapsed=elapsed,
            )
        )
        for sa in sub_activities:
            activities.append(coerce_activity(sa))
        activities.append(self._snapshot_activity("availability"))
        return {
            "packages": packages,
            "activities": activities,
            "availability_checks": availability_checks,
        }

    @staticmethod
    def _merge_availability(
        prior: List[Dict[str, Any]], availability_by_id: Dict[str, Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        packages: List[Dict[str, Any]] = []
        for package in prior:
            package_id = str(
                package.get("product_id")
                or package.get("package_id")
                or ""
            )
            availability = availability_by_id.get(package_id) or {}
            packages.append(
                {
                    **package,
                    "available_sizes": availability.get("available_sizes") or [],
                    "availability": availability.get("availability") or {},
                }
            )
        return packages

    @staticmethod
    def _availability_span(
        *, fan_out: bool, is_plan: bool, checks: int, rows: int, elapsed: int
    ) -> Dict[str, Any]:
        return activity(
            "delegation",
            (
                "Workflow node: availability fan-out"
                if fan_out
                else "Workflow node: availability"
            ),
            details=(
                f"Checked duration inventory for {checks} "
                "top-ranked trips in parallel"
                if fan_out
                else f"{rows} availability rows"
            ),
            execution_time_ms=elapsed,
            telemetry={
                "category": "orchestration",
                "component": (
                    f"Strands Graph → {AVAILABILITY_CODE} fan-out"
                    if fan_out
                    else f"Strands Graph → {AVAILABILITY_CODE}"
                ),
                "status": "ok",
                "fields": [
                    {"label": "node", "value": "availability"},
                    {
                        "label": "checks",
                        "value": str(checks),
                    },
                    {"label": "rows", "value": str(rows)},
                    {"label": "step", "value": "2 of 2" if is_plan else "1 of 1"},
                ],
            },
        )

    async def prepare_hold(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Prepare the stable hold intent the hold step will run.

        Args:
            state: The folded workflow state, with ``packages`` and traveler facts.
            config: Unused; present for the shared step contract.

        Returns:
            The prepared ``hold_intent`` keys and the span list with this step's
            span appended.
        """
        prepared = prepare_hold_intent(state)
        activities = list(state.get("activities", []))
        activities.append(activity(
            "reasoning", "Workflow node: prepare_hold",
            details=self._prepared_details(state, prepared),
            telemetry={
                "category": "orchestration", "component": "Strands Graph", "status": "ok",
                "fields": [{"label": "node", "value": "prepare_hold"}],
            },
        ))
        activities.append(self._snapshot_activity("prepare_hold"))
        return {**prepared, "activities": activities}

    @staticmethod
    def _prepared_details(state: Dict[str, Any], prepared: Dict[str, Any]) -> str:
        intent = prepared.get("hold_intent")
        if not intent:
            return prepared.get("hold_unavailable") or (
                "No eligible package; no hold intent prepared."
            )
        chosen = state.get("selected_package")
        source = "the traveler's choice" if chosen else "the top-ranked option"
        return (
            f"Stable hold intent prepared for {intent['package_id']} ({intent['duration']}), "
            f"{source}, {intent['quantity']} traveler(s); the graph saves it before the hold node."
        )

    async def hold(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Worker node: place a courtesy hold on the top-ranked option through the gateway.

        This is what makes the durability claim concrete. The previous nodes
        save *workflow position*; this one commits a row with real
        consequences: inventory is decremented and the hold carries a TTL. A
        worker can die between here and ``synthesize`` and the hold is still
        there on resume, with time remaining, because it lives in Aurora rather
        than in the process.

        The write goes through AgentCore Gateway, so the Cedar policy that
        governs the Phase 4 agent decides this hold too, and the ``MeridianHolds``
        Lambda runs ``create_courtesy_hold`` under its own traveler grant. The
        worker verifies its lease here and passes its execution id so the Lambda
        verifies it again inside the write transaction. Before the call, the step
        reads Aurora for a booking its saved request already placed: a replacement
        worker reports that booking with its original expiry instead of asking the
        policy again, which may now refuse the same call after a budget change.
        """
        start = utc_now()
        activities = list(state.get("activities", []))
        traveler_id = state.get("traveler_id") or ""

        # Terms come from the saved intent, so the hold that runs is the hold that was
        # fingerprinted. Preparing one here keeps a direct call to this node working.
        prepared = {} if state.get("hold_intent") else prepare_hold_intent(state)
        intent = state.get("hold_intent") or prepared.get("hold_intent")
        if not intent or not traveler_id:
            reason = state.get("hold_unavailable") or prepared.get("hold_unavailable")
            activities.append(
                activity(
                    "reasoning",
                    "Workflow node: hold skipped",
                    details=reason or "No ranked option to hold for this traveler.",
                )
            )
            activities.append(self._snapshot_activity("hold"))
            return {"activities": activities}

        terms = self._hold_terms(state, intent)
        quantity = terms["quantity"]
        thread_id = str(state.get("conversation_id") or "")
        configurable = (config or {}).get("configurable", {})
        execution_id = configurable.get("execution_id")
        traveler_confirmed = bool(configurable.get("traveler_confirmed"))

        journey_id, ceiling = await self._prepare_governed_hold(
            traveler_id, thread_id, execution_id, quantity, state
        )
        # A retry may follow an attempt that committed and lost its reply. Read Aurora first:
        # the policy can refuse the same call now, after a budget change, so a refusal of the
        # retry would say nothing about the hold the first attempt placed.
        committed = await self._committed_hold(traveler_id, thread_id, journey_id, intent)
        if committed:
            receipt = self._committed_receipt(committed, journey_id)
            activities.append(self._reconciled_span(terms, receipt))
            activities.append(self._snapshot_activity("hold"))
            return self._held_state(activities, terms, receipt)
        arguments = hold_arguments(
            terms,
            traveler_id=traveler_id,
            journey_ref=thread_id,
            budget_ceiling_cents=ceiling,
            hold_minutes=HOLD_MINUTES,
            execution_id=execution_id,
            traveler_confirmed=traveler_confirmed,
        )
        outcome = await self._place_hold(arguments, journey_id)

        if not outcome.placed:
            reason = self._refusal_reason(outcome)
            logger.warning("courtesy hold not placed: %s", reason)
            activities.append(
                self._hold_not_placed(reason, refused_by=outcome.refused_by, raw=outcome.error)
            )
            activities.append(self._snapshot_activity("hold"))
            return {"activities": activities}

        receipt = self._receipt(outcome)
        elapsed = int((utc_now() - start).total_seconds() * 1000)
        activities.append(self._hold_span(outcome, terms, receipt, elapsed))
        activities.append(self._snapshot_activity("hold"))
        return self._held_state(activities, terms, receipt)

    @staticmethod
    def _held_state(
        activities: List[Dict[str, Any]], terms: Dict[str, Any], receipt: Dict[str, Any]
    ) -> Dict[str, Any]:
        """The state keys a hold step saves once a hold exists for its request."""
        return {
            "activities": activities,
            "journey_id": receipt["journey_id"],
            "hold_id": receipt["hold_id"],
            "hold_expires_at": receipt["expires_at"],
            "hold_created_at": receipt["created_at"],
            "hold_observed_at": receipt["observed_at"],
            "hold_status": receipt["status"],
            "hold_package": terms["package_id"],
            # Part of the idempotency key, so compensation can recompute it.
            "hold_duration": terms["duration"],
            "hold_seats_remaining": receipt["seats_remaining"],
        }

    @staticmethod
    def _committed_receipt(committed: Dict[str, Any], journey_id: str) -> Dict[str, Any]:
        """A receipt from the booking Aurora holds for the request, reported as the Lambda would."""
        status = effective_hold_status(
            str(committed["status"]), lapsed=bool(committed.get("lapsed"))
        )
        return {
            "hold_id": str(committed["booking_id"]),
            "journey_id": journey_id,
            "replayed": True,
            "seats_remaining": None,
            "expires_at": str(committed["expires_at"]),
            "created_at": str(committed["created_at"]),
            "observed_at": str(committed["observed_at"]),
            "status": status,
        }

    @staticmethod
    def _reconciled_span(terms: Dict[str, Any], receipt: Dict[str, Any]) -> Dict[str, Any]:
        """The hold step found the hold its request already placed; nothing new was reserved."""
        return activity(
            "database",
            "Workflow node: hold",
            details=(
                f"Found the hold this request already placed: {receipt['hold_id']} on "
                f"{terms['package_id']} ({terms['duration']}), {receipt['status']}, expires "
                f"{receipt['expires_at']}. Nothing new was reserved."
            ),
            sql_query=numbered_sql(COMMITTED_HOLD_SQL),
            telemetry={
                "category": "database",
                "component": "Aurora hold_requests",
                "status": "ok",
                "fields": [
                    {"label": "hold_id", "value": receipt["hold_id"], "mono": True},
                    {"label": "hold_request_id", "value": terms["hold_request_id"], "mono": True},
                    {"label": "journey_id", "value": receipt["journey_id"], "mono": True},
                    {"label": "replayed", "value": "yes"},
                    {"label": "reconciled_from", "value": "Aurora hold_requests"},
                    {"label": "package", "value": terms["package_id"]},
                    {"label": "duration", "value": terms["duration"]},
                    {"label": "seats_held", "value": str(terms["quantity"])},
                    {"label": "expires_at", "value": receipt["expires_at"]},
                    {"label": "hold_created_at", "value": receipt["created_at"]},
                    {"label": "hold_observed_at", "value": receipt["observed_at"]},
                    {"label": "hold_status", "value": receipt["status"]},
                ],
            },
        )

    @staticmethod
    def _receipt(outcome: GovernedHold) -> Dict[str, Any]:
        """Project only the validated receipt. A missing value cannot be inferred."""
        hold = outcome.hold
        if hold is None:
            raise HoldOutcomeUnknown("The Gateway returned no hold receipt.")
        return {
            "hold_id": hold["bookingId"],
            "journey_id": hold["journeyId"],
            "replayed": hold["replayed"],
            # A replay returns the existing booking without re-counting inventory,
            # so its seat columns are null by design.
            "seats_remaining": hold.get("seatsRemaining"),
            "expires_at": hold["expiresAt"],
            "created_at": hold["createdAt"],
            "observed_at": hold["observedAt"],
            "status": hold["status"],
        }

    @staticmethod
    def _hold_span(
        outcome: GovernedHold, terms: Dict[str, Any], receipt: Dict[str, Any], elapsed: int
    ) -> Dict[str, Any]:
        """Build the span for a placed or replayed hold from the Gateway receipt."""
        package_id = terms["package_id"]
        duration = terms["duration"]
        quantity = terms["quantity"]
        hold_request_id = terms["hold_request_id"]
        hold_id = receipt["hold_id"]
        journey_id = receipt["journey_id"]
        replayed = receipt["replayed"]
        remaining = receipt["seats_remaining"]
        expires_at = receipt["expires_at"]
        created_at = receipt["created_at"]
        observed_at = receipt["observed_at"]
        hold_status = receipt["status"]
        governance = outcome.governance or {}
        return activity(
            "database",
            "Workflow node: hold",
            details=(
                (
                    f"Replayed the hold already placed for this request on "
                    f"{package_id} ({duration})"
                )
                if replayed
                else (
                    f"Held {quantity} x {duration} on {package_id} until "
                    f"{expires_at}, {remaining} package spots left"
                )
            ),
            sql_query=(
                "-- AgentCore Gateway tools/call " + HOLD_TOOL + "\n"
                "-- Cedar: meridian_hold_governance (ENFORCE) decides on the arguments\n"
                "-- MeridianHolds Lambda: traveler grant, RLS scope, SET LOCAL ROLE meridian_app,\n"
                "--   lease check for this execution, then\n"
                "SELECT booking_id, status, replayed,\n"
                "       seats_available, seats_reserved, seats_remaining\n"
                "FROM create_courtesy_hold($1 .. $11);\n"
                "-- request identity claimed first, then advisory lock and\n"
                "-- capacity check, inside the RLS scope"
            ),
            execution_time_ms=elapsed,
            telemetry={
                "category": "gateway",
                "component": "AgentCore Gateway, MeridianHolds Lambda, Aurora",
                "status": "ok",
                "fields": [
                    {"label": "gateway_tool", "value": HOLD_TOOL, "mono": True},
                    {"label": "cedar_decision", "value": "allow"},
                    {"label": "policy_evidence",
                     "value": "Application inference from target response"},
                    {"label": "action_audit_id",
                     "value": str(governance.get("action_audit_id") or "")},
                    {"label": "gateway_request_id",
                     "value": str(governance.get("gateway_request_id") or "")},
                    {"label": "configured_policy",
                     "value": "meridian_hold_governance", "mono": True},
                    {"label": "policy_mode", "value": "ENFORCE"},
                    {
                        "label": "workload",
                        "value": str(governance.get("subject") or ""),
                        "mono": True,
                    },
                    {"label": "traveler_grant", "value": str(governance.get("decision") or "")},
                    {"label": "hold_id", "value": hold_id, "mono": True},
                    {
                        "label": "hold_request_id",
                        "value": hold_request_id,
                        "mono": True,
                    },
                    {"label": "journey_id", "value": journey_id, "mono": True},
                    {"label": "replayed", "value": "yes" if replayed else "no"},
                    {"label": "package", "value": package_id},
                    {"label": "duration", "value": duration},
                    {"label": "seats_held", "value": str(quantity)},
                    {
                        "label": "seats_remaining",
                        "value": str(remaining) if remaining is not None else "",
                    },
                    {"label": "expires_at", "value": expires_at},
                    {"label": "hold_created_at", "value": created_at},
                    {"label": "hold_observed_at", "value": observed_at},
                    {"label": "hold_status", "value": hold_status},
                ],
            },
        )

    @staticmethod
    def _refusal_reason(outcome: GovernedHold) -> str:
        """Why the Gateway returned no hold, attributed to what actually refused it."""
        if outcome.refused_by == REFUSED_BY_POLICY:
            return "Cedar policy refused the hold"
        if outcome.refused_by == REFUSED_BY_IDENTITY:
            return "the Gateway's identity check refused the call, so nothing reached the target"
        if outcome.error == "insufficient_inventory":
            return "inventory changed"
        if outcome.error == "hold_failed":
            return "the hold failed and was rolled back, so nothing was held"
        return outcome.error or "the gateway returned no hold"

    @staticmethod
    def _hold_terms(state: Dict[str, Any], intent: Dict[str, Any]) -> Dict[str, Any]:
        package_id = str(intent["package_id"])
        duration = str(intent["duration"])
        # New business intents own a booking ID. Older snapshots retain the original
        # thread/package key so their replay still finds the same row.
        hold_id = str(intent.get("booking_id") or hold_key(
            state.get("conversation_id") or "", package_id, duration
        ))
        return {
            "package_id": package_id,
            "duration": duration,
            "quantity": int(intent.get("quantity") or state.get("travelers_count") or 1),
            "unit_price": float(intent.get("unit_price") or 0),
            "hold_request_id": str(intent.get("hold_request_id") or hold_id),
            "booking_id": hold_id,
        }

    async def _place_hold(self, arguments: Dict[str, Any], journey_id: str) -> GovernedHold:
        """Call the Gateway; raise unless the outcome is a placement or a clear refusal."""
        try:
            outcome = await asyncio.to_thread(
                place_governed_hold, self._gateway_call, arguments, journey_id=journey_id
            )
        except (CallerTokenExpired, CallerTokenMissing, CallerClaimsError):
            # The token was refused before anything was sent, or the Gateway refused it before any
            # tool ran, so no hold exists. Fail the node as is; the traveler resumes with a fresh
            # token and the saved hold intent replays.
            raise
        except Exception as exc:  # noqa: BLE001 - a lost reply cannot prove no write
            if isinstance(exc, GatewayToolError) and exc.code in CLEAR_REJECTION_CODES:
                raise
            logger.warning("courtesy hold outcome unknown: %s", exc)
            # Failing the node leaves prepare_hold's durable intent pending.
            # Resume reuses that identity and reads/replays the original write.
            raise HoldOutcomeUnknown(
                "The hold outcome is unknown. Re-read the saved journey and resume "
                "the same hold request."
            ) from exc

        if outcome.error in LEASE_LOST_ERRORS:
            # The Lambda proved this worker no longer owns the run. A
            # replacement worker owns the hold; saving a snapshot past it here
            # would make that worker skip the hold.
            raise ExecutionLeaseLostError(f"Hold refused: {outcome.error}")
        if not outcome.placed and not outcome.definitive_refusal:
            raise HoldOutcomeUnknown(
                "The hold outcome is unknown. The Gateway returned no reliable "
                "receipt or refusal; resume the same saved hold request."
            )
        return outcome

    async def _prepare_governed_hold(
        self,
        traveler_id: str,
        thread_id: str,
        execution_id: Optional[str],
        quantity: int,
        state: Dict[str, Any],
    ) -> tuple[str, int]:
        """Verify the worker lease, bind the journey, and size the budget ceiling.

        Two short RLS units, both committed before the gateway is called: the
        booking-agent unit checks the lease and binds the thread to its journey;
        the concierge unit reads the saved budget keys so the ceiling the Cedar
        policy compares against comes from Jordan's own facts.
        """
        from backend.agentcore.identity import get_agentcore_identity
        from backend.db.rds_data_client import get_rds_data_client
        from backend.memory.store import get_memory_store

        db = get_rds_data_client()
        authorization = get_agentcore_identity().authorization_context()
        async with db.scoped_session(
            traveler_id=traveler_id, agent_type="booking_agent", authorization=authorization
        ) as transaction_id:
            scoped = ScopedDb(db, transaction_id)
            if execution_id:
                live = await scoped.execute(
                    "WITH locked AS MATERIALIZED (SELECT execution_id, lease_expires_at "
                    "FROM journey_executions WHERE execution_id = %s AND status = 'running' "
                    "FOR UPDATE) SELECT execution_id FROM locked "
                    "WHERE lease_expires_at > clock_timestamp()",
                    (execution_id,),
                )
                if not live:
                    raise ExecutionLeaseLostError("Execution lease expired before the hold")
            journey_id = state.get("journey_id") or await ensure_journey(
                scoped, traveler_id, thread_id, SNAPSHOT_STORE
            )
        async with db.scoped_session(
            traveler_id=traveler_id, agent_type="concierge_agent", authorization=authorization
        ) as transaction_id:
            facts = await get_memory_store().recall_budget(
                traveler_id, transaction_id=transaction_id
            )
        return str(journey_id), budget_ceiling_from_facts(facts, quantity)

    async def _committed_hold(
        self, traveler_id: str, thread_id: str, journey_id: str, intent: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """The booking this hold request already placed, read from Aurora, or None.

        Runs in the traveler's booking-agent scope. It first takes the journey lock the
        holds Lambda holds for its whole transaction, so a hold still in flight from an
        attempt whose reply was lost is committed or rolled back before the read.

        Returns:
            The booking row when the journey holds this request id with the intent's
            fingerprint; None when it holds no such request, or when the intent carries no
            fingerprint to match.
        """
        fingerprint = intent.get("fingerprint")
        if not fingerprint:
            return None
        from backend.agentcore.identity import get_agentcore_identity
        from backend.db.rds_data_client import get_rds_data_client

        db = get_rds_data_client()
        async with db.scoped_session(
            traveler_id=traveler_id, agent_type="booking_agent",
            authorization=get_agentcore_identity().authorization_context(),
        ) as tx:
            await db.execute(JOURNEY_LOCK_SQL, (thread_id,), transaction_id=tx)
            rows = await db.execute(
                COMMITTED_HOLD_SQL, (journey_id, str(intent["hold_request_id"])),
                transaction_id=tx,
            )
        if not rows or rows[0]["fingerprint"] != fingerprint:
            return None
        return rows[0]

    @staticmethod
    def _hold_not_placed(
        reason: str, *, refused_by: Optional[str], raw: Optional[str]
    ) -> Dict[str, Any]:
        refused = refused_by is not None
        component = {
            REFUSED_BY_POLICY: "Bedrock AgentCore Policy",
            REFUSED_BY_IDENTITY: "AgentCore Gateway request interceptor",
        }.get(refused_by or "", "Bedrock AgentCore Gateway")
        fields = [
            {"label": "gateway_tool", "value": HOLD_TOOL, "mono": True},
            {"label": "gateway_error", "value": raw or "", "mono": True},
        ]
        if refused_by == REFUSED_BY_POLICY:
            fields += [
                {"label": "cedar_decision", "value": "deny"},
                {"label": "policy_evidence", "value": "Gateway policy refusal response"},
                {"label": "configured_policy",
                     "value": "meridian_hold_governance", "mono": True},
                {"label": "policy_mode", "value": "ENFORCE"},
            ]
        elif refused_by == REFUSED_BY_IDENTITY:
            fields.append({"label": "refused_by", "value": REFUSED_BY_IDENTITY})
        return activity(
            "security" if refused else "error",
            "Workflow node: hold not placed",
            details=f"No package inventory was held ({reason}). The plan continues unheld.",
            telemetry={
                "category": "security" if refused else "tool",
                "component": component,
                "status": "denied" if refused else "error",
                "fields": fields,
            },
        )

    async def release_hold(
        self,
        state: Dict[str, Any],
        *,
        expected_hold_id: Optional[str] = None,
        execution_id: Optional[str] = None,
    ) -> bool:
        """Compensating action: give the seats back through the Gateway.

        True when the booking is released, by this call or an earlier one. A durable workflow
        that commits inventory needs an answer for "step 3 failed after step 2 committed".
        The call goes through the same Gateway as the hold, so the interceptor, Cedar and the
        holds Lambda see it, and the Lambda checks the hold belongs to the traveler.

        ``expected_hold_id`` scopes the compensation to the run that is failing. The persisted
        state is the *latest* state for the thread, so without this a failed run could read a
        hold from an earlier successful run and release it, undoing work that never failed.
        """
        self.release_note = None
        hold_id = state.get("hold_id")
        traveler_id = state.get("traveler_id")
        if not hold_id or not traveler_id:
            return False
        if expected_hold_id is not None and hold_id != expected_hold_id:
            logger.warning(
                "not releasing hold %s: it belongs to a different run than the one that failed",
                hold_id,
            )
            return False
        journey_id = state.get("journey_id")
        if not journey_id:
            logger.warning("not releasing hold %s: the saved state names no journey", hold_id)
            self.release_note = RELEASE_NO_JOURNEY
            return False
        request_id = (state.get("hold_intent") or {}).get("hold_request_id")
        if not request_id:
            logger.warning("not releasing hold %s: the saved intent names no request id", hold_id)
            self.release_note = RELEASE_NO_REQUEST
            return False
        arguments = release_arguments(
            traveler_id=str(traveler_id), hold_request_id=str(request_id),
            journey_id=str(journey_id), execution_id=execution_id,
        )
        try:
            outcome = await asyncio.to_thread(
                release_governed_hold, self._gateway_call, arguments
            )
        except Exception as exc:  # noqa: BLE001 - compensation must not mask the original failure
            logger.warning("could not release hold %s: %s", hold_id, type(exc).__name__)
            self.release_note = (
                RELEASE_NOT_SENT if isinstance(exc, UNSENT_ERRORS) else RELEASE_UNCONFIRMED
            )
            return False
        if outcome.lease_lost:
            logger.warning("not releasing hold %s: another worker owns this run", hold_id)
            self.release_note = RELEASE_LEASE_LOST
            return False
        if not outcome.released:
            logger.warning("hold %s was not released: %s", hold_id, outcome.error)
            self.release_note = _unreleased_note(outcome.error)
            return False
        logger.info("released courtesy hold %s through the Gateway", hold_id)
        return True

    async def memory_recall(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Read saved context and use the same governed search as the other branches.

        Skips gracefully if no memory function is wired. Saves a snapshot after return,
        matching the search and availability nodes.
        """
        start = utc_now()
        activities = list(state.get("activities", []))
        if self.memory_recall_fn is None:
            activities.append(
                activity(
                    "reasoning",
                    "Workflow node: memory_recall (skipped)",
                    details="No memory recall function wired",
                )
            )
            activities.append(self._snapshot_activity("memory_recall"))
            return {"packages": [], "activities": activities}
        recall = await self.memory_recall_fn(
            state["query"],
            traveler_id=state.get("traveler_id", ""),
            conversation_id=state.get("conversation_id", ""),
        )
        packages, search_activities = await self.search_fn(recall.query, limit=5)
        elapsed = int((utc_now() - start).total_seconds() * 1000)
        activities.append(
            activity(
                "delegation",
                "Workflow node: memory_recall",
                details=f"{recall.record_count} memory records, {len(packages)} catalog matches",
                execution_time_ms=elapsed,
                telemetry={
                    "category": "orchestration",
                    "component": "Strands Graph → Amazon Aurora and AgentCore Gateway",
                    "status": "ok",
                    "fields": [
                        {"label": "node", "value": "memory_recall"},
                        {"label": "memory_records", "value": str(recall.record_count)},
                        {"label": "packages", "value": str(len(packages))},
                    ],
                },
            )
        )
        for sa in [*recall.activities, *search_activities]:
            activities.append(coerce_activity(sa))
        activities.append(self._snapshot_activity("memory_recall"))
        return {"packages": [package_to_dict(p) for p in packages], "activities": activities}

    async def synthesize(
        self, state: Dict[str, Any], config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Terminal node: compose the user-facing reply from accumulated state.

        All branches converge here before END. The response wording reflects the
        intent — notably the 'plan' path narrates the two-step, saved run.
        """
        packages = state.get("packages", []) or []
        intent = state.get("intent", "search")
        availability_checks = state.get("availability_checks", 0)
        hold_status = await self._current_hold_status(state)
        saved_step_clause = "each step saved to Aurora so the plan can pause and resume"
        if intent == "plan":
            response = (
                ("Recovery plan: searched the catalog, then checked "
                 if state.get("recovery")
                 else "Planned the extension: searched the catalog, then checked ") +
                f"live duration options for the top {availability_checks} "
                f"choices, {saved_step_clause}."
                if packages
                else "Ran the full plan graph (search → availability), but no "
                "trips matched. Try broadening the destination."
            )
        elif intent == "availability" and packages:
            response = (
                f"Found duration inventory for {len(packages)} matching trips."
            )
        elif intent == "memory_recall":
            response = (
                f"Recalled session + preference context, then matched {len(packages)} trips."
                if packages
                else "Recalled prior context — no new catalog matches for that query."
            )
        elif packages:
            response = f"Workflow returned {len(packages)} trips that match your request."
        else:
            response = "No matches yet — try broadening the destination or dates."

        response += self._hold_paragraph(state, hold_status)
        response += (
            "\n\nAvailability refers to trip-package inventory. "
            "Flight seats and routes have not been checked or reserved."
        )

        activities = list(state.get("activities", []))
        activities.append(
            activity(
                "result",
                "Workflow node: synthesize",
                details=response,
                telemetry={
                    "category": "synthesis",
                    "component": "Strands Graph",
                    "status": "ok",
                    "fields": [
                        {"label": "intent", "value": intent},
                        {"label": "packages", "value": str(len(packages))},
                        {
                            "label": "availability_checks",
                            "value": str(availability_checks),
                        },
                    ],
                },
            )
        )
        activities.append(self._snapshot_activity("synthesize"))
        result: Dict[str, Any] = {"response": response, "activities": activities}
        if state.get("hold_id") and hold_status:
            result["hold_status"] = hold_status
        return result

    @staticmethod
    def _hold_paragraph(state: Dict[str, Any], hold_status: Optional[str]) -> str:
        """The hold's outcome, from application data.

        A prose model must not turn an existing hold into an offer to place another
        one, or imply a flight was reserved because the traveler prefers a nonstop route.
        """
        if state.get("hold_id") and hold_status == "released":
            return (
                f"\n\nCourtesy hold {state['hold_id']} was released after a step failed, "
                "so those seats are no longer held. Place a new hold to reserve them again."
            )
        if state.get("hold_id"):
            return (
                f"\n\nAurora recorded courtesy hold {state['hold_id']} for "
                f"{state.get('hold_package')}, {state.get('hold_duration')}. "
                f"Recorded status: {hold_status or 'held'}. "
                + WorkflowNodes._hold_advice(state, hold_status)
            )
        if state.get("hold_unavailable"):
            return (
                f"\n\nNo courtesy hold was requested: {state['hold_unavailable']} "
                "Choose another option or a smaller party."
            )
        if state.get("recovery"):
            return (
                "\n\nNo courtesy hold was recorded by this workflow. "
                "Review the hold decision before continuing."
            )
        return ""

    @staticmethod
    def _hold_advice(state: Dict[str, Any], hold_status: Optional[str]) -> str:
        """What the traveler does next, given the hold's current status."""
        if hold_status == "expired":
            return (
                f"The hold lapsed at {state.get('hold_expires_at')}, so those seats are no "
                "longer held. Place a new hold before confirming the trip."
            )
        return (
            f"Expires at {state.get('hold_expires_at')}. "
            "Read the current receipt before confirming the trip."
        )

    async def _current_hold_status(self, state: Dict[str, Any]) -> Optional[str]:
        """The hold's status now: the Aurora booking row, else the status the hold step saved.

        The booking row is the record of truth, since compensation may have released
        it after the hold step saved "held". Aurora's read already applies the expiry by
        its own clock. Only the saved fallback is judged by this worker's clock: a stored
        "held" whose expiry has passed reads as "expired", the same rule reconciliation applies.
        """
        saved = state.get("hold_status")
        hold_id = state.get("hold_id")
        if not hold_id:
            return saved
        try:
            current = await self._booking_status(
                str(state.get("traveler_id") or ""), str(hold_id)
            )
        except Exception as exc:  # noqa: BLE001 - a logged fallback, not a swallow
            # The runner releases a committed hold when any step raises, so a transient
            # read error here must not fail the step and release a valid hold.
            logger.warning(
                "could not read booking %s back from Aurora; reporting its saved status: %s",
                hold_id, exc,
            )
            current = None
        if current is not None:
            return current  # Aurora already judged the lapse by its own clock
        lapsed = hold_has_lapsed(state.get("hold_expires_at"), utc_now())
        return effective_hold_status(saved, lapsed=lapsed)

    async def _booking_status(self, traveler_id: str, booking_id: str) -> Optional[str]:
        """The booking's current status, read under the traveler's RLS scope.

        A held booking past its expiry by Aurora's clock reads as ``expired``.
        """
        from backend.agentcore.identity import get_agentcore_identity
        from backend.db.rds_data_client import get_rds_data_client

        db = get_rds_data_client()
        async with db.scoped_session(
            traveler_id=traveler_id, agent_type="booking_agent",
            authorization=get_agentcore_identity().authorization_context(),
        ) as tx:
            rows = await db.execute(BOOKING_STATUS_SQL, (booking_id,), transaction_id=tx)
        if not rows:
            return None
        return effective_hold_status(str(rows[0]["status"]), lapsed=bool(rows[0].get("lapsed")))
