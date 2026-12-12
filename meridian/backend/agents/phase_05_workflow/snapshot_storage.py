"""Strands workflow snapshots, appended to Aurora as JSONB rows.

Implements the Strands ``Storage`` protocol that ``SnapshotSessionManager``
writes through. Every write appends a row, so the table keeps each node
boundary of a run, and the newest row for a key is what a resume restores.
Rows are stamped with the traveler, execution and worker that trusted code
supplies after the lease claim, never with values read from the snapshot.
Each read and write pins that traveler in its own transaction, so the row-level
security policies decide what the Runtime's login sees and appends.
A write lands only while its execution is still the thread's running one and its
lease has not lapsed. The write locks that execution row until it commits, so a
takeover and a write never interleave. When the write holds the row first, the
takeover's claim is declined while the write is in flight and succeeds on a retry
after the write commits. When a takeover locked the row first, a stale write that
starts afterwards waits for it and is then refused. A worker that stalled past its
lease therefore cannot append an older state after another worker took the thread over.
A write that fails with a transient Data API error (throttling, a 5xx, a dropped
connection) is retried as a whole transaction, and every attempt passes the same
fence, so a retry after the lease lapsed is refused like any stale write.
"""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, List, Optional

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    ReadTimeoutError,
    SSLError,
)
from strands.types.exceptions import StorageError

from backend.db.journey_store import ExecutionLeaseLostError
from backend.db.rds_data_client import (
    is_retryable,
    begin_transaction_shielded,
    run_blocking_shielded,
)

# The Data API refuses a result over 1 MB, so a snapshot this cap admits must still read back.
# Live tests read back ASCII, multibyte and escape-dense snapshots just under this cap.
MAX_SNAPSHOT_BYTES = 900_000

# A write is retried as a unit: up to four attempts spaced 0.5, 1 and 2 s, and no new attempt
# starts once 20 s have passed since the first. The lease lasts 60 s and the runner stops at
# 40 s without a good renew, so a write that retries for its whole budget finishes first.
WRITE_RETRY_DELAYS = (0.5, 1.0, 2.0)
WRITE_RETRY_BUDGET_SECONDS = 20.0

logger = logging.getLogger(__name__)

PIN_TRAVELER_SQL = "SELECT set_config('app.current_traveler_id', %s, true)"

# FOR SHARE conflicts with the UPDATE a takeover, a stop or a release makes, and
# in Read Committed a row that changed while the lock waited is checked again in
# its new version. A plain EXISTS reads a snapshot and serializes with nothing.
INSERT_SQL = """
WITH fence AS MATERIALIZED (
    SELECT execution_id, lease_expires_at FROM journey_executions
     WHERE execution_id = %s AND thread_id = %s AND status = 'running'
       FOR SHARE
)
INSERT INTO workflow_snapshots
    (storage_key, session_id, traveler_id, execution_id, worker_id, snapshot)
SELECT %s, %s, %s, fence.execution_id, %s, %s::jsonb FROM fence
 WHERE fence.lease_expires_at > clock_timestamp()
RETURNING snapshot_seq
"""
READ_SQL = """
SELECT snapshot::TEXT AS snapshot FROM workflow_snapshots
 WHERE storage_key = %s ORDER BY snapshot_seq DESC LIMIT 1
"""
NEWEST_SQL = """
SELECT execution_id, snapshot::TEXT AS snapshot FROM workflow_snapshots
 WHERE storage_key = %s ORDER BY snapshot_seq DESC LIMIT 1
"""
LIST_SQL = """
SELECT DISTINCT storage_key FROM workflow_snapshots
 WHERE session_id = %s AND storage_key LIKE %s
 ORDER BY storage_key
"""


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _transient(exc: Exception) -> bool:
    """Whether the Data API failure is worth a whole-transaction retry.

    The client's own set (throttling, 5xx, a request that never arrived) plus a connection that
    dropped, timed out or broke its TLS session mid-call. Those can follow a commit that landed,
    which the duplicate check on the retry covers.
    """
    return is_retryable(exc) or isinstance(
        exc, (ConnectionClosedError, ReadTimeoutError, ConnectTimeoutError, SSLError)
    )


def _failure(exc: Exception) -> str:
    """The Data API error code, or the exception type when the SDK gave none."""
    if isinstance(exc, ClientError):
        return exc.response["Error"]["Code"]
    return type(exc).__name__


class AuroraSnapshotStorage:
    """One workflow session's snapshots in ``workflow_snapshots``.

    Args:
        client: The Data API client; in the Runtime its secret is meridian_workflow's.
            Reads and writes pin the traveler in their own transaction.
        session_id: The workflow thread. Keys outside it are refused.
        traveler_id: The traveler the lease claim authorized.
        execution_id: The execution holding the lease. None makes the storage
            read-only: a write is refused, because nothing fences it.
        worker_id: The process or Runtime session doing the work.
        on_write: Called with each write's duration in milliseconds. The time covers
            begin, traveler pin, statement and commit.
    """

    def __init__(
        self,
        client,
        *,
        session_id: str,
        traveler_id: str,
        execution_id: Optional[str],
        worker_id: Optional[str] = None,
        on_write: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._traveler_id = traveler_id
        self._execution_id = execution_id
        self._worker_id = worker_id
        self._on_write = on_write

    def _owned(self, key: str) -> str:
        parts = key.split("/")
        if len(parts) < 3 or parts[0] != "session" or parts[1] != self._session_id:
            raise StorageError(f"Key {key!r} is outside workflow session {self._session_id}")
        return key

    async def write(self, key: str, data: bytes) -> None:
        """Append one snapshot row while this execution still holds the thread.

        Raises:
            StorageError: The storage has no execution, the key is outside the session,
                the snapshot is over ``MAX_SNAPSHOT_BYTES``, or Aurora refused the write.
            ExecutionLeaseLostError: The execution no longer runs the thread or its lease
                lapsed; nothing was written.
        """
        if self._execution_id is None:
            raise StorageError(
                f"read-only storage for workflow session {self._session_id}: "
                "bind an execution before writing"
            )
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise StorageError(
                f"snapshot for {key!r} is {len(data)} bytes; the Data API refuses a result "
                f"over 1 MB, so the cap is {MAX_SNAPSHOT_BYTES} bytes. "
                "Reduce what the nodes return."
            )
        owned = self._owned(key)
        started = time.perf_counter()
        await self._write_with_retry(owned, data)
        if self._on_write is not None:
            self._on_write(round((time.perf_counter() - started) * 1000))

    async def _write_with_retry(self, owned: str, data: bytes) -> None:
        """Run ``_write_once`` again, from a fresh transaction, after a transient failure.

        A fence refusal (``ExecutionLeaseLostError``) is not an Aurora failure and is never
        retried. Each retry first checks whether an earlier attempt's commit landed.
        """
        deadline = time.monotonic() + WRITE_RETRY_BUDGET_SECONDS
        for attempt, delay in enumerate((*WRITE_RETRY_DELAYS, None), start=1):
            try:
                await self._write_once(owned, data, retry=attempt > 1)
                return
            except (ClientError, BotoCoreError) as exc:
                if delay is None or not _transient(exc) or time.monotonic() + delay >= deadline:
                    raise StorageError(f"writing {owned!r} failed: {_failure(exc)}") from exc
                logger.warning(
                    "key=<%s>, attempt=<%d>, error=<%s> | snapshot write failed; retrying in "
                    "%.1fs", owned, attempt, _failure(exc), delay,
                )
                await asyncio.sleep(delay)

    async def _write_once(self, owned: str, data: bytes, *, retry: bool) -> None:
        async with self._pinned() as tx:
            if retry and await self._already_saved(owned, data, tx):
                return
            rows = await self._client.execute(INSERT_SQL, (
                self._execution_id, self._session_id,
                owned, self._session_id, self._traveler_id,
                self._worker_id, data.decode("utf-8"),
            ), transaction_id=tx)
            if not rows:
                raise ExecutionLeaseLostError(
                    f"Execution {self._execution_id} no longer runs thread "
                    f"{self._session_id}, or its lease lapsed; its snapshot was not saved. "
                    "Re-read the saved journey."
                )

    async def _already_saved(self, owned: str, data: bytes, tx: str) -> bool:
        """Whether the newest row for ``owned`` is this execution's write of ``data``.

        A commit whose reply was lost may have landed, and inserting again would leave a
        second identical row that every count of the thread's snapshots would include.
        This execution is the thread's only writer while it holds the lease, so its own
        identical newest row means the lost attempt committed.
        """
        rows = await self._client.execute(NEWEST_SQL, (owned,), transaction_id=tx)
        if not rows or rows[0]["execution_id"] != self._execution_id:
            return False
        try:
            return json.loads(rows[0]["snapshot"]) == json.loads(data)
        except ValueError:
            return False

    async def read(self, key: str) -> Optional[bytes]:
        """Return the newest snapshot for ``key``, or None.

        Raises:
            StorageError: The key is outside the session, or Aurora refused the read.
        """
        return await self._read(key, check_writer=False)

    async def read_for_execution(self, key: str) -> Optional[bytes]:
        """Do not look past a newer execution to find a finished snapshot of our own."""
        return await self._read(key, check_writer=True)

    async def _read(self, key: str, *, check_writer: bool) -> Optional[bytes]:
        owned = self._owned(key)
        try:
            async with self._pinned() as tx:
                sql = NEWEST_SQL if check_writer else READ_SQL
                rows = await self._client.execute(sql, (owned,), transaction_id=tx)
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"reading {owned!r} failed: {_failure(exc)}") from exc
        if check_writer and (not rows or not self._execution_id
                             or rows[0]["execution_id"] != self._execution_id):
            return None
        return rows[0]["snapshot"].encode("utf-8") if rows else None

    @asynccontextmanager
    async def _pinned(self) -> AsyncIterator[str]:
        """A transaction in which RLS sees this storage's traveler.

        Snapshot statements skip scoped_session's grant check and audit row on
        purpose: the lease claim already ran both for this run, and an audit row
        per snapshot would bury the authorization evidence. The master role
        ignores the pin; meridian_workflow is bound by it.
        """
        tx = await begin_transaction_shielded(
            self._client.begin_transaction, self._client.rollback_transaction)
        committed = False

        def commit() -> None:
            nonlocal committed
            self._client.commit_transaction(tx)
            committed = True

        try:
            await self._client.execute(PIN_TRAVELER_SQL, (self._traveler_id,), transaction_id=tx)
            yield tx
            await run_blocking_shielded(commit)
        except BaseException:
            if not committed:
                try:
                    await run_blocking_shielded(self._client.rollback_transaction, tx)
                except Exception:
                    logger.exception("Failed to roll back snapshot transaction %s", tx)
            raise

    async def delete(self, key: str) -> None:
        """Refuse: the table is the run's history."""
        raise StorageError(f"workflow snapshots are append-only; refused to delete {key!r}")

    async def list(self, query: str = "") -> List[str]:
        """Return this session's keys that start with ``query``, sorted.

        Raises:
            StorageError: Aurora refused the read.
        """
        try:
            async with self._pinned() as tx:
                rows = await self._client.execute(
                    LIST_SQL, (self._session_id, _like_prefix(query)), transaction_id=tx)
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"listing {query!r} failed: {_failure(exc)}") from exc
        return [row["storage_key"] for row in rows]
