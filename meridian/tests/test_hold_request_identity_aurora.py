"""create_courtesy_hold, against real Aurora.

The idempotency claim is only worth what the database enforces. These exercise
the function itself: a repeat of one request replays the hold it already made,
a repeat with different terms is refused, and a journey the caller does not own
is not a way to reach someone else's booking.

Requires migrations 007 to 029, AWS credentials and the gateway login secret.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

from backend.agentcore.identity import get_agentcore_identity
from backend.agents.phase_05_workflow.hold_intent import (
    fingerprint_terms,
    normalize_hold_terms,
)
from backend.agents.phase_05_workflow.nodes import WorkflowNodes
from backend.db.journey_store import ScopedDb, ensure_journey
from backend.db.rds_data_client import get_rds_data_client
from tests.live_support import as_gateway, delete_unaudited_fixture, gateway_login
from tests.rollback_support import uncommitted_transaction

pytestmark = pytest.mark.database

TRAVELER = "trv_meridian_demo"

HOLD_SQL = """
SELECT booking_id, status, replayed,
       seats_available, seats_reserved, seats_remaining
FROM create_courtesy_hold(
    %s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT,
    %s::TEXT, %s::TEXT,
    %s::INTEGER, %s::NUMERIC, %s::NUMERIC, %s::TIMESTAMPTZ
)
"""


@asynccontextmanager
async def _gateway_scope():
    """A traveler-scoped transaction on the gateway login, the way the holds Lambda opens one.

    Since migration 029 only meridian_gateway may execute the booking functions, and only the
    Lambda's own steps reach them: pin the scope, then one statement at a time as that role.
    """
    login = gateway_login()
    async with login.scoped_session(
        traveler_id=TRAVELER,
        agent_type="booking_agent",
        authorization=get_agentcore_identity().authorization_context(),
    ) as tx:
        yield login, tx


async def _a_package_with_room(client) -> tuple[str, str, Decimal]:
    """Find a package and duration that has at least two places published."""
    rows = await client.execute(
        """
        SELECT package_id, price_per_person, availability
          FROM trip_packages
         WHERE availability IS NOT NULL
         ORDER BY package_id
        """,
        (),
    )
    for row in rows:
        availability = row["availability"]
        if isinstance(availability, str):
            import json

            availability = json.loads(availability)
        for duration, seats in (availability or {}).items():
            if int(seats) >= 2:
                return (
                    row["package_id"],
                    duration,
                    Decimal(str(row["price_per_person"])),
                )
    pytest.skip("no package in the catalog has two places on any duration")


@pytest.mark.parametrize(("unit_delta", "total_delta", "error"), [
    (1, 1, "hold_price_mismatch"), (0, 1, "hold_total_mismatch"),
])
async def test_new_holds_recheck_the_price_and_total_under_the_inventory_lock(
    unit_delta, total_delta, error,
):
    client = get_rds_data_client()
    package, duration, price = await _a_package_with_room(client)
    key = f"cost-{uuid.uuid4().hex[:12]}"
    unit = price + unit_delta
    fingerprint = fingerprint_terms(normalize_hold_terms(package, duration, 1, unit))
    expires = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    with pytest.raises(ClientError, match=error):
        async with _gateway_scope() as (login, tx):
            journey = await ensure_journey(ScopedDb(login, tx), TRAVELER, key, "gateway")
            await as_gateway(login, tx, HOLD_SQL, (
                key, TRAVELER, journey, key, fingerprint, package, duration, 1, unit,
                price + total_delta, expires,
            ))
            pytest.fail("A stale quote reached the bookings table")
    assert await client.execute("SELECT status FROM bookings WHERE booking_id = %s", (key,)) == []


async def test_a_concurrent_catalog_writer_prevents_allocating_at_the_old_price():
    """Take the row lock a price update takes. Neither transaction commits any test data."""
    client = get_rds_data_client()
    package, duration, price = await _a_package_with_room(client)
    key = f"refresh-{uuid.uuid4().hex[:12]}"
    fingerprint = fingerprint_terms(normalize_hold_terms(package, duration, 1, price))
    expires = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    with pytest.raises(ClientError, match="lock timeout|55P03"):
        async with _gateway_scope() as (login, tx):
            journey = await ensure_journey(ScopedDb(login, tx), TRAVELER, key, "gateway")
            await login.execute("SET LOCAL lock_timeout = '500ms'", transaction_id=tx)
            async with uncommitted_transaction(client) as writer:
                rows = await client.execute(
                    "SELECT package_id FROM trip_packages WHERE package_id = %s FOR NO KEY UPDATE",
                    (package,), transaction_id=writer,
                )
                assert rows
                await as_gateway(login, tx, HOLD_SQL, (
                    key, TRAVELER, journey, key, fingerprint, package, duration, 1,
                    price, price, expires,
                ))
                pytest.fail("The hold did not wait for the catalog refresh")
    assert await client.execute("SELECT status FROM bookings WHERE booking_id = %s", (key,)) == []


async def test_one_request_produces_one_hold_however_often_it_runs() -> None:
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    thread_id = f"itest-hold-{uuid.uuid4().hex[:8]}"
    journey_id = ""
    try:
        package_id, duration, price = await _a_package_with_room(client)
        terms = normalize_hold_terms(package_id, duration, 1, price)
        fingerprint = fingerprint_terms(terms)
        request_id = f"hrq_{booking_id}"
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

        async with _gateway_scope() as (login, tx):
            journey_id = await ensure_journey(
                ScopedDb(login, tx), TRAVELER, thread_id, "AuroraDataApiSaver"
            )
            args = (
                booking_id,
                TRAVELER,
                journey_id,
                request_id,
                fingerprint,
                package_id,
                duration,
                1,
                price,
                price,
                expires,
            )

            first = (await as_gateway(login, tx, HOLD_SQL, args))[0]
            assert first["replayed"] is False
            assert first["booking_id"] == booking_id
            reserved_after_first = first["seats_reserved"]

            second = (await as_gateway(login, tx, HOLD_SQL, args))[0]
            assert second["replayed"] is True, "the same request must not re-reserve"
            assert second["booking_id"] == booking_id
            assert second["seats_reserved"] is None, "a replay counts no inventory"

            lines = await login.execute(
                "SELECT count(*) AS n FROM booking_lines WHERE booking_id = %s",
                (booking_id,),
                transaction_id=tx,
            )
            assert int(lines[0]["n"]) == 1, "a replay must not add a second line"
            assert reserved_after_first is not None
    finally:
        await _cleanup(client, booking_id, thread_id, journey_id)


async def test_the_same_request_id_with_different_terms_is_refused() -> None:
    """Reusing a request id for a different hold is a bug, not a replay."""
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    thread_id = f"itest-hold-{uuid.uuid4().hex[:8]}"
    journey_id = ""
    try:
        package_id, duration, price = await _a_package_with_room(client)
        request_id = f"hrq_{booking_id}"
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

        async with _gateway_scope() as (login, tx):
            journey_id = await ensure_journey(
                ScopedDb(login, tx), TRAVELER, thread_id, "AuroraDataApiSaver"
            )

            def args(quantity: int) -> tuple:
                fingerprint = fingerprint_terms(
                    normalize_hold_terms(package_id, duration, quantity, price)
                )
                return (
                    booking_id,
                    TRAVELER,
                    journey_id,
                    request_id,
                    fingerprint,
                    package_id,
                    duration,
                    quantity,
                    price,
                    price * quantity,
                    expires,
                )

            await as_gateway(login, tx, HOLD_SQL, args(1))
            with pytest.raises(Exception, match="hold_request_parameter_mismatch"):
                await as_gateway(login, tx, HOLD_SQL, args(2))
    finally:
        await _cleanup(client, booking_id, thread_id, journey_id)


async def test_a_journey_the_caller_does_not_own_is_refused() -> None:
    """A request id is not a capability: the journey must belong to the caller."""
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    try:
        package_id, duration, price = await _a_package_with_room(client)
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

        async with _gateway_scope() as (login, tx):
            with pytest.raises(Exception, match="journey_not_owned"):
                await as_gateway(
                    login,
                    tx,
                    HOLD_SQL,
                    (
                        booking_id,
                        TRAVELER,
                        "jrn_not_yours",
                        f"hrq_{booking_id}",
                        "fingerprint",
                        package_id,
                        duration,
                        1,
                        price,
                        price,
                        expires,
                    ),
                )
    finally:
        await _cleanup(client, booking_id, "", "")


async def test_the_workflow_hold_step_reads_back_the_hold_its_request_placed() -> None:
    """The read a resume uses before the Gateway, under the traveler's RLS scope."""
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    thread_id = f"itest-hold-{uuid.uuid4().hex[:8]}"
    journey_id = ""
    try:
        package_id, duration, price = await _a_package_with_room(client)
        fingerprint = fingerprint_terms(normalize_hold_terms(package_id, duration, 1, price))
        request_id = f"hrq_{booking_id}"
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        async with _gateway_scope() as (login, tx):
            journey_id = await ensure_journey(
                ScopedDb(login, tx), TRAVELER, thread_id, "Aurora workflow_snapshots"
            )
            await as_gateway(login, tx, HOLD_SQL, (
                booking_id, TRAVELER, journey_id, request_id, fingerprint,
                package_id, duration, 1, price, price, expires,
            ))

        def no_call(*_):
            raise AssertionError("the read must not call the Gateway")

        nodes = WorkflowNodes(None, None, gateway_call=no_call)
        intent = {"hold_request_id": request_id, "fingerprint": fingerprint}
        found = await nodes._committed_hold(TRAVELER, thread_id, journey_id, intent)
        assert found["booking_id"] == booking_id
        assert (found["status"], found["lapsed"]) == ("held", False)
        assert found["expires_at"]
        assert await nodes._committed_hold(
            TRAVELER, thread_id, journey_id, {**intent, "fingerprint": "other terms"}
        ) is None
        assert await nodes._committed_hold(
            TRAVELER, thread_id, journey_id, {**intent, "hold_request_id": "hrq_never_sent"}
        ) is None
    finally:
        await _cleanup(client, booking_id, thread_id, journey_id)


async def _cleanup(client, booking_id: str, thread_id: str, journey_id: str) -> None:
    """Remove the SQL-only fixture rows this test wrote, as the admin role.

    The test calls the booking function directly, so the Lambda never wrote an action audit
    row; the helper refuses to delete anything such a row references.
    """
    if thread_id:
        await client.execute(
            "DELETE FROM journey_executions WHERE thread_id = %s", (thread_id,)
        )
        await client.execute(
            "DELETE FROM journey_threads WHERE thread_id = %s", (thread_id,)
        )
    await delete_unaudited_fixture(
        client, booking_ids=[booking_id], journey_ids=[journey_id] if journey_id else [])


async def test_the_function_refuses_to_oversell() -> None:
    """The capacity guard is in the function, below whatever the route checks.

    The order route pre-checks availability, so this exercises the guard the
    route cannot reach: a quantity above published capacity arriving at the
    function directly, as it would when inventory moved after the check.
    """
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    thread_id = f"itest-hold-{uuid.uuid4().hex[:8]}"
    journey_id = ""
    try:
        package_id, duration, price = await _a_package_with_room(client)
        capacity = await client.execute(
            "SELECT (availability ->> %s)::INTEGER AS n FROM trip_packages WHERE package_id = %s",
            (duration, package_id),
        )
        oversell = int(capacity[0]["n"]) + 1
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

        async with _gateway_scope() as (login, tx):
            journey_id = await ensure_journey(
                ScopedDb(login, tx), TRAVELER, thread_id, "AuroraDataApiSaver"
            )
            fingerprint = fingerprint_terms(
                normalize_hold_terms(package_id, duration, oversell, price)
            )
            with pytest.raises(Exception, match="insufficient_inventory"):
                await as_gateway(
                    login,
                    tx,
                    HOLD_SQL,
                    (
                        booking_id,
                        TRAVELER,
                        journey_id,
                        f"hrq_{booking_id}",
                        fingerprint,
                        package_id,
                        duration,
                        oversell,
                        price,
                        price * oversell,
                        expires,
                    ),
                )
    finally:
        await _cleanup(client, booking_id, thread_id, journey_id)


async def test_a_scope_that_does_not_match_the_session_is_refused() -> None:
    """RLS scope and the hold's traveler must agree, inside the function."""
    client = get_rds_data_client()
    booking_id = f"HLD-ITEST{uuid.uuid4().hex[:6].upper()}"
    try:
        package_id, duration, price = await _a_package_with_room(client)
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        async with _gateway_scope() as (login, tx):
            with pytest.raises(Exception, match="traveler_scope_mismatch"):
                await as_gateway(
                    login,
                    tx,
                    HOLD_SQL,
                    (
                        booking_id,
                        "trv_someone_else",
                        "jrn_whatever",
                        f"hrq_{booking_id}",
                        "fingerprint",
                        package_id,
                        duration,
                        1,
                        price,
                        price,
                        expires,
                    ),
                )
    finally:
        await _cleanup(client, booking_id, "", "")
