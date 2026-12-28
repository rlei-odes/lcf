"""Reviewing extraction candidates, recording decisions, and handing over findings."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.ingest import retrieval, values
from lcf.ingest.commands import TIER_LABELS, TIER_ORDER, Command, parse_commands
from lcf.models.tables import (
    EvidenceCandidate,
    EvidenceChunk,
    EvidenceQuestion,
    EvidenceRun,
    EvidenceSource,
)
from lcf.services import evidence
from lcf.services.evidence import NotFound, Refused
from lcf.services.extraction.plan import Scoped


@dataclass
class Group:
    """Candidates of one tier, under a heading that says what the tier means."""

    tier: str
    label: str
    # Still to decide.
    rows: list[EvidenceCandidate]
    # Every candidate of the tier, decided or not, in one order that a decision
    # does not change: a value accepted or dismissed stays where it was, marked.
    shown: list[EvidenceCandidate] = field(default_factory=list)

    @property
    def shows_confidence(self) -> bool:
        """A pattern hit shows no confidence at all.

        Printing `1.00` beside a regex match invites the reading that the other
        numbers are on the same scale, which is the one thing the grouping exists
        to prevent.
        """
        return self.tier != "pattern"


@dataclass
class PassedOver:
    """A passage the last search read, or skipped, and took nothing from."""

    where: str
    kind: str
    text: str
    source_id: UUID
    outcome: str
    rank: int | None

    @property
    def why(self) -> str:
        return {
            "not_stated": "read; it did not answer the question",
            "quote_rejected": "read; the quote offered is not in the passage",
            "value_rejected": "read; the value offered is not in its quote",
            "type_rejected": "read; the answer was not the kind asked for",
            "error": "could not be read",
            "not_read": "has a keyword, but ranked below the ones read",
        }.get(self.outcome, self.outcome)


@dataclass
class QuestionReview:
    question: EvidenceQuestion
    accepted: list[EvidenceCandidate]
    groups: list[Group]
    dismissed: int = 0
    # Accepted values whose way of being found is no longer on the question: the
    # pattern that produced them was edited or dropped. The finding stands, but
    # its provenance line cites a command that is gone, and saying nothing about
    # that is how an edited question looks like a search that ignored it.
    orphaned: list[EvidenceCandidate] = field(default_factory=list)
    passed_over: list[PassedOver] = field(default_factory=list)

    @property
    def unread(self) -> int:
        return sum(1 for p in self.passed_over if p.outcome == "not_read")

    @property
    def commands(self) -> list[Command]:
        return parse_commands(self.question.commands)

    @property
    def asked(self) -> list[str]:
        """What the assistant was actually asked, where that is not the heading.

        A question's prompt is its name; a command's `ask` is the sentence sent
        to the model, and it starts as a copy of the prompt. Once somebody edits
        one of them the panel is reporting findings under a heading that is not
        the question that produced them, and there is nowhere to see the real
        one.
        """
        prompt = (self.question.prompt or "").strip()
        out: list[str] = []
        for command in self.commands:
            text = (command.ask or "").strip()
            if text and text != prompt and text not in out:
                out.append(text)
        return out

    @property
    def pending(self) -> int:
        return sum(len(g.rows) for g in self.groups)

    @property
    def settled(self) -> bool:
        """Has this question got what it needs?

        A single-answer question is settled by one accepted value. A `multiple`
        one is never settled by a count — four batches may be four of five — so
        it only ever reports that something has been taken.
        """
        return bool(self.accepted)


async def review(session: AsyncSession, case_id: UUID) -> list[QuestionReview]:
    """Every question with its findings and its remaining candidates."""
    questions = await evidence.questions_of(session, case_id)
    if not questions:
        return []

    rows = list(
        await session.scalars(
            select(EvidenceCandidate)
            .where(EvidenceCandidate.question_id.in_([q.id for q in questions]))
            .order_by(EvidenceCandidate.score.desc(), EvidenceCandidate.created_at)
        )
    )

    by_question: dict[UUID, list[EvidenceCandidate]] = {}
    for row in rows:
        by_question.setdefault(row.question_id, []).append(row)

    out: list[QuestionReview] = []
    for question in questions:
        mine = by_question.get(question.id, [])
        accepted = [r for r in mine if r.status == "accepted"]
        dismissed = sum(1 for r in mine if r.status == "dismissed")
        pending = [r for r in mine if r.status == "pending"]
        orphaned = _orphaned(question, accepted)

        groups: list[Group] = []
        for tier in sorted({r.tier for r in mine}, key=lambda t: TIER_ORDER.get(t, 9)):
            groups.append(
                Group(
                    tier=tier,
                    label=TIER_LABELS.get(tier, tier),
                    rows=[r for r in pending if r.tier == tier],
                    shown=[r for r in mine if r.tier == tier],
                )
            )
        out.append(QuestionReview(question, accepted, groups, dismissed, orphaned))

    await _attach_passed_over(session, case_id, out)
    return out


async def _attach_passed_over(
    session: AsyncSession, case_id: UUID, reviews: list[QuestionReview]
) -> None:
    """Hang the last search's empty-handed passages on each question.

    From the latest run only: an older run read other passages for other
    commands, and listing those would answer a question nobody is asking now.
    A passage read by two ways of the same question is listed once, and not at
    all if either way found something in it.
    """
    latest = await runs_of(session, case_id, limit=1)
    if not latest or not latest[0].stats:
        return
    by_key = {q.get("key"): q for q in latest[0].stats.get("questions") or []}

    wanted: dict[UUID, list[tuple[str, str, int | None]]] = {}
    chunk_ids: set[UUID] = set()
    for review_ in reviews:
        entry = by_key.get(review_.question.key)
        if not entry:
            continue
        taken: set[str] = set()
        listed: dict[str, tuple[str, int | None]] = {}
        for step in entry.get("steps") or []:
            for p in step.get("passages") or []:
                if p["outcome"] == "found":
                    taken.add(p["chunk"])
                elif p["chunk"] not in listed:
                    listed[p["chunk"]] = (p["outcome"], p.get("rank"))
        picked = [(c, o, r) for c, (o, r) in listed.items() if c not in taken]
        # Read ones first, by rank; then the ones never read.
        picked.sort(key=lambda x: (x[1] == "not_read", x[2] or 0))
        wanted[review_.question.id] = picked
        chunk_ids.update(UUID(c) for c, _, _ in picked)

    if not chunk_ids:
        return
    rows = await session.execute(
        select(EvidenceChunk, EvidenceSource)
        .join(EvidenceSource, EvidenceChunk.source_id == EvidenceSource.id)
        .where(EvidenceChunk.id.in_(chunk_ids))
    )
    scoped = {str(chunk.id): Scoped(chunk=chunk, source=source) for chunk, source in rows.all()}

    for review_ in reviews:
        for chunk_id, outcome, rank in wanted.get(review_.question.id, []):
            item = scoped.get(chunk_id)
            if item is None:  # its file has since been removed
                continue
            review_.passed_over.append(
                PassedOver(
                    where=item.where,
                    kind=item.file_kind,
                    text=item.chunk.text,
                    source_id=item.source.id,
                    outcome=outcome,
                    rank=rank,
                )
            )


def _orphaned(
    question: EvidenceQuestion, accepted: list[EvidenceCandidate]
) -> list[EvidenceCandidate]:
    """Accepted values no way now on the question could still produce.

    Asked deterministically, and only of the deterministic tier. A pattern hit
    is reproducible by definition: if none of the question's current patterns
    matches the value any more, the way that found it is gone, and that is worth
    saying.

    The two asked tiers are deliberately left alone. A model offering
    `12,00 +0,02` this time and `12,00 +0,02 mm` last time has found the same
    thing and changed nothing; flagging that would put a warning on every
    assistant-backed question for no reason, which is the opposite of what the
    flag is for. *Not found again* and *no longer findable* are different claims,
    and only the second one is checkable here.
    """
    commands = parse_commands(question.commands)
    kinds = {c.kind for c in commands}
    patterns = [c.pattern for c in commands if c.kind == "pattern" and c.pattern]

    out: list[EvidenceCandidate] = []
    for row in accepted:
        if row.tier not in kinds:
            # The whole way is gone — the only `ask` was removed, say.
            out.append(row)
            continue
        if row.tier != "pattern":
            continue
        if not any(_still_matches(p, row) for p in patterns):
            out.append(row)
    return out


def _still_matches(pattern: str, row: EvidenceCandidate) -> bool:
    """Would this pattern find this value again? Never raises."""
    try:
        return any(
            hit.value == row.value or values.normalise(hit.value) == values.normalise(row.value)
            for hit in retrieval.matches(pattern, row.value or "", timeout=0.5, limit=5)
        )
    except Exception:  # noqa: BLE001 — an unusable pattern cannot vouch for anything
        return False


@dataclass
class Decision:
    """What accepting or dismissing one candidate actually did.

    `demoted` carries the values a single-answer question gave up to make room
    for this one. It is returned rather than left implicit because the whole of
    it happens where nobody is looking: the card that was clicked turns green, a
    card further down the list quietly goes back to pending, and the number of
    accepted values beside the question does not move. "It did not save" is the
    only conclusion available to whoever clicked, and it is the wrong one.
    """

    row: EvidenceCandidate
    demoted: list[EvidenceCandidate] = field(default_factory=list)


async def decide(session: AsyncSession, candidate_id: UUID, status: str) -> Decision:
    """Accept or dismiss one candidate. Neither deletes anything.

    `proposal` rows survive their outcome and so do these: what the material
    offered is the audit trail, whether or not anybody took it.
    """
    if status not in ("accepted", "dismissed", "pending"):
        raise Refused(f"{status!r} is not a decision")
    row = await session.get(EvidenceCandidate, candidate_id)
    if row is None:
        raise NotFound(f"no candidate {candidate_id}")

    question = await session.get(EvidenceQuestion, row.question_id)
    row.status = status
    row.decided_at = None if status == "pending" else datetime.now(UTC)

    # A single-answer question accepting a second value demotes the first rather
    # than silently holding two answers to "what is the part number?". Demoted,
    # not dismissed: the person changed their mind about which is right, they did
    # not judge the old one worthless.
    demoted: list[EvidenceCandidate] = []
    if status == "accepted" and question is not None and not question.multiple:
        for other in await session.scalars(
            select(EvidenceCandidate).where(
                EvidenceCandidate.question_id == row.question_id,
                EvidenceCandidate.id != row.id,
                EvidenceCandidate.status == "accepted",
            )
        ):
            other.status = "pending"
            other.decided_at = None
            demoted.append(other)

    if question is not None:
        await evidence.touch(session, question.case_id)
    await session.flush()
    return Decision(row, demoted)


async def runs_of(session: AsyncSession, case_id: UUID, limit: int = 10) -> list[EvidenceRun]:
    return list(
        await session.scalars(
            select(EvidenceRun)
            .where(EvidenceRun.case_id == case_id)
            .order_by(EvidenceRun.created_at.desc())
            .limit(limit)
        )
    )


async def get_candidate(session: AsyncSession, candidate_id: UUID) -> EvidenceCandidate:
    row = await session.get(EvidenceCandidate, candidate_id)
    if row is None:
        raise NotFound(f"no candidate {candidate_id}")
    return row


# ──────────────────────────────────────────────────────────────── handing over


async def findings(session: AsyncSession, case_id: UUID) -> dict:
    """The accepted answers and images, with their provenance.

    The whole hand-over, and deliberately the only one: there is no code path
    from a candidate into a document. A person reads this, and the Markdown form
    pastes straight into a document's intake box — where `map_evidence_to_sections`
    files it and `prefill_answers` reads it, with no new coupling in either
    direction.
    """
    case = await evidence.get_case(session, case_id)
    reviewed = await review(session, case_id)
    assets = await evidence.assets_of(session, case_id, status="accepted")

    return {
        "case": case.title,
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "questions": [
            {
                "key": entry.question.key,
                "question": entry.question.prompt,
                "type": entry.question.type,
                "multiple": entry.question.multiple,
                "answers": [
                    {
                        "value": row.value,
                        "quote": row.quote,
                        "found_by": row.found_by,
                        "places": [o.get("where") for o in (row.occurrences or [])],
                    }
                    for row in entry.accepted
                ],
            }
            for entry in reviewed
        ],
        "images": [
            {
                "id": str(asset.id),
                "caption": asset.label or asset.caption or "",
                "page": asset.page,
            }
            for asset in assets
        ],
    }


def _stamp(iso: str) -> str:
    """`2026-10-25T10:22:35+00:00` as `2026-10-25 10:22 UTC`."""
    try:
        at = datetime.fromisoformat(iso).astimezone(UTC)
    except (TypeError, ValueError):
        return iso
    return at.strftime("%Y-%m-%d %H:%M UTC")


def says_no_more(quote: str | None, value: str | None) -> bool:
    """Does the quote only repeat the value?

    An answer read from a passage is often the passage itself, and printing it
    twice, once as the value and once quoted, reads as two findings. Compared
    without case, spacing and punctuation, so a stray full stop does not make
    them differ.
    """

    def bare(text: str | None) -> str:
        return "".join(ch for ch in (text or "").casefold() if ch.isalnum())

    q, v = bare(quote), bare(value)
    return bool(q) and q in v


def as_markdown(report: dict) -> str:
    """The findings as something pasteable.

    Every answer carries the passage it came from, because the thing on the other
    end of a paste is `map_evidence_to_sections`, which may only point at words a
    person supplied — and a bare list of values would arrive with nothing to
    quote.

    Laid out by passage, each quoted once with its source under it. Two answers
    read out of one passage share it, and an answer is written above it only
    where it says more than the passage does: a value that is the passage would
    otherwise be printed twice and read as two findings.
    """
    lines = [f"# {report['case']}", "", f"Findings as of {_stamp(report['at'])}.", ""]

    for entry in report["questions"]:
        lines.append(f"## {entry['question']}")
        lines.append("")
        if not entry["answers"]:
            lines.append("_Nothing accepted yet._")
            lines.append("")
            continue

        passages: dict[str, dict] = {}
        for n, answer in enumerate(entry["answers"]):
            quote = (answer.get("quote") or "").strip()
            group = passages.setdefault(
                quote or f"\0{n}", {"quote": quote, "values": [], "places": []}
            )
            if not says_no_more(quote, answer["value"]):
                group["values"].append(answer["value"])
            for place in answer.get("places") or []:
                if place and place not in group["places"]:
                    group["places"].append(place)

        for group in passages.values():
            for value in group["values"]:
                lines.append(f"**{value}**")
                lines.append("")
            if group["quote"]:
                lines.extend(f"> {line}".rstrip() for line in group["quote"].splitlines())
                if group["places"]:
                    lines.append(">")
                    lines.append(f"> — {'; '.join(group['places'])}")
            elif group["places"]:
                lines.append(f"— {'; '.join(group['places'])}")
            lines.append("")

    if report["images"]:
        lines.extend(["## Images kept", ""])
        for image in report["images"]:
            where = f" (p. {image['page']})" if image.get("page") else ""
            lines.append(f"- {image['caption'] or 'no description'}{where}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
