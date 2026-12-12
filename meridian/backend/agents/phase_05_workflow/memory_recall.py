"""Phase 5's scoped memory reads and minimal context for the governed catalog search."""

import asyncio
import re
from dataclasses import dataclass
from typing import List

from backend.activity import ActivityEntry, create_activity
from backend.agentcore.identity import get_agentcore_identity
from backend.trace_names import MEMORY_CODE


@dataclass(frozen=True)
class RecallContext:
    query: str
    record_count: int
    activities: List[ActivityEntry]


# Only catalog topics can cross the Gateway. Never append raw conversation text,
# personal details, constraints such as budget, or model-generated replies.
TOPIC = re.compile(
    r"\b(?:food tours|wine country|old towns|museums?|hiking|skiing|beach|adventure|"
    r"outdoors|wellness|resort|boutique|luxury|family|walkable|culture|history|art|nature)\b",
    re.I | re.ASCII,
)
NEGATION = re.compile(r"\b(?:avoid|no|not|never|without|exclude|don't|dislike|hate|over)\b", re.I)
TOPIC_KEYS = {"interests", "culture_food", "lodging_style", "travel_style", "trip_type", "style"}
CATALOG_QUERY_LIMIT = 500


def _topics(text: str) -> list[str]:
    terms = []
    for part in re.split(r"[,.;\n]", text[:512]):
        if not NEGATION.search(part):
            terms.extend(match[0].lower() for match in TOPIC.finditer(part))
    return terms


def _catalog_query(query: str, prefs: list, session: list, similar: list) -> str:
    """Use up to three relevant hints when the traveler left the type of trip open."""
    if TOPIC.search(query) or NEGATION.search(query):
        return query
    sources = [p["value"] for p in prefs if p["key"].strip().lower() in TOPIC_KEYS]
    sources.extend(row["content"] for row in session if row.get("role") == "user")
    sources.extend(row["query_text"] for row in similar)
    topics = dict.fromkeys(topic for text in sources if text for topic in _topics(text))
    for topic in list(topics)[:3]:
        enriched = f"{query} {topic}"
        if len(enriched) <= CATALOG_QUERY_LIMIT:
            query = enriched
    return query


async def workflow_memory_recall(
    query: str,
    *,
    traveler_id: str,
    conversation_id: str,
) -> RecallContext:
    """
    Workflow memory_recall branch: Aurora reads without a Strands loop.

    Reads the same MemoryStore tables Phase 4 reads. Phase 4's ProductionAgent calls
    the MemoryAgent recall methods directly in code before the Runtime turn; no model
    chooses the recall in either phase. Phase 5 does it in an explicit graph node.
    """
    from backend.memory.store import get_memory_store

    if not traveler_id:
        raise ValueError("Memory recall requires a verified traveler")
    tid = traveler_id
    store = get_memory_store()
    authorization = get_agentcore_identity().authorization_context()
    activities: List[ActivityEntry] = []
    query_vector = await asyncio.to_thread(
        store.prepare_embedding_vector, query, input_type="search_query"
    )

    async with store.db.scoped_session(
        traveler_id=tid,
        agent_type="workflow_agent",
        authorization=authorization,
    ) as tx:
        prefs = await store.recall_preferences(tid, transaction_id=tx)
        activities.append(create_activity(
            activity_type="tool_call",
            title="Aurora recall: traveler_preferences",
            details=f"{len(prefs)} durable preference facts",
            agent_name=MEMORY_CODE,
            agent_file="agents/phase_04_production/memory_agent.py",
        ))

        session = []
        if conversation_id:
            session = await store.recall_short_term(
                conversation_id, limit=6, transaction_id=tx
            )
            activities.append(create_activity(
                activity_type="tool_call",
                title="Aurora recall: conversation_messages",
                details=f"{len(session)} recent session turns",
                agent_name=MEMORY_CODE,
                agent_file="agents/phase_04_production/memory_agent.py",
            ))

        similar = await store.recall_similar_interactions(
            tid,
            query,
            limit=3,
            transaction_id=tx,
            query_vector=query_vector,
            embedding_prepared=True,
        )
        activities.append(create_activity(
            activity_type="tool_call",
            title="Aurora recall: trip_interactions (pgvector)",
            details=f"{len(similar)} semantically similar past interactions",
            agent_name=MEMORY_CODE,
            agent_file="agents/phase_04_production/memory_agent.py",
        ))

    return RecallContext(
        _catalog_query(query, prefs, session, similar),
        len(prefs) + len(session) + len(similar),
        activities,
    )
