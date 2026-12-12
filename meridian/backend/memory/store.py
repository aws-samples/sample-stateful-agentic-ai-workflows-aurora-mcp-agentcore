"""
Aurora-backed traveler memory for Phase 4.

AWS docs:
  - RDS Data API:
    https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/data-api.html
  - Cohere Embed v4 (interaction embeddings):
    https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v4.html
  - Aurora pgvector:
    https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraPostgreSQL.Extensions.html#AuroraPostgreSQL.Extensions.pgvector
"""

import asyncio
import json
import uuid
from typing import Any, Dict, List, Optional, Sequence

from backend.audit_vocabulary import ToolCall, tool_call_problem, turn_error_problem
from backend.audit_vocabulary import authorization_decision as decision_for_calls
from backend.db.rds_data_client import get_rds_data_client
from backend.db.embedding_service import get_embedding_service

DEMO_TRAVELER_ID = "trv_meridian_demo"


# Rank each normalized key before applying a display limit. An explicit edit
# wins even when a seed has a higher confidence or a more recent timestamp.
_EFFECTIVE_PREFERENCES = r"""
WITH normalized AS (
    SELECT preference_type, lower(btrim(preference_key, E' \t\n\r\f\013\u00A0')) AS preference_key,
           preference_value, confidence, source, last_seen_at, preference_id
    FROM traveler_preferences
    WHERE traveler_id = %s
)
SELECT preference_type, preference_key, preference_value, confidence, source
FROM (
    SELECT DISTINCT ON (preference_key)
           preference_type, preference_key, preference_value, confidence, source,
           last_seen_at, preference_id
    FROM normalized
    {filter}
    ORDER BY preference_key, (source = 'traveler_edit') IS TRUE DESC,
             confidence DESC NULLS LAST, last_seen_at DESC NULLS LAST, preference_id
) AS effective
ORDER BY confidence DESC NULLS LAST, last_seen_at DESC NULLS LAST, preference_id
"""
PREFERENCES_SQL = _EFFECTIVE_PREFERENCES.format(filter="") + "LIMIT %s"
BUDGET_SQL = _EFFECTIVE_PREFERENCES.format(filter="""WHERE preference_key IN
          ('budget_cap', 'budget', 'budget_ceiling', 'budget_range', 'per_person_range')""")


def _confidence(stored: Any) -> float:
    """The stored confidence as a float, 0.5 only when none is stored."""
    return 0.5 if stored is None else float(stored)


class MemoryStore:
    """Aurora-backed data access for Phase 4 traveler memory.

    One place for every memory read/write the MemoryAgent tools delegate to:
    short-term turns (``conversation_messages``), long-term preferences
    (``traveler_preferences``), semantic recall (``trip_interactions``,
    pgvector), and the per-turn audit row. Every method accepts a
    ``transaction_id`` so it runs inside the concierge's per-traveler RLS
    transaction.
    """

    def __init__(self) -> None:
        self.db = get_rds_data_client()
        self.embeddings = get_embedding_service()

    @staticmethod
    def _vector_literal(values: List[float]) -> str:
        return "[" + ",".join(str(v) for v in values) + "]"

    def prepare_embedding_vector(
        self,
        text: str,
        *,
        input_type: str,
    ) -> Optional[str]:
        """Generate a pgvector literal before opening a database transaction."""
        if not text.strip():
            return None
        try:
            embedding = self.embeddings.generate_text_embedding(
                text,
                input_type=input_type,
            )
        except Exception:
            return None
        return self._vector_literal(embedding)

    async def ensure_traveler_exists(
        self,
        traveler_id: str,
        transaction_id: Optional[str] = None,
    ) -> None:
        """Idempotently make sure a row exists in ``travelers`` for this id.

        The Phase 4 demo flow tries to insert a ``conversations`` row scoped
        to ``traveler_id`` on the first turn. ``conversations`` has a NOT
        NULL FK to ``travelers``, so if the demo traveler was never seeded
        (e.g. Aurora was rebuilt without running ``scripts/seed_data.py``),
        that INSERT fails with::

            ERROR: insert or update on table "conversations" violates
            foreign key constraint "conversations_traveler_id_fkey"

        We upsert a minimal stub row here. The real profile from
        ``seed_data.py`` later overrides the placeholder fields via the
        ``ON CONFLICT`` clause in that script (which uses ``DO UPDATE``).
        """
        placeholder_name = f"Traveler {traveler_id}"
        placeholder_email = f"{traveler_id}@meridian.demo"
        await self.db.execute(
            """
            INSERT INTO travelers (traveler_id, full_name, email, home_airport)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (traveler_id) DO NOTHING
            """,
            (traveler_id, placeholder_name, placeholder_email, None),
            transaction_id=transaction_id,
        )

    async def get_or_create_conversation(
        self,
        traveler_id: str,
        conversation_id: Optional[str] = None,
        transaction_id: Optional[str] = None,
    ) -> str:
        if conversation_id:
            rows = await self.db.execute(
                "SELECT conversation_id FROM conversations WHERE conversation_id = %s",
                (conversation_id,),
                transaction_id=transaction_id,
            )
            if rows:
                return conversation_id

        # Guarantee FK target exists before we touch ``conversations``.
        # Cheap upsert; idempotent across turns.
        await self.ensure_traveler_exists(traveler_id, transaction_id=transaction_id)

        new_id = conversation_id or f"conv_{uuid.uuid4().hex[:12]}"
        await self.db.execute(
            """
            INSERT INTO conversations (conversation_id, traveler_id, started_at, last_message_at, message_count)
            VALUES (%s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)
            ON CONFLICT (conversation_id) DO NOTHING
            """,
            (new_id, traveler_id),
            transaction_id=transaction_id,
        )
        return new_id

    async def recall_short_term(
        self,
        conversation_id: str,
        limit: int = 6,
        transaction_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return the most recent turns for a conversation (short-term memory).

        Backs the ``recall_session_context`` memory tool. Reads
        ``conversation_messages``; pass ``transaction_id`` so the read runs
        inside the per-traveler RLS transaction. Newest first; rows that share a timestamp
        order assistant, then user, then system, the reverse of how a turn is written.
        """
        return await self.db.execute(
            """
            SELECT role, content, created_at FROM conversation_messages
            WHERE conversation_id = %s
            ORDER BY created_at DESC,
                     CASE role WHEN 'assistant' THEN 2 WHEN 'user' THEN 1 ELSE 0 END DESC
            LIMIT %s
            """,
            (conversation_id, limit),
            transaction_id=transaction_id,
        )

    async def recall_shown_packages(
        self, conversation_id: str, *, transaction_id: str
    ) -> List[Dict[str, Any]]:
        """Recall a conversation's last shortlist inside its authorized read unit."""
        rows = await self.db.execute(
            """
            SELECT packages_shown FROM trip_interactions
            WHERE conversation_id = %s AND jsonb_array_length(packages_shown) > 0
            ORDER BY created_at DESC LIMIT 1
            """,
            (conversation_id,), transaction_id=transaction_id,
        )
        return rows[0].get("packages_shown", []) if rows else []

    async def recall_preferences(
        self,
        traveler_id: str,
        limit: int = 8,
        transaction_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return long-term traveler facts, highest-confidence first.

        Backs the ``recall_traveler_preferences`` memory tool. Reads
        ``traveler_preferences`` (e.g. shellfish allergy, boutique-over-chain).
        These facts live in Aurora, never in the prompt.
        """
        rows = await self.db.execute(
            PREFERENCES_SQL, (traveler_id, limit), transaction_id=transaction_id,
        )
        return self._facts(rows)

    async def recall_budget(
        self, traveler_id: str, *, transaction_id: str,
    ) -> List[Dict[str, Any]]:
        """All effective budget keys in the traveler's scope, independent of display rank."""
        rows = await self.db.execute(
            BUDGET_SQL, (traveler_id,), transaction_id=transaction_id,
        )
        return self._facts(rows)

    @staticmethod
    def _facts(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "key": row["preference_key"],
                "value": row["preference_value"],
                "source": row.get("source") or row["preference_type"],
                "confidence": _confidence(row.get("confidence")),
            }
            for row in rows
        ]

    async def recall_profile(
        self,
        traveler_id: str,
        transaction_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return the traveler's core profile (name, home airport, party size…).

        Joins ``travelers`` with ``traveler_profiles``. Used to ground a turn
        before search — e.g. defaulting departures to JFK for Jordan Morgan.
        """
        rows = await self.db.execute(
            """
            SELECT t.full_name, t.home_airport,
                   p.party_size, p.budget_min, p.budget_max, p.seat_preference,
                   p.dietary_notes, p.trip_goal, p.loyalty_programs
            FROM travelers t
            LEFT JOIN traveler_profiles p ON t.traveler_id = p.traveler_id
            WHERE t.traveler_id = %s
            """,
            (traveler_id,),
            transaction_id=transaction_id,
        )
        return rows[0] if rows else None

    async def update_preference(
        self,
        traveler_id: str,
        key: str,
        value: str,
        transaction_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create or update one explicit traveler preference."""
        await self.ensure_traveler_exists(traveler_id, transaction_id=transaction_id)
        key = key.strip().lower()
        preference_id = f"pref_{uuid.uuid4().hex[:12]}"
        await self.db.execute(
            """
            INSERT INTO traveler_preferences (
                preference_id, traveler_id, preference_type, preference_key,
                preference_value, confidence, signal_count, source,
                first_seen_at, last_seen_at
            )
            VALUES (%s, %s, 'explicit', %s, %s, 1.0, 1, 'traveler_edit',
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (traveler_id, preference_type, preference_key)
            DO UPDATE SET
                preference_value = EXCLUDED.preference_value,
                confidence = 1.0,
                signal_count = traveler_preferences.signal_count + 1,
                source = 'traveler_edit',
                last_seen_at = CURRENT_TIMESTAMP
            """,
            (preference_id, traveler_id, key, value),
            transaction_id=transaction_id,
        )
        return {
            "key": key,
            "value": value,
            "source": "traveler_edit",
            "confidence": 1.0,
        }

    async def delete_preference(
        self,
        traveler_id: str,
        key: str,
        transaction_id: Optional[str] = None,
    ) -> None:
        """Delete an explicit or learned preference by key for one traveler."""
        await self.db.execute(
            r"""
            DELETE FROM traveler_preferences
            WHERE traveler_id = %s
              AND lower(btrim(preference_key, E' \t\n\r\f\013\u00A0')) = %s
            """,
            (traveler_id, key.strip().lower()),
            transaction_id=transaction_id,
        )

    async def recall_similar_interactions(
        self,
        traveler_id: str,
        query: str,
        limit: int = 3,
        transaction_id: Optional[str] = None,
        query_vector: Optional[str] = None,
        embedding_prepared: bool = False,
    ) -> List[Dict[str, Any]]:
        """Semantic recall of the traveler's past interactions (pgvector).

        Backs the ``recall_similar_interactions`` memory tool. Embeds the
        query, then cosine-ranks ``trip_interactions`` for this traveler via
        the ``embedding <=> query`` operator (HNSW index). Returns [] if the
        embedding call fails — recall is best-effort, never blocks the turn.
        """
        vec = query_vector
        if not embedding_prepared:
            vec = await asyncio.to_thread(
                self.prepare_embedding_vector, query, input_type="search_query"
            )
        if not vec:
            return []
        return await self.db.execute(
            """
            SELECT query_text, response_summary, packages_shown,
                   1 - (embedding <=> %s::vector) AS similarity
            FROM trip_interactions
            WHERE traveler_id = %s AND embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector
            LIMIT %s
            """,
            (vec, traveler_id, vec, limit),
            transaction_id=transaction_id,
        )

    async def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        with_embedding: bool = True,
        transaction_id: Optional[str] = None,
        embedding_vector: Optional[str] = None,
        embedding_prepared: bool = False,
    ) -> str:
        """Append one message to ``conversation_messages`` (part of persist_turn).

        Embeds the content for later semantic recall; falls back to a plain
        insert if the embedding call fails so a turn is never lost.
        """
        message_id = f"msg_{uuid.uuid4().hex[:12]}"
        if with_embedding and content.strip():
            vec = embedding_vector
            if not embedding_prepared:
                vec = await asyncio.to_thread(
                    self.prepare_embedding_vector, content, input_type="search_document"
                )
            if vec:
                await self.db.execute(
                    """
                    INSERT INTO conversation_messages (
                        message_id, conversation_id, role, content, embedding, created_at
                    ) VALUES (%s, %s, %s, %s, %s::vector, clock_timestamp())
                    """,
                    (message_id, conversation_id, role, content, vec),
                    transaction_id=transaction_id,
                )
            else:
                await self.db.execute(
                    """
                    INSERT INTO conversation_messages (
                        message_id, conversation_id, role, content, created_at
                    ) VALUES (%s, %s, %s, %s, clock_timestamp())
                    """,
                    (message_id, conversation_id, role, content),
                    transaction_id=transaction_id,
                )
        else:
            await self.db.execute(
                """
                INSERT INTO conversation_messages (
                    message_id, conversation_id, role, content, created_at
                ) VALUES (%s, %s, %s, %s, clock_timestamp())
                """,
                (message_id, conversation_id, role, content),
                transaction_id=transaction_id,
            )
        await self.db.execute(
            """
            UPDATE conversations SET last_message_at = CURRENT_TIMESTAMP, message_count = message_count + 1
            WHERE conversation_id = %s
            """,
            (conversation_id,),
            transaction_id=transaction_id,
        )
        return message_id

    async def persist_interaction(
        self,
        traveler_id: str,
        conversation_id: str,
        query_text: str,
        response_summary: str,
        packages_shown: Optional[List[Dict[str, Any]]] = None,
        transaction_id: Optional[str] = None,
        embedding_vector: Optional[str] = None,
        embedding_prepared: bool = False,
    ) -> str:
        """Persist one full interaction with its embedding (part of persist_turn).

        Writes ``trip_interactions`` so future turns can semantically recall it.
        Stores the embedding when available; degrades to a no-vector insert
        otherwise.
        """
        interaction_id = f"int_{uuid.uuid4().hex[:12]}"
        combined = f"User: {query_text}\nAssistant: {response_summary}"
        vec = embedding_vector
        if not embedding_prepared:
            vec = await asyncio.to_thread(
                self.prepare_embedding_vector, combined, input_type="search_document"
            )

        payload = json.dumps(packages_shown or [])
        if vec:
            await self.db.execute(
                """
                INSERT INTO trip_interactions (
                    interaction_id, traveler_id, conversation_id,
                    query_text, response_summary, packages_shown, embedding
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::vector)
                """,
                (interaction_id, traveler_id, conversation_id, query_text, response_summary, payload, vec),
                transaction_id=transaction_id,
            )
        else:
            await self.db.execute(
                """
                INSERT INTO trip_interactions (
                    interaction_id, traveler_id, conversation_id,
                    query_text, response_summary, packages_shown
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                """,
                (interaction_id, traveler_id, conversation_id, query_text, response_summary, payload),
                transaction_id=transaction_id,
            )
        return interaction_id

    async def write_audit(
        self,
        agent_name: str,
        operation: str,
        traveler_id: Optional[str],
        rls_traveler: Optional[str],
        rls_agent_type: Optional[str],
        iam_identity: Optional[str],
        authorization_provider: Optional[str],
        authorization_subject: Optional[str],
        authorization_decision: Optional[str],
        rows_returned: int,
        transaction_id: Optional[str] = None,
        *,
        tool_calls: Optional[Sequence[ToolCall]] = None,
        turn_error: Optional[str] = None,
    ) -> str:
        """Write one row to ``agent_audit_log``: the per-turn governance record.

        Captures who (the verified Cognito subject for a signed-in caller, else the workload
        subject), in what scope (RLS traveler and agent type), through which workload
        (``iam_identity``), every tool call of the turn with how each one ended
        (``tool_calls``), how the turn failed, if it did (``turn_error``), and how much it saw
        (``rows_returned``).

        Phase 4 writes one row for every turn that calls the Runtime, including a turn whose call
        fails. That row names the error in ``turn_error`` and lists the calls the Runtime
        reported before its error event, or None when the call failed without one or before any
        span, and ``rows_returned`` is 0. A turn that fails after the Runtime returned and
        before its row is written, such as in the trace forwarding or the catalog refresh,
        names its error too, with the calls from the Runtime's decision. A failed turn whose
        calls all succeeded is therefore ``error``, never ``allow``. ``turn_error`` stays NULL
        only for a turn that completed, or one that failed after its row was committed (the
        memory step and the trace entries that follow it).

        With ``tool_calls`` given, ``authorization_decision`` must follow from them and
        ``turn_error``: ``deny`` when any call was refused by ``identity_check``, ``policy``,
        ``workload_grant`` or ``database_guard``; otherwise ``error`` when any call ended in
        ``error`` or ``turn_error`` is set; otherwise ``allow``, which includes ``business_rule``
        and ``runtime_guard`` refusals and a turn with no calls. ``error`` means no authorization
        layer's decision is known for a failed call, or that the turn failed outside its calls
        (the listed calls then still show each layer's decision); a turn whose model
        recovered from a failed call is still ``error``. With ``turn_error`` set, the decision is
        never ``allow``, whatever ``tool_calls`` holds.

        Args:
            tool_calls: One element per tool call, in the order the calls started; ``[]`` for
                a turn without calls; None when the calls are not known, stored as NULL.
            turn_error: None, stored as NULL. ``turn_error`` stays NULL only for a turn that
                completed, or one that failed after its row was committed (the memory step
                and the trace entries that follow it). Otherwise the error's class, then ": "
                and its masked, shortened message, or the class alone when the message is
                empty or cannot be read; at most 400 characters.

        Raises:
            ValueError: A call does not fit the vocabulary in ``backend.audit_vocabulary``,
                ``turn_error`` is empty or too long, or ``authorization_decision`` does not
                follow from the calls and ``turn_error``. Nothing is written.
        """
        problem = turn_error_problem(turn_error, authorization_decision)
        if problem:
            raise ValueError(f"write_audit: {problem}")
        calls_json = None
        if tool_calls is not None:
            calls = list(tool_calls)
            for call in calls:
                problem = tool_call_problem(call)
                if problem:
                    raise ValueError(f"write_audit: {problem}")
            expected = decision_for_calls(calls, turn_error=turn_error)
            if authorization_decision != expected:
                raise ValueError(
                    f"write_audit: authorization_decision must be {expected!r} for these calls "
                    f"and turn_error, got {authorization_decision!r}"
                )
            calls_json = json.dumps([call.as_json() for call in calls])
        audit_id = f"aud_{uuid.uuid4().hex[:12]}"
        await self.db.execute(
            """
            INSERT INTO agent_audit_log (
                audit_id, traveler_id, agent_name, operation,
                authorization_provider, authorization_subject,
                authorization_decision, rls_traveler, rls_agent_type,
                iam_identity, rows_returned, tool_calls, turn_error
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                audit_id,
                traveler_id,
                agent_name,
                operation,
                authorization_provider,
                authorization_subject,
                authorization_decision,
                rls_traveler,
                rls_agent_type,
                iam_identity,
                rows_returned,
                calls_json,
                turn_error,
            ),
            transaction_id=transaction_id,
        )
        return audit_id

    def format_memory_context(
        self,
        profile: Optional[Dict[str, Any]],
        short_term: List[Dict[str, Any]],
        preferences: List[Dict[str, Any]],
        similar: List[Dict[str, Any]],
    ) -> str:
        lines: List[str] = []
        if profile:
            lines.append(f"Traveler: {profile.get('full_name')} (home: {profile.get('home_airport')})")
            if profile.get("trip_goal"):
                lines.append(f"Active goal: {profile['trip_goal']}")
            if profile.get("dietary_notes"):
                lines.append(f"Dietary: {profile['dietary_notes']}")
        if preferences:
            lines.append("Preferences:")
            for p in preferences:
                lines.append(f"- {p['key']}: {p['value']} ({p['confidence']:.2f})")
        if short_term:
            lines.append("Recent turns:")
            for msg in reversed(short_term):
                lines.append(f"- {msg['role']}: {str(msg['content'])[:120]}")
        if similar:
            lines.append("Similar past searches:")
            for s in similar:
                lines.append(f"- {str(s.get('query_text', ''))[:80]}")
        return "\n".join(lines)


_store: Optional[MemoryStore] = None


def get_memory_store() -> MemoryStore:
    global _store
    if _store is None:
        _store = MemoryStore()
    return _store

