"""Respond to catalog and Concierge turns, including requests outside each phase."""

import re
from typing import Awaitable, Callable, Optional

from fastapi import HTTPException

from backend.activity import ActivityEntry, Product, create_activity
from backend.agentcore.errors import AgentCoreNotConfiguredError, CallerCredentialError
from backend.agents.phase_04_production.production_agent import runtime_model_id
from backend.authorization import TravelerAuthorizationError
from backend.config import bedrock_model_label
from backend.logging_config import log_error, log_exception
from backend.routers.chat_models import ChatRequest, ChatResponse, MemoryFact
from backend.routers.chat_suggestions import generate_follow_ups
from backend.token_expiry import credential_error
from backend.trace_names import BOUNDARY_CODE, MCP_CODE, PRODUCTION_CODE, SQL_CODE

CATALOG_PHASES = {
    1: (SQL_CODE, "Direct RDS Data API", "backend/routers/chat.py"),
    2: (MCP_CODE, "MCP tool routing", "backend/routers/chat.py"),
    3: ("RetrievalAgent", "One Strands agent over the cumulative tools",
        "agents/phase_03_retrieval/agent.py"),
}
ConciergeResult = tuple[list[Product], list[ActivityEntry], str, str, list[MemoryFact]]
SearchResult = tuple[list[Product], list[ActivityEntry], str | None, str | None]
CatalogSearch = Callable[..., Awaitable[tuple]]

# Keywords that route a prompt to a meridian-concierge MCP tool other than
# search_trips (compare these / what's the price range / how many trips do
# you sell in Europe / loyalty status). Currency has its own whole-word pattern below.
_DOMAIN_INTENT_KEYWORDS = (
    "compare",
    "comparison",
    "side by side",
    "loyalty",
    "bonvoy",
    "skymiles",
    "mileageplus",
    "united status",
    "price range",
    "how many",
    "inventory",
)

# Whole currency words, so "in Europe" is a place and not a request for euros.
_CURRENCY_INTENT = re.compile(r"\bconvert|\bin (?:eur|euros?|gbp|pounds?|jpy|yen)\b")


def _wants_currency(q: str) -> bool:
    """Whether a lowercased query asks for prices in another currency."""
    return bool(_CURRENCY_INTENT.search(q))


def _wants_domain_tool(query: str) -> bool:
    q = query.lower()
    return _wants_currency(q) or any(k in q for k in _DOMAIN_INTENT_KEYWORDS)


def _is_semantic_intent_query(query: str) -> bool:
    """Detect mood-led prompts that need semantic retrieval, not MCP tools."""
    q = (query or "").lower()
    intent_markers = (
        "quiet",
        "romantic",
        "wine country",
        "villa",
        "family-friendly",
        "snorkeling",
        "vibe",
        "mood",
    )
    return sum(marker in q for marker in intent_markers) >= 2


_MEMORY_RECALL_PATTERNS = re.compile(
    r"\b(what did we (discuss|talk about|cover|see|look at)|"
    r"pick up where we left off|"
    r"continue our (conversation|chat|discussion)|"
    r"last time|previous (chat|turn|session|conversation)|"
    r"remind me (what|of|about) (we|i|you)|"
    r"earlier (you|we|i) (said|told|mentioned|discussed)|"
    r"as (we|i) (discussed|talked|mentioned) (earlier|before|previously)|"
    r"my (saved|past|prior|previous|earlier) (trips?|searches?|preferences?|favorites?)|"
    r"what (have|did) (we|i) (look|check|search|browse)ed?|"
    r"do you remember|recall (our|my|the))\b",
    re.IGNORECASE,
)


def _is_memory_recall_query(query: str) -> bool:
    """Phase 3 cannot answer a prompt that depends on previous conversations."""
    return bool(_MEMORY_RECALL_PATTERNS.search(query or ""))


def _workflow_handoff_message(destination: Optional[str]) -> str:
    """The reply that hands a multi-step prompt to Workflow, naming the traveler's trip."""
    place = destination or "your trip"
    return (
        f"I can plan this for {place}, but it needs two dependent steps: rework the "
        "itinerary, then check duration availability for the best three options. "
        "Switch to Workflow so each step is explicit, saved and resumable."
    )

def _needs_saved_step_workflow(query: str) -> bool:
    """Detect Phase 4 prompts that should bridge to the durable workflow.

    Production mode can recall memory, search, and persist a turn, but a prompt
    that asks for multiple dependent travel-planning steps should not be framed
    as completed in one fluent paragraph. Phase 5 owns that story because the
    graph can save a snapshot after search -> availability -> synthesis/resume.

    A cancelled-flight replan qualifies as its own multi-step plan: reworking
    the itinerary is a re-search step and confirming which departures are still
    open is an availability step, so it bridges to Workflow just like the
    explicit "plan ... extension" phrasing does.
    """
    q = (query or "").lower()
    if not q:
        return False

    is_disruption_replan = any(
        m in q for m in ("cancel", "disrupt", "rebook", "stranded", "rerouted")
    ) and any(m in q for m in ("rework", "replan", "re-plan", "redo", "rebuild"))

    has_plan_intent = is_disruption_replan or any(
        marker in q
        for marker in (
            "plan ",
            "plan our",
            "plan a",
            "plan me",
            "end to end",
            "end-to-end",
        )
    )
    has_availability_step = any(
        marker in q
        for marker in (
            "open date",
            "open dates",
            "availability",
            "available",
            "departure",
            "departures",
            "what dates",
            "when can",
            "still open",
        )
    )
    dependent_steps = sum(
        bool(any(marker in q for marker in markers))
        for markers in (
            ("shortlist", "candidate", "find ", "rework", "replan"),
            ("pick ", "choose ", "select "),
            ("marriott", "bonvoy"),
            ("kyoto", "side trip", "extension"),
            ("hold", "stage", "reserve", "book"),
            ("departure", "departures", "still open"),
            ("availability", "available", "duration"),
        )
    )
    return has_plan_intent and has_availability_step and dependent_steps >= 2


def _catalog_boundary(
    request: ChatRequest, activities: list[ActivityEntry],
) -> ChatResponse | None:
    agent_name, _, agent_file = CATALOG_PHASES[request.phase]
    if request.phase == 1 and _wants_domain_tool(request.message):
        activities.append(create_activity(
            activity_type="result",
            title="Boundary reached: comparison and FX need MCP tools",
            details=(
                "SQL mode owns direct catalog filters. Side-by-side comparison "
                "and currency conversion are explicit domain operations."
            ),
            agent_name=agent_name,
            agent_file=agent_file,
        ))
        return ChatResponse(
            message=(
                "SQL can filter catalog rows by trip type, destination, and "
                "price, but this request combines comparison with currency "
                "conversion. Switch to MCP, where `compare_packages` and "
                "`currency_convert` are explicit tools."
            ),
            activities=activities,
            follow_ups=[
                "Show me city trips under $2,000 per traveler.",
                "Show me beach trips under $2,500 per traveler.",
            ],
        )

    if (
        request.phase == 2
        and not _wants_domain_tool(request.message)
        and _is_semantic_intent_query(request.message)
    ):
        activities.append(create_activity(
            activity_type="result",
            title="Boundary reached: mood intent needs semantic retrieval",
            details=(
                "MCP mode can invoke explicit tools and structured queries, but "
                "this prompt describes meaning that is not a catalog field."
            ),
            agent_name=agent_name,
            agent_file=agent_file,
        ))
        return ChatResponse(
            message=(
                "MCP can invoke explicit tools and structured queries, but "
                "this request describes a mood rather than a catalog field "
                "or tool operation. Switch to Retrieval, which uses semantic "
                "search and reranking to understand the intent."
            ),
            activities=activities,
            follow_ups=[
                "Compare three trip types side by side and convert their prices to euros.",
                "What is the price range for Tokyo trips?",
            ],
        )
    return None


def _no_matches(request: ChatRequest) -> str:
    if request.phase == 1:
        return (
            "Search summary:\n"
            "- SQLAgent ran a keyword ILIKE on name/description/"
            "destination/operator in trip_packages and returned 0 rows.\n"
            "- The prompt expresses intent rather than a literal keyword "
            "that lives in a trip_packages column.\n"
            "- SQL filters match exact tokens, not meaning, so a "
            "natural-language wish slips straight through.\n"
            "- Next step: switch to Retrieval mode, which uses Cohere "
            "Embed v4 + pgvector + Cohere Rerank to read intent."
        )
    if request.phase == 2:
        return (
            "MCP ran the available explicit catalog tools but found no "
            "literal match. This request expresses intent rather than a "
            "catalog field or typed operation. Switch to Retrieval for "
            "semantic search and reranking."
        )
    if _is_memory_recall_query(request.message):
        return (
            "Retrieval understands the request, but it only searches the "
            "current prompt; it has no traveler profile or prior-turn "
            "memory. Switch to Production, where AgentCore Memory and "
            "Aurora RLS can recall the October Tokyo plan and saved "
            "preferences."
        )
    return "I couldn't find exact matches. Try different destinations, trip types, or travel dates."


def _catalog_summary(products: list[Product]) -> str:
    prices = [product.price for product in products]
    lowest_price, highest_price = min(prices), max(prices)
    lowest = [product.name for product in products if product.price == lowest_price]
    lowest_names = " and ".join(lowest[:2])
    return (
        f"I found {len(products)} trips within your filters, from "
        f"${lowest_price:,.0f} to ${highest_price:,.0f} per traveler. "
        f"{lowest_names} {'are' if len(lowest) > 1 else 'is'} the "
        f"lowest-priced {'options' if len(lowest) > 1 else 'option'} "
        f"at ${lowest_price:,.0f}; compare duration and live inventory "
        "on the cards below."
    )


async def _search(request: ChatRequest, search: CatalogSearch) -> SearchResult:
    """Normalize the tool reply and model badge without inventing either for SQL results."""
    if request.phase == 1:
        products, activities = await search(request.message, limit=5)
        return products, activities, None, None
    result = await search(request.message, traveler_id=request.customer_id, limit=5)
    if request.phase == 2:
        products, activities, reply = result
        return products, activities, reply, None
    return result


async def catalog_reply(request: ChatRequest, search: CatalogSearch) -> ChatResponse:
    agent_name, method, agent_file = CATALOG_PHASES[request.phase]
    activities = [create_activity(
        activity_type="reasoning", title=f"Processing with {method}",
        details=f"Query: {request.message[:80]}{'...' if len(request.message) > 80 else ''}",
        agent_name=agent_name, agent_file=agent_file,
    )]
    boundary = _catalog_boundary(request, activities)
    if boundary is not None:
        return boundary
    try:
        products, spans, text, label = await _search(request, search)
        activities.extend(spans)
        message = text or (_catalog_summary(products) if products else _no_matches(request))
        return ChatResponse(
            message=message, products=products or None, activities=activities, model_label=label,
            follow_ups=generate_follow_ups(request.message, products, request.phase),
        )
    except HTTPException:
        raise
    except TravelerAuthorizationError as exc:
        log_error(context="traveler_authorization", error=str(exc), phase=request.phase)
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception:
        reference = log_exception("chat_search")
        activities.append(create_activity(
            activity_type="error", title="Error processing request",
            details=f"The request failed. Reference {reference}.",
            agent_name=agent_name, agent_file=agent_file,
        ))
        return ChatResponse(
            failed=True,
            message="I encountered an error. Please try again or browse featured trips.",
            activities=activities,
            follow_ups=["Tokyo culture trip", "Beach resort for two", "City trips in Europe"],
        )


def _review_offer(request: ChatRequest, destination: str | None) -> ChatResponse:
    place = f"your {destination} trip" if destination else "your trip"
    return ChatResponse(
        message=(
            f"We can find alternatives and check their availability for {place}. "
            "Review a recovery plan before deciding whether to request a hold."
        ),
        activities=[create_activity(
            activity_type="reasoning", title="Recovery review offered",
            details="The traveler can open a saved recovery plan. No recovery or hold has run.",
            agent_name=BOUNDARY_CODE, agent_file="backend/routers/chat_phases.py",
        )], conversation_id=request.conversation_id,
        recovery_request=request.message,
    )


def _without_memory() -> ChatResponse:
    activities = []
    activities.append(create_activity(
        activity_type="reasoning",
        title="Traveler memory disabled for this run",
        details=(
            "Production did not read Aurora traveler preferences, prior "
            "conversations, or AgentCore Memory. No memory writeback occurred."
        ),
        agent_name=PRODUCTION_CODE,
        agent_file="agents/phase_04_production/production_agent.py",
    ))
    return ChatResponse(
        message=(
            "Traveler context is off for this run. Enable **Use traveler "
            "context** to let Production recall Jordan's saved preferences "
            "and prior Tokyo plan. Nothing was read from or written to memory."
        ),
        activities=activities,
        follow_ups=[
            "Enable traveler context",
            "Recall my Tokyo plan",
            "Find a Tokyo culture trip using my preferences",
        ],
    )


def _workflow_handoff(request: ChatRequest, destination: str | None) -> ChatResponse:
    activities = []
    activities.append(create_activity(
        activity_type="reasoning",
        title="Saved-step workflow required",
        details=(
            "This prompt has dependent planning steps, so Production did not call "
            "the Runtime. Workflow mode runs package search and duration availability "
            "as separate saved steps."
        ),
        agent_name=BOUNDARY_CODE,
        agent_file="backend/routers/chat_phases.py",
    ))
    return ChatResponse(
        message=_workflow_handoff_message(destination),
        activities=activities,
        follow_ups=[
            "Run this in Workflow",
            "Rework the itinerary",
            "Check duration availability for the best three options",
        ],
        conversation_id=request.conversation_id,
    )


def _production_error(error: Exception, activities: list[ActivityEntry]) -> ChatResponse:
    error_ref = log_exception("production_search")
    is_agentcore_config_error = isinstance(error, AgentCoreNotConfiguredError)
    activities.append(create_activity(
        activity_type="error",
        title=(
            "AgentCore platform not configured"
            if is_agentcore_config_error
            else "Concierge error"
        ),
        details=(
            "AgentCore Runtime, Gateway or Memory is not configured. "
            if is_agentcore_config_error
            else "The Production concierge failed. "
        ) + f"Reference {error_ref}.",
        agent_name=PRODUCTION_CODE,
        agent_file="agents/phase_04_production/production_agent.py",
    ))
    return ChatResponse(
        failed=True,
        message=(
            "Production mode requires deployed AgentCore Runtime, Gateway and Memory resources. "
            "Check the deployment with the service operator."
            if is_agentcore_config_error
            else "I encountered an error in Production mode. Please try again."
        ),
        activities=activities,
        follow_ups=[
            "Romantic week in Europe", "Family-friendly beach resort", "Tokyo culture trip",
        ],
    )


async def concierge_reply(
    request: ChatRequest,
    execute: Callable[..., Awaitable[ConciergeResult]],
    subject: str | None,
    destination_for: Callable[[str], Awaitable[str | None]],
) -> ChatResponse:
    """Offer a review before any recovery. Only a separate action can start Phase 5."""
    needs_plan = _needs_saved_step_workflow(request.message)
    if needs_plan and request.experience == "concierge":
        return _review_offer(request, await destination_for(request.message))
    if not request.memory_enabled:
        return _without_memory()
    if needs_plan:
        return _workflow_handoff(request, await destination_for(request.message))
    activities = []
    activities.append(create_activity(
        activity_type="reasoning",
        title="Processing with Production concierge (Runtime + Gateway + Memory)",
        details=f"Query: {request.message[:80]}{'...' if len(request.message) > 80 else ''}",
        agent_name=PRODUCTION_CODE,
        agent_file="agents/phase_04_production/production_agent.py",
    ))
    try:
        products, spans, message, thread, facts = await execute(
            request.message, customer_id=request.customer_id,
            conversation_id=request.conversation_id, limit=5,
            travelers_count=request.travelers_count, authorization_subject=subject,
        )
        activities.extend(spans)
        model = runtime_model_id(spans)
        return ChatResponse(
            message=message, products=products or None, activities=activities,
            follow_ups=generate_follow_ups(request.message, products, request.phase),
            conversation_id=thread, memory_facts=facts,
            model_label=bedrock_model_label(model) if model else None,
        )
    except TravelerAuthorizationError as exc:
        log_error("production_authorization", error=str(exc))
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CallerCredentialError as exc:
        raise credential_error(exc) from exc
    except Exception as exc:
        return _production_error(exc, activities)
