"""Background work.

A job is a row, so progress survives the request that started it, the browser
that was watching it, and (later) the process that ran it. v1 executes jobs
in-process as asyncio tasks; the table is what makes a separate worker a
deployment choice rather than a rewrite.

Each job gets its own database session. It outlives the request, so it must not
borrow the request's transaction.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from loguru import logger
from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import DatabaseError

from lcf.core.db import session
from lcf.models.tables import BlockMessage, EvidenceSource, Job, Proposal

# Handlers registered by kind. A job's payload is its document and scope, so the
# signature stays the same for every kind of work.
Handler = Callable[[Any, str | None, "Progress"], Awaitable[dict[str, Any]]]
_handlers: dict[str, Handler] = {}

# Tasks are kept only so the event loop does not garbage-collect a running one.
_running: set[asyncio.Task] = set()


def handler(kind: str):
    def register(fn: Handler) -> Handler:
        _handlers[kind] = fn
        return fn

    return register


class Progress:
    """Reports how far along a job is, straight into its row.

    These writes commit on their own, separately from the work they describe —
    a progress bar nobody can read until the job finishes is not a progress bar.
    That makes them the one write in a job that must never be able to fail the
    work: on Turso a tick that meets another uncommitted write to the job row
    fails at once with a write-write conflict rather than waiting for it.
    Dropping the tick is the right trade — the work survives and the bar moves
    late.

    The count is kept rather than lost, so a bar that stalls under contention
    catches up on the next tick that lands instead of finishing short. That makes
    the step number a poor witness to whether anything went wrong, which is what
    `dropped` is for: it is zero on a job whose every tick landed, and a test
    asserting on it is really asserting that no transaction was held across a
    model call.
    """

    def __init__(self, job_id: UUID):
        self.job_id = job_id
        self.dropped = 0

    async def start(self, total: int, message: str = "") -> None:
        self.dropped = 0
        try:
            await _update(self.job_id, status="running", step=0, total=total, message=message)
        except DatabaseError as exc:
            self.dropped += 1
            logger.warning("job {}: could not record the start ({})", self.job_id, exc)

    async def step(self, message: str = "") -> None:
        try:
            async with session() as s:
                job = await s.get(Job, self.job_id)
                if job is not None:
                    job.step += 1 + self.dropped
                    job.message = message or job.message
            self.dropped = 0
        except DatabaseError as exc:
            self.dropped += 1
            logger.warning("job {}: progress tick dropped ({})", self.job_id, exc)


async def enqueue(
    kind: str, document_id: UUID | None = None, scope: str | None = None, *, dedupe: bool = True
) -> Job:
    """Create the job row and start it. Returns as soon as the row exists.

    When `dedupe` is true and a scoped job of the same `(kind, document_id, scope)`
    is already queued or running, returns that row instead of starting a second
    copy of the same work.
    """
    async with session() as s:
        if dedupe and (document_id is not None or scope is not None):
            existing_query = select(Job).where(
                Job.kind == kind,
                Job.status.in_(("queued", "running")),
            )
            existing_query = (
                existing_query.where(Job.document_id == document_id)
                if document_id is not None
                else existing_query.where(Job.document_id.is_(None))
            )
            existing_query = (
                existing_query.where(Job.scope == scope)
                if scope is not None
                else existing_query.where(Job.scope.is_(None))
            )
            existing = await s.scalar(existing_query.order_by(Job.created_at.desc()).limit(1))
            if existing is not None:
                return existing

        job = Job(kind=kind, document_id=document_id, scope=scope, status="queued")
        s.add(job)
        await s.flush()
        job_id = job.id
        detached = job

    task = asyncio.create_task(_run(job_id, kind, document_id, scope))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return detached


async def shutdown() -> None:
    """Cancel and wait for in-process jobs on this loop before the DB pool closes."""
    loop = asyncio.get_running_loop()
    tasks = [task for task in list(_running) if task.get_loop() is loop]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# What a job is called where someone reads it, rather than where it is dispatched.
_TITLES = {
    "draft_section": "Drafted a section",
    "revise_block": "Rewrote a block",
    "discuss_block": "Discussed a block",
    "intake": "Sorted pasted material",
    "assess": "Ran the quality gate",
    "parse_source": "Read a file",
    "extract": "Searched the pile",
    "caption_assets": "Described images",
}


async def _run(job_id: UUID, kind: str, document_id: UUID | None, scope: str | None) -> None:
    from lcf.services import events

    progress = Progress(job_id)
    started = time.monotonic()

    def took() -> dict[str, Any]:
        return {"duration_ms": int((time.monotonic() - started) * 1000), "job": kind}

    title = _TITLES.get(kind, kind.replace("_", " ").capitalize())
    # Intake scopes itself by evidence id, which says nothing to a reader. Only
    # a scope short enough to be a section key earns a place in the summary.
    where = f": {scope}" if scope and len(scope) < 40 and "-" not in scope else ""
    try:
        result = await _handlers[kind](document_id, scope, progress)
        # The last progress message is kept: it says what the job was doing when
        # it finished, which is worth having when reading a row back later.
        await _update(job_id, status="succeeded", result=result, finished_at=datetime.now(UTC))
        await events.record(
            "job.finished",
            f"{title}{where}",
            category="job",
            document_id=document_id,
            meta=took() | (result or {}),
        )
        await _rotate_the_log()
    except asyncio.CancelledError:
        try:
            await _update(job_id, status="failed", error="cancelled", finished_at=datetime.now(UTC))
            await events.record(
                "job.cancelled",
                f"{title}{where} was cancelled",
                category="job",
                ok=False,
                document_id=document_id,
                meta=took(),
            )
        except Exception as exc:  # noqa: BLE001 — never swallow cancellation on shutdown
            logger.warning("job {}: could not record cancellation ({})", job_id, exc)
        raise
    except Exception as exc:  # noqa: BLE001 — top-level job boundary records any failure
        logger.exception("job {} ({}) failed", job_id, kind)
        await _update(
            job_id,
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
            finished_at=datetime.now(UTC),
        )
        await events.record(
            "job.failed",
            f"{title}{where} failed: {type(exc).__name__}: {exc}",
            category="job",
            ok=False,
            document_id=document_id,
            meta=took(),
        )
        await _rotate_the_log()


async def _rotate_the_log() -> None:
    """Trim the event log, here because this is what fills it.

    A job is where events arrive in bulk — a drafting run writes one per block —
    so rotating after one couples the bound to the growth rather than to a timer
    nobody installed or an admin page nobody opens. In its own session and
    swallowing its own errors, like every other piece of bookkeeping: a log that
    cannot be trimmed must not fail the work it was recording.
    """
    from lcf.services import events

    try:
        async with session() as s:
            dropped = await events.prune(s)
        if dropped:
            logger.info("event log rotated, {} rows dropped", dropped)
    except Exception as exc:  # noqa: BLE001 — bookkeeping never breaks the work
        logger.warning("could not rotate the event log: {}", exc)


async def get(job_id: UUID) -> Job | None:
    async with session() as s:
        return await s.get(Job, job_id)


async def latest_for(
    document_id: UUID, scope: str | None = None, *, kind: str | None = None
) -> Job | None:
    """The most recent job for a document, optionally narrowed to a scope or kind."""
    async with session() as s:
        query = select(Job).where(Job.document_id == document_id)
        if scope is not None:
            query = query.where(Job.scope == scope)
        if kind is not None:
            query = query.where(Job.kind == kind)
        return await s.scalar(query.order_by(Job.created_at.desc()).limit(1))


async def latest_for_scope(scope: str, kind: str | None = None) -> Job | None:
    """The most recent job for something that is not a document.

    The evidence desk's work belongs to a case, and a case is not a document, so
    those jobs carry the case id in `scope` with a null `document_id`. That needed
    no schema change and keeps one job table — and one progress card — for the
    whole application.
    """
    async with session() as s:
        query = select(Job).where(Job.scope == scope, Job.document_id.is_(None))
        if kind is not None:
            query = query.where(Job.kind == kind)
        return await s.scalar(query.order_by(Job.created_at.desc()).limit(1))


async def running_for_scope(scope: str, kind: str | None = None) -> Job | None:
    """The job somebody is waiting on, or nothing.

    Separate from `latest_for_scope` because the two answer different questions:
    *what happened last* and *is something happening now*. Parsing several
    dropped files queues several jobs at once, so "the latest" is routinely a
    finished one while another is still going.
    """
    async with session() as s:
        query = select(Job).where(
            Job.scope == scope,
            Job.document_id.is_(None),
            Job.status.in_(("queued", "running")),
        )
        if kind is not None:
            query = query.where(Job.kind == kind)
        return await s.scalar(query.order_by(Job.created_at.desc()).limit(1))


async def running_for_any(scopes: list[str], kind: str | None = None) -> Job | None:
    """The job somebody is waiting on, across several scopes.

    Parsing is queued per *file*, because eight files should parse concurrently
    and one unreadable PDF among them should fail alone. The panel that reports
    on them is per *case*, so it has to ask about all of its sources at once —
    asking about the case id finds nothing, since no job was ever filed under it.
    """
    if not scopes:
        return None
    async with session() as s:
        query = select(Job).where(
            Job.scope.in_(scopes),
            Job.document_id.is_(None),
            Job.status.in_(("queued", "running")),
        )
        if kind is not None:
            query = query.where(Job.kind == kind)
        return await s.scalar(query.order_by(Job.created_at).limit(1))


async def _update(job_id: UUID, **fields: Any) -> None:
    async with session() as s:
        job = await s.get(Job, job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)


INTERRUPTED = "Interrupted: the server restarted while this was running. Ask again."


async def recover() -> dict[str, int]:
    """Close off work a previous process was doing when it stopped.

    Jobs run inside the server, so a restart kills them without a word, and what
    they left half-done would otherwise wait forever: a progress card that never
    finishes, a remark that blocks the next one, a file that never parses. Only
    safe at startup, when nothing in this process can be running yet.
    """
    now = datetime.now(UTC)
    async with session() as s:
        jobs = await s.execute(
            update(Job)
            .where(Job.status.in_(("queued", "running")))
            .values(status="failed", error=INTERRUPTED, finished_at=now)
        )
        turns = await s.execute(
            update(Proposal)
            .where(Proposal.status == "requested")
            .values(status="failed", proposed_value={"v": None, "error": INTERRUPTED})
        )
        sources = await s.execute(
            update(EvidenceSource)
            .where(EvidenceSource.status == "queued")
            .values(status="failed", error=INTERRUPTED)
        )
        # A reply cut off mid-stream keeps what it had written, marked as cut off.
        replies = 0
        for row in await s.scalars(select(BlockMessage).where(BlockMessage.status == "writing")):
            replies += 1
            if row.content.strip():
                row.content += "\n\n*(cut off: the server restarted)*"
                row.status = "done"
            else:
                row.content = INTERRUPTED
                row.status = "failed"
    counts = {
        "jobs": cast(CursorResult[Any], jobs).rowcount or 0,
        "turns": cast(CursorResult[Any], turns).rowcount or 0,
        "sources": cast(CursorResult[Any], sources).rowcount or 0,
        "replies": replies,
    }
    if any(counts.values()):
        logger.warning("closed off interrupted work: {}", counts)
    return counts
