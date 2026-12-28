"""Planning and passage selection for Evidence Desk extraction runs."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.ingest import retrieval
from lcf.ingest.commands import Command, parse_commands
from lcf.models.tables import EvidenceChunk, EvidenceSource
from lcf.services import evidence

# How many hits one pattern may contribute per question. A pattern matching a
# part number in a 90-page parts list would otherwise bury everything else, and
# the hundredth occurrence of the same value adds nothing the first ten did not.
MAX_PATTERN_HITS = 400
# How many keyword hits ranked too low to be read are kept on the run. Enough to
# see what was skipped; a keyword in every passage is a keyword to fix instead.
MAX_UNREAD_LISTED = 20
# Not `strftime`, whose names follow the locale.
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass
class Scoped:
    """One chunk with everything a finder needs to know about where it is from."""

    chunk: EvidenceChunk
    source: EvidenceSource

    @property
    def language(self) -> str:
        return self.source.language or "en"

    @property
    def file_kind(self) -> str:
        """The short label for the pill on a provenance line.

        The extension a person recognises, because what a passage came out of
        changes how much it is worth: a line in a customer `.eml` is a claim and
        the same line in their measurement `.pdf` is a record.
        """
        _, _, ext = (self.source.filename or "").rpartition(".")
        if ext and ext != self.source.filename and 1 <= len(ext) <= 5:
            return ext.lower()
        return self.source.kind or "text"

    @property
    def where(self) -> str:
        """Which file, which page, who said it, in one readable line.

        An attachment says so. The measurement PDF that came with the complaint
        and the same PDF dropped in directly have the same filename, and two
        passages labelled identically read as one passage printed twice.
        """
        bits = [self.source.label + (" (attached)" if self.source.parent_id else "")]
        if self.chunk.page_from:
            bits.append(
                f"p. {self.chunk.page_from}"
                if self.chunk.page_to in (None, self.chunk.page_from)
                else f"pp. {self.chunk.page_from}–{self.chunk.page_to}"
            )
        sender = (self.chunk.meta or {}).get("sender") or self.source.sender
        if sender:
            bits.append(str(sender))
        if self.chunk.path:
            bits.append(self.chunk.path)
        return " · ".join(bits)

    @property
    def origin(self) -> str:
        """`where`, and for a mail the day it was sent, as the assistant is told it.

        What "am 4. September" or "last Thursday" is reckoned from. Never today's
        date, which would move an old mail's September into the wrong year. An
        attachment gets none: a plan mailed in May may have been drawn in 1974.
        """
        try:
            sent = datetime.fromisoformat(str((self.chunk.meta or {}).get("sent_at")))
        except ValueError:
            return self.where
        return f"{self.where}, sent {_WEEKDAYS[sent.weekday()]} {sent.date().isoformat()}"

    @property
    def statement(self) -> tuple[str, str, str]:
        """What makes two passages the same one: the words, who sent them, and when.

        A thread quotes the same mail in every reply. The same words sent on
        another day are another statement: "Friday suits us" is not one date.
        """
        meta = self.chunk.meta or {}
        return self.chunk.text, str(meta.get("sender")), str(meta.get("sent_at"))[:10]


def _distinct(scoped: list[Scoped], among: list[int]) -> dict[int, list[int]]:
    """The first of each statement, in order, with the repeats of it."""
    first: dict[tuple[str, str, str], int] = {}
    out: dict[int, list[int]] = {}
    for index in among:
        kept = first.setdefault(scoped[index].statement, index)
        out.setdefault(kept, [])
        if kept != index:
            out[kept].append(index)
    return out


@dataclass
class Step:
    """What one command would cost, or did cost."""

    kind: str
    describe: str
    scanned: int = 0
    hit: int = 0
    # Hits that repeat another, and so are not read again.
    repeats: int = 0
    # Calls. Each passage asked is one: asked = answered + not_stated + failed.
    asked: int = 0
    answered: int = 0
    not_stated: int = 0
    failed: int = 0
    # Passages whose list of answers came back as long as it may be.
    full: int = 0
    # Values. One answered passage may offer several:
    # offered = found + quote_rejected + value_rejected + type_rejected.
    # The reasons are what makes a question returning nothing diagnosable.
    offered: int = 0
    found: int = 0
    quote_rejected: int = 0
    value_rejected: int = 0
    type_rejected: int = 0
    matches: int = 0
    # The ranking could not tell the passages apart — not one word of the
    # question survived into any of them, which is the ordinary case of an
    # English question asked of German material. Recorded because the funnel
    # must not present document order as a ranking.
    arbitrary: bool = False
    error: str = ""
    # Every passage the step read, and what came of it; for a keyword step also
    # the hits it ranked too low to read. What lets a question that found one
    # unhelpful value show the passages it went past.
    passages: list[dict] = field(default_factory=list)

    @property
    def ranked_not_asked(self) -> int:
        return max(self.hit - self.repeats - self.asked, 0)


@dataclass
class QuestionPlan:
    question_id: UUID
    key: str
    prompt: str
    steps: list[Step] = field(default_factory=list)
    # The question's position in the case's own list, so the plan, the findings
    # and the Formulate panel all call it the same number. Not the position in
    # this list: a question with no way to find it is left out of the plan but
    # still counted in the panel, and the two would drift apart by one.
    number: int = 0

    @property
    def calls(self) -> int:
        return sum(s.asked for s in self.steps)


@dataclass
class Plan:
    """What a run would do, computed without doing any of it."""

    sources: int = 0
    chunks: int = 0
    questions: list[QuestionPlan] = field(default_factory=list)
    uncommanded: list[str] = field(default_factory=list)

    @property
    def calls(self) -> int:
        return sum(q.calls for q in self.questions)

    @property
    def runnable(self) -> bool:
        return bool(self.chunks and self.questions)

    def summary(self) -> str:
        """One line, for the button that is about to spend the calls."""
        if not self.chunks:
            return "Nothing to search yet."
        if not self.questions:
            return "No questions to answer yet."
        if not self.calls:
            return "Everything is found by pattern, with no assistant calls."
        return f"{self.calls} assistant {'call' if self.calls == 1 else 'calls'}"


async def plan(session: AsyncSession, case_id: UUID) -> Plan:
    """What a run would cost, before anybody spends it.

    Every number here is one the run has to compute anyway, so the estimate is
    the real thing rather than a guess — and it makes narrowing visible: adding a
    keyword drops the call count immediately, which is the feedback that teaches
    somebody how the three tiers differ.
    """
    scoped = await _scoped(session, case_id)
    questions = await evidence.questions_of(session, case_id)
    out = Plan(sources=len({s.source.id for s in scoped}), chunks=len(scoped))

    for number, question in enumerate(questions, start=1):
        commands = parse_commands(question.commands)
        if not commands:
            out.uncommanded.append(f"{number}. {question.prompt}")
            continue
        entry = QuestionPlan(question.id, question.key, question.prompt, number=number)
        for command in commands:
            entry.steps.append(_plan_step(command, scoped))
        out.questions.append(entry)

    return out


def _plan_step(command: Command, scoped: list[Scoped]) -> Step:
    step = Step(kind=command.kind, describe=command.describe(), scanned=len(scoped))
    top_k = settings().extract_top_k

    if command.kind == "pattern":
        try:
            retrieval.compile_pattern(command.pattern or "")
        except retrieval.PatternInvalid as exc:
            step.error = str(exc)
        return step

    if command.kind == "keyword_ask":
        among = [h.index for h in _hits(command.keywords, scoped)]
    else:
        among = list(range(len(scoped)))
    distinct = _distinct(scoped, among)
    step.hit = len(among)
    step.repeats = len(among) - len(distinct)
    step.asked = min(len(distinct), top_k)
    return step


def _hits(keywords: list[str], scoped: list[Scoped]) -> list[retrieval.Hit]:
    """Keyword hits, grouped by language so each chunk is stemmed as its own.

    A case holds a German complaint and an English report, and stemming the
    English one with the German stemmer would quietly stop matching. Grouping is
    what makes per-source language detection pay off.
    """
    out: list[retrieval.Hit] = []
    for language, indexes in _by_language(scoped).items():
        texts = [scoped[i].chunk.text for i in indexes]
        for hit in retrieval.keyword_hits(keywords, texts, language):
            out.append(retrieval.Hit(index=indexes[hit.index], terms=hit.terms, count=hit.count))
    return out


def _by_language(scoped: list[Scoped]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for index, item in enumerate(scoped):
        groups.setdefault(item.language, []).append(index)
    return groups


def _ranked(
    query: str, scoped: list[Scoped], among: list[int], top_k: int
) -> list[retrieval.Ranked]:
    """Rank a subset of the case's chunks, per language, then merge.

    Each statement once: repeats of a quoted mail would otherwise take the places
    of passages nobody has read.

    Scores from two language indexes are not strictly comparable, which matters
    far less than it sounds: the ordering decides which handful of chunks a model
    reads, and a mixed-language case is better served by the best few of each
    than by one index that stems half its corpus wrongly.
    """
    among = list(_distinct(scoped, among))
    merged: list[retrieval.Ranked] = []
    groups: dict[str, list[int]] = {}
    for index in among:
        groups.setdefault(scoped[index].language, []).append(index)

    for language, indexes in groups.items():
        texts = [scoped[i].chunk.text for i in indexes]
        for hit in retrieval.rank(query, texts, language, top_k=top_k):
            merged.append(
                retrieval.Ranked(
                    index=indexes[hit.index],
                    score=hit.score,
                    rank=hit.rank,
                    arbitrary=hit.arbitrary,
                )
            )

    # A scored chunk always beats an unranked one, and only then by score: a
    # German chunk the query really matched is worth more than an English one
    # returned in document order because nothing matched at all.
    merged.sort(key=lambda r: (r.arbitrary, -r.score))
    merged = merged[:top_k]

    # Room left is used, in document order: the number that answers "how high is
    # it" may stand in a table sharing no word with the question.
    chosen = {r.index for r in merged}
    spare = [i for i in among if i not in chosen][: top_k - len(merged)]
    merged += [retrieval.Ranked(index=i, score=0.0, rank=0, spare=True) for i in spare]
    return [replace(r, rank=position) for position, r in enumerate(merged, start=1)]


async def _scoped(session: AsyncSession, case_id: UUID) -> list[Scoped]:
    rows = await session.execute(
        select(EvidenceChunk, EvidenceSource)
        .join(EvidenceSource, EvidenceChunk.source_id == EvidenceSource.id)
        .where(EvidenceSource.case_id == case_id)
        .order_by(EvidenceSource.created_at, EvidenceChunk.seq)
    )
    return [Scoped(chunk=chunk, source=source) for chunk, source in rows.all()]
