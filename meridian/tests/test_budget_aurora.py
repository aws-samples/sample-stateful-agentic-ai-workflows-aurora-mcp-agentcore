"""Effective preferences and both budget queries on Amazon Aurora, rolled back in full."""

import uuid

import pytest

from backend.agents.budget import budget_ceiling_from_facts
from backend.db.rds_data_client import get_rds_data_client
from backend.memory.store import MemoryStore
from tests.test_budget_parity import holds

pytestmark = pytest.mark.database


async def test_low_ranked_budget_and_traveler_edit_survive_a_full_drawer():
    db = get_rds_data_client()
    store = MemoryStore()
    traveler = f"trv_{uuid.uuid4().hex}"
    tx = db.begin_transaction()
    try:
        await store.ensure_traveler_exists(traveler, transaction_id=tx)
        await db.execute(
            "SELECT set_config('app.current_traveler_id', %s, true), "
            "set_config('app.agent_type', 'concierge_agent', true)", (traveler,), tx,
        )
        await db.execute("SET LOCAL ROLE meridian_app", transaction_id=tx)
        await db.execute(
            """
            INSERT INTO traveler_preferences (
                preference_id, traveler_id, preference_type, preference_key,
                preference_value, confidence, source
            )
            SELECT %s || n, %s, 'activity', 'activity_' || n, 'walk', 1, 'seed'
            FROM generate_series(1, 60) n
            """, (traveler, traveler), tx,
        )
        await db.execute(
            """
            INSERT INTO traveler_preferences (
                preference_id, traveler_id, preference_type, preference_key,
                preference_value, confidence, source
            ) VALUES (%s, %s, 'budget', ' Budget_Cap ', '$3500', 0.9, 'seed'),
                     (%s, %s, 'explicit', %s, '$75', 0.5, 'traveler_edit')
            """, (traveler + 's', traveler, traveler + 'e', traveler, "\tBudget_Cap\n"), tx,
        )
        gateway = await db.execute(
            holds.PREFERENCES_SQL.replace(":traveler", "%s"), (traveler,), tx,
        )
        assert [(r["preference_key"], r["preference_value"]) for r in gateway] == [
            ("budget_cap", "$75")
        ]
        facts = await store.recall_budget(traveler, transaction_id=tx)
        assert budget_ceiling_from_facts(facts, 2) == 15000
        displayed = await store.recall_preferences(traveler, limit=80, transaction_id=tx)
        assert len(displayed) == 61
        assert [f for f in displayed if f["key"] == "budget_cap"] == facts
        await store.update_preference(traveler, " BUDGET_CAP ", "$90", transaction_id=tx)
        edited = await store.recall_budget(traveler, transaction_id=tx)
        assert budget_ceiling_from_facts(edited, 1) == 9000
        await store.delete_preference(traveler, "Budget_Cap", transaction_id=tx)
        assert await store.recall_budget(traveler, transaction_id=tx) == []
    finally:
        db.rollback_transaction(tx)
    assert not await db.execute("SELECT 1 FROM travelers WHERE traveler_id = %s", (traveler,))
