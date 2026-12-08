"""Intake: the front door of the whole flow.

The author pastes whatever they have — a complaint email, meeting notes,
measurements — and the app does two things with it and nothing else. It files
passages under the sections they belong to, and it proposes answers to the
questions those sections ask, each one carrying the words it came from.

Both are pointers into the author's own material. The paste is stored verbatim
and never edited; a mapping quotes it; a proposed answer quotes it and waits to
be confirmed. Nothing here writes content, and nothing here counts as an answer
until a person has looked at it (DESIGN §6.1, invariant I).

The worst thing a bad mapping can do, then, is file a real sentence under the
wrong heading — visible, and one click from irrelevant. That is what makes this
safe to run automatically on a paste.
"""

import asyncio
import re
from dataclasses import dataclass, field
from uuid import UUID

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.ingest.split import split_text
from lcf.llm.calls import Assignment, map_evidence_to_sections, prefill_answers
from lcf.llm.provider import LLMMalformed, LLMUnavailable
from lcf.llm.quoting import quoted_from
from lcf.models.tables import Answer, EvidenceItem, EvidenceLink, Section
from lcf.services import jobs
from lcf.services.doc_types import NotFound
from lcf.services.documents import ANSWER_PROPOSED, load, set_answers

# How many parts' worth of text a section's answers are proposed from: the parts
# its passages came from, up to this many.
PREFILL_PARTS = 3


@dataclass
class SectionIntake:
    key: str
    title: str
    passages: list[str] = field(default_factory=list)
    prefilled: list[str] = field(default_factory=list)


@dataclass
class IntakeOutcome:
    sections: list[SectionIntake]
    discarded: int = 0
    unplaced: int = 0
    # How the paste was read: in how many parts, in how many of them the passage
    # ceiling was reached, and how much was left unread past the last part.
    parts: int = 1
    full_parts: int = 0
    ceiling: int = 0
    unread: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def placed(self) -> int:
        return sum(len(s.passages) for s in self.sections)

    def as_result(self) -> dict:
        """The job row's result. Read back by the page that reports the outcome."""
        return {
            "sections": [
                {
                    "key": s.key,
                    "title": s.title,
                    "passages": s.passages,
                    "prefilled": s.prefilled,
                }
                for s in self.sections
            ],
            "placed": self.placed,
            "discarded": self.discarded,
            "unplaced": self.unplaced,
            "parts": self.parts,
            "full_parts": self.full_parts,
            "ceiling": self.ceiling,
            "unread": self.unread,
            "errors": self.errors,
        }


async def record(session: AsyncSession, document_id: UUID, text: str) -> EvidenceItem:
    """Store a paste, exactly as it arrived."""
    body = text.strip()
    if not body:
        raise ValueError("nothing was pasted")
    item = EvidenceItem(document_id=document_id, kind="text", text=body)
    session.add(item)
    await session.flush()
    return item


@jobs.handler("intake")
async def intake_job(document_id: UUID, scope: str | None, progress) -> dict:
    """Job entry point. Releases its DB session before calling the model."""
    item_id = UUID(str(scope))
    async with db_session() as s:
        spec, text = await _prepare_intake(s, document_id, item_id)
    work = await _run_intake_calls(spec, text, progress=progress)
    async with db_session() as s:
        outcome = await _persist_intake(s, document_id, item_id, work)
    return outcome.as_result()


@dataclass
class _IntakeWork:
    outcome: IntakeOutcome
    assignments: list[tuple[int, Assignment]]
    mean_confidence: float
    proposed: list[tuple[SectionIntake, list]]


async def _prepare_intake(session: AsyncSession, document_id: UUID, item_id: UUID):
    _, spec = await load(session, document_id)
    item = await session.get(EvidenceItem, item_id)
    if item is None or item.document_id != document_id:
        raise NotFound(f"no evidence item {item_id} on this document")
    return spec, item.text or ""


async def _run_intake_calls(spec, text: str, progress=None) -> _IntakeWork:
    s = settings()
    parts = split_text(text, s.intake_chunk_chars, s.intake_chunk_tolerance)
    unread = sum(len(p) for p in parts[s.intake_max_parts :])
    parts = parts[: s.intake_max_parts]
    if progress is not None:
        await progress.start(len(parts) + len(spec.sections), "Reading what you pasted…")

    # One call per part, run together: each sees a piece it can read thoroughly,
    # and each has its own share of the passage ceiling.
    limit = asyncio.Semaphore(s.llm_concurrency)

    async def read(i: int, part: str):
        async with limit:
            try:
                return await map_evidence_to_sections(spec, part)
            finally:
                if progress is not None:
                    label = f"part {i + 1} of {len(parts)}" if len(parts) > 1 else "your text"
                    await progress.step(f"Sorted {label}")

    mapped = await asyncio.gather(
        *(read(i, p) for i, p in enumerate(parts)), return_exceptions=True
    )
    if mapped and all(isinstance(m, BaseException) for m in mapped):
        first = mapped[0]
        if isinstance(first, BaseException):
            raise first

    errors: list[str] = []
    assignments: list[tuple[int, Assignment]] = []
    seen: set[tuple[str, str]] = set()
    discarded = unplaced = full = ceiling = 0
    confidence: list[float] = []
    for i, mapping in enumerate(mapped):
        if isinstance(mapping, LLMUnavailable | LLMMalformed):
            errors.append(f"Part {i + 1} of {len(parts)} could not be sorted: {mapping}")
            continue
        if isinstance(mapping, BaseException):
            raise mapping
        discarded += mapping.discarded
        unplaced += mapping.unplaced
        full += mapping.full
        ceiling = mapping.ceiling
        if mapping.assignments:
            confidence.append(mapping.confidence)
        for assignment in mapping.assignments:
            # A passage near a cut can be read from both sides of it.
            key = (assignment.section_key, " ".join(assignment.quote.split()).casefold())
            if key not in seen:
                seen.add(key)
                assignments.append((i, assignment))
    mean_confidence = sum(confidence) / len(confidence) if confidence else 0.0

    by_section: dict[str, list[str]] = {}
    from_parts: dict[str, list[int]] = {}
    for i, assignment in assignments:
        by_section.setdefault(assignment.section_key, []).append(assignment.quote)
        if i not in from_parts.setdefault(assignment.section_key, []):
            from_parts[assignment.section_key].append(i)
    context = {
        key: "\n\n".join(parts[i] for i in sorted(found)[:PREFILL_PARTS])
        for key, found in from_parts.items()
    }

    outcome = IntakeOutcome(
        sections=[
            SectionIntake(key, spec.section(key).title if spec.section(key) else key, quotes)
            for key, quotes in by_section.items()
        ],
        discarded=discarded,
        unplaced=unplaced,
        parts=len(parts),
        full_parts=full,
        ceiling=ceiling,
        unread=unread,
        errors=errors,
    )
    # Ordered as the spec declares, not as the model happened to answer.
    order = {key: i for i, key in enumerate(spec.section_keys)}
    outcome.sections.sort(key=lambda s: order.get(s.key, 0))

    proposed = await _call_prefill(spec, outcome, by_section, context, progress)
    return _IntakeWork(outcome, assignments, mean_confidence, proposed)


async def _call_prefill(
    spec,
    outcome: IntakeOutcome,
    by_section: dict[str, list[str]],
    context: dict[str, str],
    progress,
) -> list[tuple[SectionIntake, list]]:
    """Propose answers, one call per section that received material."""
    targets = [s for s in outcome.sections if spec.section(s.key) and spec.section(s.key).questions]
    if not targets:
        return []

    limit = asyncio.Semaphore(settings().llm_concurrency)

    async def one(entry: SectionIntake):
        async with limit:
            try:
                passages = "\n\n".join(by_section[entry.key])
                return await prefill_answers(spec.section(entry.key), passages, context[entry.key])
            finally:
                if progress is not None:
                    await progress.step(f"Read {entry.title}")

    results = await asyncio.gather(*(one(e) for e in targets), return_exceptions=True)
    proposed_list: list[tuple[SectionIntake, list]] = []
    for entry, proposed in zip(targets, results, strict=True):
        if isinstance(proposed, LLMUnavailable | LLMMalformed):
            logger.error("prefill {} failed: {}", entry.key, proposed)
            outcome.errors.append(f"{entry.title}: {proposed}")
            continue
        if isinstance(proposed, BaseException):
            raise proposed
        proposed_list.append((entry, proposed))
    return proposed_list


async def _persist_intake(
    session: AsyncSession, document_id: UUID, item_id: UUID, work: _IntakeWork
) -> IntakeOutcome:
    already = await _answered_by_a_person(session, document_id)
    for entry, proposed in work.proposed:
        # An answer a person gave is never overwritten by one the model derived.
        values = {
            p.question_key: p.value
            for p in proposed
            if p.question_key not in already.get(entry.key, set())
        }
        if not values:
            continue
        quotes = {p.question_key: p.quote for p in proposed if p.question_key in values}
        await set_answers(
            session, document_id, entry.key, values, source=ANSWER_PROPOSED, quotes=quotes
        )
        entry.prefilled = sorted(values)

    for _, assignment in work.assignments:
        session.add(
            EvidenceLink(
                evidence_id=item_id,
                section_key=assignment.section_key,
                quote=assignment.quote,
                why=assignment.why or None,
                confidence=work.mean_confidence,
            )
        )
    await session.flush()

    logger.info(
        "intake {}: {} passage(s) placed, {} discarded",
        document_id,
        work.outcome.placed,
        work.outcome.discarded,
    )
    return work.outcome


async def distribute(
    session: AsyncSession, document_id: UUID, item_id: UUID, progress=None
) -> IntakeOutcome:
    """Map one evidence item across the sections, then prefill what it answers."""
    spec, text = await _prepare_intake(session, document_id, item_id)
    work = await _run_intake_calls(spec, text, progress=progress)
    return await _persist_intake(session, document_id, item_id, work)


async def _answered_by_a_person(session: AsyncSession, document_id: UUID) -> dict[str, set[str]]:
    rows = await session.execute(
        select(Section.key, Answer.question_key)
        .join(Answer, Answer.section_id == Section.id)
        .where(Section.document_id == document_id, Answer.source == "user")
    )
    out: dict[str, set[str]] = {}
    for section_key, question_key in rows.all():
        out.setdefault(section_key, set()).add(question_key)
    return out


async def items(session: AsyncSession, document_id: UUID) -> list[EvidenceItem]:
    """Everything the author has pasted, newest first."""
    return list(
        await session.scalars(
            select(EvidenceItem)
            .where(EvidenceItem.document_id == document_id)
            .order_by(EvidenceItem.created_at.desc())
        )
    )


async def links_for(
    session: AsyncSession, document_id: UUID, section_key: str
) -> list[EvidenceLink]:
    """The passages filed under one section, for the working surface."""
    return list(
        await session.scalars(
            select(EvidenceLink)
            .join(EvidenceItem, EvidenceLink.evidence_id == EvidenceItem.id)
            .where(EvidenceItem.document_id == document_id)
            .where(EvidenceLink.section_key == section_key)
            .order_by(EvidenceLink.created_at)
        )
    )


# --- what came of a paste, for the author to read ------------------------------


@dataclass
class FiledAnswer:
    key: str
    question: str
    value: object
    confirmed: bool


@dataclass
class FiledSection:
    key: str
    title: str
    n: int
    passages: list[EvidenceLink] = field(default_factory=list)
    answers: list[FiledAnswer] = field(default_factory=list)
    # Per passage, the question keys whose answers were read from it.
    answered: dict[UUID, list[str]] = field(default_factory=dict)


@dataclass
class PasteDigest:
    item: EvidenceItem
    sections: list[FiledSection]
    # (start, end, section number) over the item's text, for marking what was used.
    spans: list[tuple[int, int, int]] = field(default_factory=list)

    @property
    def passages(self) -> int:
        return sum(len(s.passages) for s in self.sections)

    @property
    def answers(self) -> int:
        return sum(len(s.answers) for s in self.sections)


def _span(quote: str, text: str) -> tuple[int, int] | None:
    """Where a quote sits in the paste, tolerating reflowed whitespace and the
    `>` of a quoted mail, which a quote drops and the paste keeps."""
    words = [re.escape(w) for w in quote.split() if w != ">"]
    if not words:
        return None
    found = re.search(r"[\s>]+".join(words), text, re.IGNORECASE)
    return (found.start(), found.end()) if found else None


async def digests(session: AsyncSession, document_id: UUID) -> list[PasteDigest]:
    """Every paste, newest first, with what was filed from it and what it answered.

    An answer is attributed to the paste its quote comes from, and only while it
    still carries that quote: one the author retyped is theirs, not the paste's.
    """
    _, spec = await load(session, document_id)
    order = {key: i for i, key in enumerate(spec.section_keys)}
    pasted = await items(session, document_id)
    links = list(
        await session.scalars(
            select(EvidenceLink)
            .join(EvidenceItem, EvidenceLink.evidence_id == EvidenceItem.id)
            .where(EvidenceItem.document_id == document_id)
            .order_by(EvidenceLink.created_at)
        )
    )
    answer_rows = (
        await session.execute(
            select(Section.key, Answer)
            .join(Answer, Answer.section_id == Section.id)
            .where(Section.document_id == document_id)
        )
    ).all()

    claimed: set[UUID] = set()
    out: list[PasteDigest] = []
    for item in pasted:
        text = item.text or ""
        by_key: dict[str, FiledSection] = {}

        def section(key: str, by_key: dict[str, FiledSection] = by_key) -> FiledSection:
            if key not in by_key:
                spec_section = spec.section(key)
                by_key[key] = FiledSection(
                    key, spec_section.title if spec_section else key, order.get(key, 99) + 1
                )
            return by_key[key]

        for link in links:
            if link.evidence_id == item.id:
                section(link.section_key).passages.append(link)
        for key, answer in answer_rows:
            quote = (answer.value or {}).get("quote")
            if not quote or answer.id in claimed or not quoted_from(quote, text):
                continue
            claimed.add(answer.id)
            for link in by_key.get(key, FiledSection(key, "", 0)).passages:
                if quoted_from(quote, link.quote):
                    by_key[key].answered.setdefault(link.id, []).append(answer.question_key)
            spec_section = spec.section(key)
            question = spec_section.question(answer.question_key) if spec_section else None
            section(key).answers.append(
                FiledAnswer(
                    answer.question_key,
                    question.prompt if question else answer.question_key,
                    answer.value.get("v"),
                    answer.source != ANSWER_PROPOSED,
                )
            )
        filed = sorted(by_key.values(), key=lambda s: s.n)
        for s in filed:
            sec = spec.section(s.key)
            asked = [q.key for q in sec.questions] if sec is not None else []
            s.answers.sort(key=lambda a: asked.index(a.key) if a.key in asked else 99)
        spans = []
        for s in filed:
            for link in s.passages:
                found = _span(link.quote, text)
                if found:
                    spans.append((*found, s.n))
        out.append(PasteDigest(item, filed, sorted(spans)))
    return out


@dataclass
class FiledHere:
    link: EvidenceLink
    pasted_at: object
    answered: list[tuple[str, str]]


async def filed_here(session: AsyncSession, document_id: UUID, section_key: str) -> list[FiledHere]:
    """The passages under one section, with where they came from and what the
    section's proposed or confirmed answers were read from them."""
    _, spec = await load(session, document_id)
    spec_section = spec.section(section_key)
    rows = (
        await session.execute(
            select(EvidenceLink, EvidenceItem.created_at)
            .join(EvidenceItem, EvidenceLink.evidence_id == EvidenceItem.id)
            .where(EvidenceItem.document_id == document_id)
            .where(EvidenceLink.section_key == section_key)
            .order_by(EvidenceLink.created_at)
        )
    ).all()
    answers = list(
        await session.scalars(
            select(Answer)
            .join(Section, Answer.section_id == Section.id)
            .where(Section.document_id == document_id, Section.key == section_key)
        )
    )
    out = []
    for link, pasted_at in rows:
        answered = []
        for answer in answers:
            quote = (answer.value or {}).get("quote")
            if quote and quoted_from(quote, link.quote):
                question = spec_section.question(answer.question_key) if spec_section else None
                answered.append(
                    (answer.question_key, question.prompt if question else answer.question_key)
                )
        out.append(FiledHere(link, pasted_at, answered))
    return out


async def unlink(session: AsyncSession, link_id: UUID) -> None:
    """Take a passage out of a section. The paste itself is untouched."""
    row = await session.get(EvidenceLink, link_id)
    if row is not None:
        await session.delete(row)
        await session.flush()


@dataclass
class Context:
    before: str
    quote: str
    after: str
    pasted_at: object
    cut_before: bool
    cut_after: bool


# How much of the paste either side of a passage is shown, before snapping to a
# paragraph or word boundary so the context starts and ends on whole words.
CONTEXT_CHARS = 600


async def context(session: AsyncSession, link_id: UUID) -> Context | None:
    """The passage where it sits in the paste, with what surrounds it."""
    link = await session.get(EvidenceLink, link_id)
    if link is None:
        return None
    item = await session.get(EvidenceItem, link.evidence_id)
    text = (item.text or "") if item else ""
    found = _span(link.quote, text)
    if found is None:
        return None
    start, end = found

    lo = max(0, start - CONTEXT_CHARS)
    if lo > 0:
        para = text.find("\n\n", lo, start)
        lo = para + 2 if para != -1 else (text.find(" ", lo, start) + 1 or lo)
    hi = min(len(text), end + CONTEXT_CHARS)
    if hi < len(text):
        para = text.rfind("\n\n", end, hi)
        space = text.rfind(" ", end, hi)
        hi = para if para != -1 else (space if space != -1 else hi)
    return Context(
        text[lo:start],
        text[start:end],
        text[end:hi],
        item.created_at if item is not None else None,
        lo > 0,
        hi < len(text),
    )
