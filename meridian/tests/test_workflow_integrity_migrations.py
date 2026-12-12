"""Claim evidence and allocation checks remain below the application boundary."""

from pathlib import Path

from backend.db.journey_store import CLAIM_SQL
from scripts.apply_migrations import split_sql

MIGRATIONS = Path(__file__).resolve().parents[1] / "scripts" / "migrations"


def test_only_new_execution_claims_link_to_the_admitting_audit_row():
    statements = split_sql((MIGRATIONS / "035_execution_authorization.sql").read_text())
    assert "ADD COLUMN access_audit_id VARCHAR(50) REFERENCES traveler_access_audit(audit_id)" in (
        statements[-1]
    )
    assert "UPDATE journey_executions" not in "".join(statements)
    assert "current_setting('app.authorization_audit_id', true)" in CLAIM_SQL


def test_the_inventory_and_price_check_follows_replay_and_locks_the_same_package():
    sql = (MIGRATIONS / "036_lock_catalog_terms.sql").read_text()
    original = (MIGRATIONS / "026_serialize_booking_transitions.sql").read_text()
    assert len(split_sql(sql)) == 3
    assert sql[sql.index("CREATE OR REPLACE"):sql.index("DECLARE")] == (
        original[original.index("CREATE OR REPLACE"):original.index("DECLARE")]
    )
    steps = (
        "IF NOT v_inserted", "pg_advisory_xact_lock", "INTO v_capacity, v_unit_price",
        "FOR SHARE", "hold_price_mismatch", "hold_total_mismatch", "clock_timestamp()",
        "insufficient_inventory", "INSERT INTO bookings",
    )
    positions = [sql.index(step, sql.index("DECLARE")) for step in steps]
    assert positions == sorted(positions)
    assert "GRANT UPDATE (search_vector) ON trip_packages TO meridian_booking_owner" in sql
    assert "GRANT EXECUTE" not in sql and "OWNER TO" not in sql
