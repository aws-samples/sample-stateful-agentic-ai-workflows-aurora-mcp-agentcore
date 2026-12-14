"""A hold that lapses while its retry waits for the journey lock is not replayed, live.

The holds Lambda decides whether an earlier request's hold has lapsed only after it takes the
journey's advisory lock. A retry whose transaction began while the hold was live, and that got
the lock after it lapsed, must place a new hold under the next request id. Judged on the
transaction's start time instead, the dead hold looked live and was replayed as expired.
"""

import asyncio
import uuid

import pytest

from backend.db.rds_data_client import get_rds_data_client
from scripts.governed_release import pinned_to_traveler
from tests import test_gateway_login_aurora as login
from tests.live_support import cleanup_run, report_cleanup
from tests.test_gateway_login_aurora import (
    JORDAN,
    _hold_args,
    _package_with_room,
    _saved_cap_cents,
)

holds = login.holds

pytestmark = pytest.mark.database

# The retry reaches the journey lock after about eight Data API calls, and meridian_gateway's
# lock_timeout (migration 031) gives up after 10 seconds. Starting this many seconds before the
# first hold lapses puts the retry in the queue while the hold is live and keeps its wait short.
LEAD_SECONDS = 7
THREAD_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"
SECONDS_LEFT_SQL = (
    "SELECT EXTRACT(EPOCH FROM hold_expires_at - clock_timestamp())::FLOAT8 AS seconds_left "
    "FROM bookings WHERE booking_id = %s")
# Run in the blocker's transaction: is anyone queued on the advisory lock it holds?
WAITING_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks held JOIN pg_locks waiter "
    "ON waiter.locktype = 'advisory' AND NOT waiter.granted "
    "AND waiter.database = held.database AND waiter.classid = held.classid "
    "AND waiter.objid = held.objid AND waiter.objsubid = held.objsubid "
    "WHERE held.locktype = 'advisory' AND held.granted AND held.pid = pg_backend_pid()) "
    f"AS waiting, ({SECONDS_LEFT_SQL}) AS seconds_left")
JOURNEY_HOLDS_SQL = (
    "SELECT hr.hold_request_id, hr.booking_id, "
    "(b.status = 'held' AND b.hold_expires_at > clock_timestamp()) AS active "
    "FROM hold_requests hr JOIN bookings b ON b.booking_id = hr.booking_id "
    "WHERE hr.journey_id = %s ORDER BY b.created_at")


def _held(result: dict) -> dict:
    assert "error" not in result, result
    return result["hold"]


async def _read(master, sql: str, key: str, transaction: str | None = None) -> list[dict]:
    """Rows read in the traveler's scope: bookings forces row level security even on master."""
    if transaction is not None:
        return await master.execute(sql, (key,), transaction_id=transaction)
    async with pinned_to_traveler(master, JORDAN) as pinned:
        return await master.execute(sql, (key,), transaction_id=pinned)


async def _seconds_left(master, booking_id: str, transaction: str | None = None) -> float:
    """How long the hold has left, on Aurora's clock: the laptop set its expiry."""
    rows = await _read(master, SECONDS_LEFT_SQL, booking_id, transaction)
    assert rows, f"{booking_id} is not visible in the traveler's scope"
    return rows[0]["seconds_left"]


async def _retry_waits_while_live(master, blocker: str, booking_id: str, retry) -> None:
    """The retry is queued on the journey lock while the first hold is still live."""
    while not retry.done():
        [row] = await master.execute(WAITING_SQL, (booking_id,), transaction_id=blocker)
        if row["seconds_left"] <= 0:
            break
        if row["waiting"]:
            return
    pytest.fail("timing missed: the retry was not seen waiting for the journey lock before "
                f"the first hold lapsed (retry finished: {retry.done()})")


async def _until_lapsed(master, blocker: str, booking_id: str) -> None:
    """Keep the lock until Aurora's clock is past the first hold's expiry."""
    left = await _seconds_left(master, booking_id, blocker)
    while left >= 0:
        await asyncio.sleep(left + 0.2)
        left = await _seconds_left(master, booking_id, blocker)


async def test_a_hold_that_lapses_while_its_retry_waits_for_the_journey_lock_is_not_replayed(
    holds,
):
    """Hold for a minute, then send the same request just before it lapses, behind the lock.

    Both calls carry the same terms and no holdRequestId, so the retry starts from the
    first request's id and must move past it. Leaves one journey with two holds for Jordan:
    the first lapses, the second is given back through the governed release.
    """
    master = get_rds_data_client()
    package_id, duration, cents = await _package_with_room(
        within_cents=await _saved_cap_cents(JORDAN), seats=2)
    journey_ref = f"lockwait-{uuid.uuid4().hex[:10]}"
    args = {**_hold_args(package_id, duration, cents, JORDAN, journey_ref), "holdMinutes": 1}
    retry, failure = None, None
    try:
        first = _held(holds.create_courtesy_hold(dict(args)))
        await asyncio.sleep(await _seconds_left(master, first["bookingId"]) - LEAD_SECONDS)
        async with pinned_to_traveler(master, JORDAN) as blocker:
            await master.execute(THREAD_LOCK_SQL, (journey_ref,), transaction_id=blocker)
            retry = asyncio.create_task(asyncio.to_thread(holds.create_courtesy_hold, dict(args)))
            await _retry_waits_while_live(master, blocker, first["bookingId"], retry)
            await _until_lapsed(master, blocker, first["bookingId"])
        second = _held(await retry)
        assert (second["status"], second["replayed"]) == ("held", False), second
        assert second["journeyId"] == first["journeyId"]
        assert second["bookingId"] != first["bookingId"]
        assert second["holdRequestId"] != first["holdRequestId"]
        assert await _read(master, JOURNEY_HOLDS_SQL, first["journeyId"]) == [
            {"hold_request_id": first["holdRequestId"], "booking_id": first["bookingId"],
             "active": False},
            {"hold_request_id": second["holdRequestId"], "booking_id": second["bookingId"],
             "active": True},
        ]
    except BaseException as exc:
        failure = exc
        raise
    finally:
        # The retry may still be in flight after a failure; a hold it places after cleanup
        # read the journey would stay held.
        if retry is not None:
            await asyncio.gather(retry, return_exceptions=True)
        report_cleanup(await cleanup_run(master, JORDAN, test="lock_wait", threads=(journey_ref,)),
                       failure)
