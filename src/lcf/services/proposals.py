"""Proposals: model output on its way to becoming content, or not.

This module is where DESIGN invariant I is enforced. Drafting writes `Proposal`
rows and nothing else — no revision, no content. Only `accept` appends a revision,
and only in response to a person. `reject` records the refusal, because what was
suggested and turned down is part of the document's history (DESIGN §14.1).

Revising lives here too, with the pins it is constrained by. A pin is meaningless
on its own — it exists to stop a rewrite moving a passage — so keeping it beside
`revise` rather than with the block it belongs to puts the constraint next to the
only thing that reads it.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.llm import calls
from lcf.llm.calls import draft_block, resolve_style
from lcf.llm.provider import LLMMalformed, LLMUnavailable
from lcf.models.tables import Block, BlockPin, Proposal, Section
from lcf.services import jobs
from lcf.services.doc_types import NotFound
from lcf.services.documents import Author, set_block
from lcf.services.documents import view as load_view


class Status:
    # A turn the author has started and the assistant has not answered yet. It
    # carries the remark and no value, so nothing can accept it.
    REQUESTED = "requested"
    PENDING = "pending"
    ACCEPTED = "accepted"
    ACCEPTED_EDITED = "accepted_edited"
    REJECTED = "rejected"
    # A later turn was written from this one, so it is no longer the live
    # candidate. The row stays, because the conversation is the record.
    SUPERSEDED = "superseded"
    FAILED = "failed"


@dataclass
class DraftOutcome:
    created: list[Proposal]
    gaps: list[dict[str, str]]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


@jobs.handler("draft_section")
async def draft_section_job(document_id: UUID, section_key: str | None, progress) -> dict:
    """Job entry point. Releases its DB session before calling the model."""
    key = str(section_key)
    async with db_session() as s:
        spec, view, spec_section = await _prepare_draft(s, document_id, key)
    wanted, results = await _run_draft_calls(
        view, spec, spec_section, only_empty=True, progress=progress
    )
    async with db_session() as s:
        outcome = await _persist_drafts(s, document_id, key, wanted, results)
    return {
        "proposals": len(outcome.created),
        "gaps": outcome.gaps,
        "errors": outcome.errors,
    }


async def _prepare_draft(session: AsyncSession, document_id: UUID, section_key: str):
    from lcf.services.documents import load

    _, spec = await load(session, document_id)
    view = await load_view(session, document_id)
    spec_section = spec.section(section_key)
    if spec_section is None:
        raise NotFound(f"no section {section_key!r}")
    return spec, view, spec_section


async def _run_draft_calls(view, spec, spec_section, *, only_empty: bool, progress=None):
    section_key = spec_section.key
    style = resolve_style(spec, spec_section)
    wanted = [
        b
        for b in spec_section.blocks
        if b.kind != "image_ref"  # nothing to draft until uploads exist
        and not (only_empty and view.block_value(section_key, b.key))
    ]

    # One call per block, run together: they are independent, and doing them in
    # sequence makes a section take as long as the sum of its blocks.
    limit = asyncio.Semaphore(settings().llm_concurrency)
    if progress is not None:
        await progress.start(len(wanted), "Reading what you supplied…")

    async def one(spec_block):
        async with limit:
            try:
                return await draft_block(view, spec_section, spec_block, style)
            finally:
                if progress is not None:
                    await progress.step(f"Drafted {spec_block.label}")

    results = await asyncio.gather(*(one(b) for b in wanted), return_exceptions=True)
    return wanted, results


async def _persist_drafts(
    session: AsyncSession,
    document_id: UUID,
    section_key: str,
    wanted: list,
    results: list,
) -> DraftOutcome:
    created: list[Proposal] = []
    gaps: list[dict[str, str]] = []
    errors: list[str] = []

    for spec_block, draft in zip(wanted, results, strict=True):
        if isinstance(draft, LLMUnavailable | LLMMalformed):
            logger.error("draft {}.{} failed: {}", section_key, spec_block.key, draft)
            errors.append(f"{spec_block.label}: {draft}")
            continue
        if isinstance(draft, BaseException):
            raise draft

        for gap in draft.gaps:
            gaps.append(
                {
                    "block": spec_block.label,
                    "block_key": spec_block.key,
                    "question": gap.question,
                    "why": gap.why,
                }
            )

        if not draft.has_content:
            continue  # honest empty: the gaps are the answer

        block = await _block_row(session, document_id, section_key, spec_block.key)
        proposal = Proposal(
            block_id=block.id,
            anchor=None,  # whole-block; span anchors arrive with the editor island
            proposed_value={"v": draft.value},
            rationale="; ".join(g.why for g in draft.gaps) or None,
            based_on=draft.based_on or None,
            confidence=draft.confidence,
            status=Status.PENDING,
        )
        session.add(proposal)
        created.append(proposal)

    await session.flush()
    return DraftOutcome(created, gaps, errors)


async def draft_section(
    session: AsyncSession,
    document_id: UUID,
    section_key: str,
    only_empty: bool = True,
    progress=None,
) -> DraftOutcome:
    """Draft a section, one narrow call per block.

    Nothing here writes content. Every call produces a pending proposal the author
    must act on, and gaps the author must answer.
    """
    spec, view, spec_section = await _prepare_draft(session, document_id, section_key)
    wanted, results = await _run_draft_calls(
        view, spec, spec_section, only_empty=only_empty, progress=progress
    )
    return await _persist_drafts(session, document_id, section_key, wanted, results)


class NotRevisable(Exception):
    """A block a conversation cannot be had about: the wrong kind, or still empty."""


async def pin(
    session: AsyncSession, document_id: UUID, section_key: str, block_key: str, quote: str
) -> BlockPin | None:
    """Settle a passage. Nothing is stored for a blank or duplicate selection."""
    quote = " ".join(quote.split())
    if not quote:
        return None
    block = await _block_row(session, document_id, section_key, block_key)
    existing = await session.scalars(select(BlockPin).where(BlockPin.block_id == block.id))
    for row in existing:
        if " ".join(row.quote.split()).casefold() == quote.casefold():
            return row
    row = BlockPin(block_id=block.id, quote=quote)
    session.add(row)
    await session.flush()
    return row


async def unpin(session: AsyncSession, pin_id: UUID) -> None:
    row = await session.get(BlockPin, pin_id)
    if row is not None:
        await session.delete(row)
        await session.flush()


async def pins_for(
    session: AsyncSession, document_id: UUID, section_key: str
) -> dict[str, list[BlockPin]]:
    """A section's pins, keyed by block key."""
    rows = await session.execute(
        select(Block.key, BlockPin)
        .join(Block, BlockPin.block_id == Block.id)
        .join(Section, Block.section_id == Section.id)
        .where(Section.document_id == document_id, Section.key == section_key)
        .order_by(BlockPin.created_at)
    )
    out: dict[str, list[BlockPin]] = {}
    for block_key, row in rows.all():
        out.setdefault(block_key, []).append(row)
    return out


async def request_revision(
    session: AsyncSession,
    document_id: UUID,
    section_key: str,
    block_key: str,
    remark: str,
    focus: str = "",
) -> Proposal:
    """Record what the author asked for, before any call is made.

    The remark is stored first for the reason intake stores a paste first: work
    the author has done must not be lost to a model that was unreachable. The row
    it creates is the turn the job then answers.
    """
    remark = remark.strip()
    if not remark:
        raise NotRevisable("there is nothing to ask for")

    _, spec = await _load(session, document_id)
    spec_section = spec.section(section_key)
    spec_block = spec_section.block(block_key) if spec_section else None
    if spec_block is None:
        raise NotFound(f"no block {section_key}.{block_key}")
    if str(spec_block.kind) == "image_ref":
        raise NotRevisable(f"{spec_block.label} holds images, which the assistant cannot rewrite")

    block = await _block_row(session, document_id, section_key, block_key)
    if await _open_turn_on(session, block.id) is not None:
        raise NotRevisable("the assistant is already working on this block")

    focus = " ".join(focus.split())
    turn = Proposal(
        block_id=block.id,
        proposed_value={"v": None},
        anchor={"focus": focus} if focus else None,
        remark=remark,
        status=Status.REQUESTED,
    )
    session.add(turn)
    await session.flush()
    return turn


@dataclass
class _ReviseInput:
    turn_id: UUID
    block_id: UUID
    section_key: str
    block_key: str
    spec: Any
    spec_section: Any
    spec_block: Any
    view: Any
    remark: str
    pins: list[str]
    previous: Any
    history: list[tuple[str, str]]
    focus: str


async def _prepare_revise(session: AsyncSession, turn_id: UUID) -> _ReviseInput:
    turn = await session.get(Proposal, turn_id)
    if turn is None:
        raise NotFound(f"no turn {turn_id}")

    block = await session.get(Block, turn.block_id)
    if block is None:
        raise NotFound(f"no block {turn.block_id}")
    section = await session.get(Section, block.section_id)
    if section is None:
        raise NotFound(f"no section {block.section_id}")
    document_id = section.document_id
    _, spec = await _load(session, document_id)
    spec_section = spec.section(section.key)
    spec_block = spec_section.block(block.key) if spec_section is not None else None
    if spec_section is None or spec_block is None:
        raise NotFound(f"no block {section.key}.{block.key}")
    view = await load_view(session, document_id)
    return _ReviseInput(
        turn_id=turn.id,
        block_id=block.id,
        section_key=section.key,
        block_key=block.key,
        spec=spec,
        spec_section=spec_section,
        spec_block=spec_block,
        view=view,
        remark=turn.remark or "",
        pins=[p.quote for p in await _pins_on(session, block.id)],
        previous=await _live_candidate(session, block.id, excluding=turn.id),
        history=await _history_on(session, block.id, excluding=turn.id),
        focus=(turn.anchor or {}).get("focus") or "",
    )


async def _call_revise(ctx: _ReviseInput, progress=None):
    if progress is not None:
        await progress.start(1, "Reading what is there…")
    revision = await calls.revise_block(
        ctx.view,
        ctx.spec_section,
        ctx.spec_block,
        resolve_style(ctx.spec, ctx.spec_section),
        remark=ctx.remark,
        pins=ctx.pins,
        previous=ctx.previous,
        history=ctx.history,
        focus=ctx.focus,
    )
    if progress is not None:
        await progress.step(f"Rewrote {ctx.spec_block.label}")
    return revision


async def _persist_revise(session: AsyncSession, ctx: _ReviseInput, revision) -> dict:
    turn = await session.get(Proposal, ctx.turn_id)
    if turn is None:
        raise NotFound(f"no turn {ctx.turn_id}")

    # An empty answer to a block that has content is the model declining — it
    # says why in `rationale` — not a request to clear the block. Proposed as it
    # came, Accept would wipe the block; the text being worked on is proposed
    # instead, which reads as "no change" beside the explanation.
    value = revision.value
    working_on = (
        ctx.previous
        if ctx.previous is not None
        else ctx.view.block_value(ctx.section_key, ctx.block_key)
    )
    if not revision.has_content and working_on:
        value = working_on
    turn.proposed_value = {"v": value}
    turn.rationale = revision.rationale or None
    # Left null: a rewrite does not report a confidence, because asking for one
    # cost a retry per call and the model answered 1.0 to everything
    # (`revise_response_schema`).
    # Whole-block output, so there is no span to anchor — what this records is
    # what the rewrite was held to, which changes as the author pins and unpins.
    anchor = {"focus": ctx.focus} if ctx.focus else {}
    if ctx.pins:
        anchor |= {"pins": ctx.pins, "moved": revision.moved}
    turn.anchor = anchor or None
    turn.status = Status.PENDING

    for other in await _pending_on(session, ctx.block_id):
        if other.id != turn.id:
            other.status = Status.SUPERSEDED
            other.decided_at = datetime.now(UTC)

    await session.flush()
    return {
        "block": ctx.spec_block.label,
        "moved": revision.moved,
        "errors": [],
    }


@jobs.handler("revise_block")
async def revise_block_job(document_id: UUID, scope: str | None, progress) -> dict:
    """Job entry point. `scope` is the turn the author opened; no DB session held across LLM."""
    turn_id = UUID(str(scope))
    try:
        async with db_session() as s:
            ctx = await _prepare_revise(s, turn_id)
        revision = await _call_revise(ctx, progress=progress)
        async with db_session() as s:
            outcome = await _persist_revise(s, ctx, revision)
    except (LLMUnavailable, LLMMalformed) as exc:
        logger.error("revise {} failed: {}", turn_id, exc)
        async with db_session() as s:
            turn = await s.get(Proposal, turn_id)
            if turn is not None and turn.status == Status.REQUESTED:
                # The reason rides beside `v` rather than in a column of its own,
                # the way a proposed answer carries its quote: it exists only for
                # a turn that produced nothing.
                turn.proposed_value = {"v": None, "error": str(exc)}
                turn.status = Status.FAILED
        return {"errors": [str(exc)], "moved": []}
    return outcome


async def revise(session: AsyncSession, turn_id: UUID, progress=None) -> dict:
    """Answer one turn: rewrite the block to the remark, holding its pins.

    The call is given the block's current content *and* the draft it last proposed,
    because the author edits the one and reads the other, and a remark may be about
    either. Producing an answer supersedes whatever was the live candidate — there
    is one draft in front of the author at a time, and the ones before it are the
    transcript rather than a queue of things to decide.
    """
    ctx = await _prepare_revise(session, turn_id)
    revision = await _call_revise(ctx, progress=progress)
    return await _persist_revise(session, ctx, revision)


async def turns_for(
    session: AsyncSession, document_id: UUID, section_key: str
) -> dict[str, list[Proposal]]:
    """The conversation about each block, oldest first — remarks and their answers."""
    rows = await _proposals(session, document_id, section_key)
    out: dict[str, list[Proposal]] = {}
    for block_key, proposal in rows:
        if proposal.remark:
            out.setdefault(block_key, []).append(proposal)
    return out


async def open_turn(
    session: AsyncSession, document_id: UUID, section_key: str
) -> tuple[str, Proposal] | None:
    """The turn the assistant is still answering in this section, if there is one."""
    rows = await _proposals(session, document_id, section_key, Status.REQUESTED)
    return rows[-1] if rows else None


async def pending_for(session: AsyncSession, document_id: UUID, section_key: str):
    """Pending proposals for a section, keyed by block key."""
    rows = await _proposals(session, document_id, section_key, Status.PENDING)
    out: dict[str, list[Proposal]] = {}
    for block_key, proposal in rows:
        out.setdefault(block_key, []).append(proposal)
    return out


#: Statuses the decision log reports on. A `requested` turn has not been decided
#: and a `failed` one never produced anything to decide about.
DECIDED = (Status.ACCEPTED, Status.ACCEPTED_EDITED, Status.REJECTED, Status.SUPERSEDED)


async def decided_for(session: AsyncSession, document_id: UUID, section_key: str):
    """Everything already accepted, rejected or overtaken — the decision log."""
    rows = await _proposals(session, document_id, section_key)
    return [(block_key, p) for block_key, p in rows if p.status in DECIDED]


async def accept(
    session: AsyncSession,
    proposal_id: UUID,
    edited_value: Any = None,
    actor: str = "local",
    *,
    document_id: UUID | None = None,
) -> None:
    """Turn a proposal into content. The only path by which model output is written."""
    proposal = await session.get(Proposal, proposal_id)
    if proposal is None:
        raise NotFound(f"no proposal {proposal_id}")
    block = await session.get(Block, proposal.block_id)
    if block is None:
        raise NotFound(f"no block {proposal.block_id}")
    section = await session.get(Section, block.section_id)
    if section is None:
        raise NotFound(f"no section {block.section_id}")
    if document_id is not None and section.document_id != document_id:
        raise NotFound(f"no proposal {proposal_id}")
    if proposal.status != Status.PENDING:
        return  # already decided; accepting twice must not append twice
    if edited_value is not None and same_value(edited_value, proposal.proposed_value["v"]):
        edited_value = None
    edited = edited_value is not None
    value = edited_value if edited else proposal.proposed_value["v"]

    await set_block(
        session,
        section.document_id,
        section.key,
        block.key,
        value,
        author=Author.LLM_ACCEPTED_EDITED if edited else Author.LLM_ACCEPTED,
        actor=actor,
        proposal_id=proposal.id,
    )
    proposal.status = Status.ACCEPTED_EDITED if edited else Status.ACCEPTED
    proposal.decided_at = datetime.now(UTC)
    proposal.decided_by = actor
    await session.flush()


def same_value(a: Any, b: Any) -> bool:
    """Equal once blanks are ignored.

    A draft accepted from a form comes back through the form: a field the draft
    left out returns as an empty string, a number as text. That is the draft
    unchanged, and recording it as edited would make the record say the author
    changed something they did not.
    """

    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if plain(v) not in ("", None, [], {})}
        if isinstance(value, list):
            return [plain(v) for v in value if plain(v) not in ("", None, [], {})]
        if isinstance(value, bool) or value is None:
            return value
        return " ".join(str(value).split())

    def blank(value: Any) -> Any:
        value = plain(value)
        return None if value in ("", None, [], {}) else value

    return blank(a) == blank(b)


async def reject(
    session: AsyncSession,
    proposal_id: UUID,
    actor: str = "local",
    *,
    document_id: UUID | None = None,
) -> None:
    """Refuse a proposal. The row stays — it is part of the record."""
    proposal = await session.get(Proposal, proposal_id)
    if proposal is None:
        raise NotFound(f"no proposal {proposal_id}")
    if document_id is not None:
        block = await session.get(Block, proposal.block_id)
        section = await session.get(Section, block.section_id) if block is not None else None
        if section is None or section.document_id != document_id:
            raise NotFound(f"no proposal {proposal_id}")
    if proposal.status != Status.PENDING:
        return
    proposal.status = Status.REJECTED
    proposal.decided_at = datetime.now(UTC)
    proposal.decided_by = actor
    await session.flush()


async def _load(session: AsyncSession, document_id: UUID):
    from lcf.services.documents import load

    return await load(session, document_id)


async def _pins_on(session: AsyncSession, block_id: UUID) -> list[BlockPin]:
    return list(
        await session.scalars(
            select(BlockPin).where(BlockPin.block_id == block_id).order_by(BlockPin.created_at)
        )
    )


async def _pending_on(session: AsyncSession, block_id: UUID) -> list[Proposal]:
    return list(
        await session.scalars(
            select(Proposal).where(Proposal.block_id == block_id, Proposal.status == Status.PENDING)
        )
    )


_OUTCOMES = {
    Status.ACCEPTED: "the author accepted it",
    Status.ACCEPTED_EDITED: "the author accepted it",
    Status.REJECTED: "the author declined it",
    Status.SUPERSEDED: "the author asked for another change instead",
}


async def _history_on(
    session: AsyncSession, block_id: UUID, excluding: UUID, keep: int = 6
) -> list[tuple[str, str]]:
    """Earlier remarks on a block and what became of each answer, oldest first."""
    rows = await session.scalars(
        select(Proposal)
        .where(
            Proposal.block_id == block_id,
            Proposal.remark.is_not(None),
            Proposal.id != excluding,
            Proposal.status.in_(tuple(_OUTCOMES)),
        )
        .order_by(Proposal.created_at)
    )
    return [(p.remark, _OUTCOMES[p.status]) for p in rows if p.remark is not None][-keep:]


async def _open_turn_on(session: AsyncSession, block_id: UUID) -> Proposal | None:
    return await session.scalar(
        select(Proposal).where(Proposal.block_id == block_id, Proposal.status == Status.REQUESTED)
    )


async def _live_candidate(
    session: AsyncSession, block_id: UUID, excluding: UUID | None = None
) -> Any:
    """The draft the author is looking at but has not accepted, if there is one."""
    query = (
        select(Proposal)
        .where(Proposal.block_id == block_id, Proposal.status == Status.PENDING)
        .order_by(Proposal.created_at.desc())
    )
    if excluding is not None:
        query = query.where(Proposal.id != excluding)
    row = await session.scalar(query.limit(1))
    return None if row is None else row.proposed_value.get("v")


async def _block_row(
    session: AsyncSession, document_id: UUID, section_key: str, block_key: str
) -> Block:
    row = await session.scalar(
        select(Block)
        .join(Section, Block.section_id == Section.id)
        .where(
            Section.document_id == document_id,
            Section.key == section_key,
            Block.key == block_key,
        )
    )
    if row is None:
        raise NotFound(f"no block {section_key}.{block_key}")
    return row


async def _proposals(
    session: AsyncSession, document_id: UUID, section_key: str, status: str | None = None
) -> list[tuple[str, Proposal]]:
    query = (
        select(Block.key, Proposal)
        .join(Block, Proposal.block_id == Block.id)
        .join(Section, Block.section_id == Section.id)
        .where(Section.document_id == document_id, Section.key == section_key)
        .order_by(Proposal.created_at)
    )
    if status is not None:
        query = query.where(Proposal.status == status)
    return [(row[0], row[1]) for row in (await session.execute(query)).all()]
