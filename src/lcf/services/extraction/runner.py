"""Executing an extraction run and persisting candidate rows."""

import asyncio
import time
from dataclasses import dataclass, field
from uuid import UUID

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.ingest import retrieval, values
from lcf.ingest.commands import TIER_ORDER, Command, parse_commands
from lcf.models.tables import EvidenceCandidate, EvidenceQuestion, EvidenceRun
from lcf.services import evidence, jobs
from lcf.services.evidence import Refused
from lcf.services.extraction.plan import (
    MAX_PATTERN_HITS,
    MAX_UNREAD_LISTED,
    QuestionPlan,
    Scoped,
    Step,
    _distinct,
    _hits,
    _plan_step,
    _ranked,
    _scoped,
)


@dataclass
class Found:
    """One hit, before deduplication."""

    value: str
    norm: str
    quote: str
    tier: str
    score: float
    chunk_id: UUID
    source_id: UUID
    char_from: int | None
    char_to: int | None
    rank: int | None
    ranked_of: int | None
    found_by: str
    where: str
    kind: str = "text"
    # The other places the same passage stands, which were not read again.
    also: list[Scoped] = field(default_factory=list)


@jobs.handler("extract")
async def extract_job(document_id: UUID | None, scope: str | None, progress) -> dict:
    """Job entry point. `scope` is the case to run over."""
    del document_id
    case_id = UUID(str(scope))
    return await run(case_id, progress=progress)


async def run(case_id: UUID, progress=None) -> dict:
    """One pass over the pile: patterns first, then the calls the plan promised.

    Deterministic tiers run to completion before a single model call is made.
    That ordering is not an optimisation — it means a run that cannot reach the
    assistant still produces every pattern hit, and a person is never left with
    nothing because an endpoint was down.
    """
    started = time.monotonic()

    async with db_session() as s:
        scoped = await _scoped(s, case_id)
        questions = await evidence.questions_of(s, case_id)
        if not scoped:
            raise Refused("There is nothing in this case to search yet.")
        if not questions:
            raise Refused("There are no questions to answer yet.")
        prepared = [(q, parse_commands(q.commands)) for q in questions]
        plans = {
            q.id: QuestionPlan(q.id, q.key, q.prompt, number=n)
            for n, (q, _) in enumerate(prepared, start=1)
        }

    total = sum(
        _plan_step(c, scoped).asked for _, commands in prepared for c in commands if c.needs_model
    )
    if progress is not None:
        await progress.start(total + 1, f"Searching {len(scoped)} passages…")

    found: dict[UUID, list[Found]] = {}
    errors: list[str] = []

    # Pass one: everything that needs no model.
    for question, commands in prepared:
        hits: list[Found] = []
        for command in commands:
            if command.kind != "pattern":
                continue
            step = Step(kind=command.kind, describe=command.describe(), scanned=len(scoped))
            hits.extend(await asyncio.to_thread(_run_pattern, command, question, scoped, step))
            plans[question.id].steps.append(step)
            if step.error:
                errors.append(f"{question.prompt}: {step.error}")
        found[question.id] = hits

    if progress is not None:
        await progress.step(f"Found {sum(len(v) for v in found.values())} by pattern")

    # Pass two: the model tiers, concurrently under the shared semaphore.
    limit = asyncio.Semaphore(settings().llm_concurrency)
    tasks = []
    for question, commands in prepared:
        for command in commands:
            if command.needs_model:
                tasks.append(_run_asked(command, question, scoped, limit, progress))

    for result in await asyncio.gather(*tasks):
        step_out, hits, problems = result
        found.setdefault(step_out.question_id, []).extend(hits)
        plans[step_out.question_id].steps.append(step_out.step)
        errors.extend(problems)

    calls = sum(plan.calls for plan in plans.values())

    async with db_session() as s:
        run_row = EvidenceRun(
            case_id=case_id,
            sources=len({item.source.id for item in scoped}),
            chunks=len(scoped),
            calls=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
            errors=errors or None,
        )
        s.add(run_row)
        await s.flush()
        stats = await _store_candidates(s, run_row, plans, found)
        run_row.stats = stats
        await evidence.touch(s, case_id)

    logger.info(
        "extraction {}: {} chunks, {} calls, {} candidates",
        case_id,
        len(scoped),
        calls,
        stats.get("candidates", 0),
    )
    return {"chunks": len(scoped), "calls": calls, "errors": errors} | stats


def _run_pattern(
    command: Command, question: EvidenceQuestion, scoped: list[Scoped], step: Step
) -> list[Found]:
    """Every match of one pattern across the case. No model, no verification.

    A pattern hit *is* a character offset, so there is nothing to check: the
    quote is sliced out of the chunk by the match's own span. The only way this
    fails is a pattern that will not compile or will not finish, and both are
    reported against the question rather than swallowed.
    """
    timeout = settings().extract_pattern_timeout_s
    out: list[Found] = []

    for item in scoped:
        try:
            hits = retrieval.matches(command.pattern or "", item.chunk.text, timeout=timeout)
        except retrieval.PatternTooSlow as exc:
            step.error = f"{exc}. Simplify it, or narrow it with a keyword."
            return out
        except retrieval.PatternInvalid as exc:
            step.error = str(exc)
            return out

        for hit in hits:
            norm = values.normalise(hit.value, question.type)
            if not norm or not values.fits(hit.value, question.type, question.options):
                step.type_rejected += 1
                continue
            step.matches += 1
            out.append(
                Found(
                    value=values.display(hit.value, question.type),
                    norm=norm,
                    quote=hit.quote,
                    tier="pattern",
                    # A pattern hit is exact. Its score is how many places it
                    # was found in, filled in once the duplicates are collapsed.
                    score=0.0,
                    chunk_id=item.chunk.id,
                    source_id=item.source.id,
                    char_from=item.chunk.char_from + hit.char_from,
                    char_to=item.chunk.char_from + hit.char_to,
                    rank=None,
                    ranked_of=None,
                    found_by=f"found exactly, by pattern `{command.pattern}`",
                    where=item.where,
                    kind=item.file_kind,
                )
            )
            if len(out) >= MAX_PATTERN_HITS:
                return out
    return out


@dataclass
class _Outcome:
    question_id: UUID
    step: Step


async def _run_asked(
    command: Command,
    question: EvidenceQuestion,
    scoped: list[Scoped],
    limit: asyncio.Semaphore,
    progress,
) -> tuple[_Outcome, list[Found], list[str]]:
    """Select chunks for one model-bearing command, then ask each of them."""
    from lcf.llm.calls import ChunkAnswers, answer_from_chunk, answers_from_chunk
    from lcf.llm.provider import LLMMalformed, LLMUnavailable

    top_k = settings().extract_top_k
    step = Step(kind=command.kind, describe=command.describe(), scanned=len(scoped))
    asked_text = command.ask or question.prompt

    if command.kind == "keyword_ask":
        hits = _hits(command.keywords, scoped)
        step.hit = len(hits)
        among = [h.index for h in hits]
        query = " ".join([*command.keywords, asked_text])
    else:
        step.hit = len(scoped)
        among = list(range(len(scoped)))
        query = asked_text

    distinct = _distinct(scoped, among)
    step.repeats = len(among) - len(distinct)
    chosen = _ranked(query, scoped, among, top_k) if among else []
    step.asked = len(chosen)
    step.arbitrary = bool(chosen) and all(entry.arbitrary for entry in chosen)
    if command.kind == "keyword_ask":
        read = {entry.index for entry in chosen}
        unread = [i for i in distinct if i not in read][:MAX_UNREAD_LISTED]
        step.passages.extend(
            {"chunk": str(scoped[i].chunk.id), "rank": None, "outcome": "not_read"} for i in unread
        )

    out: list[Found] = []
    problems: list[str] = []

    async def one(entry: retrieval.Ranked):
        item = scoped[entry.index]
        ask = answers_from_chunk if question.multiple else answer_from_chunk
        async with limit:
            try:
                return entry, await ask(
                    asked_text,
                    item.chunk.text,
                    question_type=question.type,
                    options=question.options,
                    where=item.origin,
                )
            except (LLMUnavailable, LLMMalformed) as exc:
                return entry, exc
            finally:
                if progress is not None:
                    await progress.step(f"Asked about {item.source.label}")

    for entry, answer in await asyncio.gather(*(one(e) for e in chosen)):
        item = scoped[entry.index]

        def passed(outcome: str, entry=entry, item=item) -> None:
            step.passages.append(
                {"chunk": str(item.chunk.id), "rank": entry.rank, "outcome": outcome}
            )

        if isinstance(answer, Exception):
            problems.append(f"{question.prompt}: {answer}")
            step.error = str(answer)
            step.failed += 1
            passed("error")
            continue
        if isinstance(answer, ChunkAnswers):
            offered = answer.answers
            step.full += answer.full
        else:
            offered = [answer] if answer.found or answer.rejected else []
        if not offered:
            step.not_stated += 1
            passed("not_stated")
            continue
        step.answered += 1
        step.offered += len(offered)

        # An answer that failed a check is a different failure from "this passage
        # does not say", and the funnel reports each reason apart.
        kept = []
        dropped = []
        for one_answer in offered:
            reason = one_answer.rejected
            if not reason and not values.fits(one_answer.value, question.type, question.options):
                reason = "type_rejected"
            if reason:
                setattr(step, reason, getattr(step, reason) + 1)
                dropped.append(reason)
            else:
                kept.append(one_answer)
        step.found += len(kept)
        passed("found" if kept else dropped[0])
        if not kept:
            continue

        if command.kind == "keyword_ask":
            found_by = (
                f"found near your keywords · {step.hit} of {step.scanned} passages hit"
                f" · ranked {entry.rank} · quote verified"
            )
        elif entry.arbitrary:
            # Honest about the one thing that would otherwise be misread: the
            # passage was not chosen because it looked promising, it was read
            # because nothing could be told apart.
            found_by = (
                f"read from the text · nothing in the question matched any passage,"
                f" so the first {step.asked} were read in order · quote verified"
            )
        elif entry.spare:
            found_by = (
                "read from the text · shares no word with the question, read because"
                " there was room · quote verified"
            )
        else:
            found_by = (
                f"read from the text · chunk ranked {entry.rank} of {step.scanned}"
                f" (bm25 {entry.score:g}) · quote verified"
            )
        out.extend(
            Found(
                value=values.display(one_answer.value, question.type),
                norm=values.normalise(one_answer.value, question.type),
                quote=one_answer.quote,
                tier=command.kind,
                score=round(one_answer.confidence, 3),
                chunk_id=item.chunk.id,
                source_id=item.source.id,
                char_from=None,
                char_to=None,
                rank=entry.rank,
                ranked_of=step.scanned,
                found_by=found_by,
                where=item.where,
                kind=item.file_kind,
                also=[scoped[i] for i in distinct[entry.index]],
            )
            for one_answer in kept
        )

    return _Outcome(question.id, step), out, problems


async def _store_candidates(
    session: AsyncSession,
    run_row: EvidenceRun,
    plans: dict[UUID, QuestionPlan],
    found: dict[UUID, list[Found]],
) -> dict:
    """Collapse duplicates, keep decisions, replace what is still pending.

    The three rules that make a second run additive rather than annoying:

    - an **accepted** candidate is a finding and is left alone;
    - a **dismissed** one is not offered again, because being asked twice to
      reject the same wrong batch number is how somebody stops reading the cards;
    - a **pending** one is replaced, since the newer run knows more.

    Deduplication is per question on `value_norm`, which is also the unique
    constraint — so the rule is a database guarantee rather than a query
    everybody has to remember to write.
    """
    stats: dict = {"questions": [], "candidates": 0, "merged": 0}

    for question_id, hits in found.items():
        question = await session.get(EvidenceQuestion, question_id)
        if question is None:
            continue

        decided = {
            row.value_norm: row
            for row in await session.scalars(
                select(EvidenceCandidate).where(EvidenceCandidate.question_id == question_id)
            )
        }

        # Collapse to one entry per distinct value, keeping the best-scoring hit
        # as the card and every place it was found beneath it.
        groups: dict[str, list[Found]] = {}
        for hit in hits:
            groups.setdefault(hit.norm, []).append(hit)
        merged = sum(len(v) - 1 for v in groups.values())

        for norm, entries in groups.items():
            entries.sort(key=lambda h: (TIER_ORDER.get(h.tier, 9), -h.score))
            best = entries[0]
            # One entry per *place*, not per hit. Chunks overlap by a unit on
            # purpose (§4.5), so a value sitting in the overlap is found twice in
            # one passage of one file, which is one place — and printing it twice
            # makes a finding look like two.
            #
            # The source is part of the key, not just the text of `where`. Two
            # copies of one document in a case — the mail's attachment and the
            # same file dropped in directly — carry the same label, and merging
            # them on that would throw away a hit in a file the person really
            # does have twice.
            occurrences = []
            seen_places: set[tuple[UUID, str, str]] = set()
            for e in entries:
                places = [(e.source_id, e.where, e.kind)]
                places += [(twin.source.id, twin.where, twin.file_kind) for twin in e.also]
                for source_id, where, kind in places:
                    if (source_id, where, e.quote) in seen_places:
                        continue
                    seen_places.add((source_id, where, e.quote))
                    occurrences.append(
                        {"where": where, "quote": e.quote, "tier": e.tier, "kind": kind}
                    )

            existing = decided.get(norm)
            if existing is not None and existing.status in ("accepted", "dismissed"):
                # Keep the decision, but refresh where it was seen: a second run
                # over more material legitimately finds the same value in more
                # places, and a finding should say so.
                existing.occurrences = occurrences
                continue

            row = existing or EvidenceCandidate(question_id=question_id, value_norm=norm)
            row.run_id = run_row.id
            row.value = best.value
            row.quote = best.quote
            row.source_id = best.source_id
            row.chunk_id = best.chunk_id
            row.char_from = best.char_from
            row.char_to = best.char_to
            row.tier = best.tier
            # A pattern hit's score is its reach — how many places it is in.
            # The two asked tiers carry the model's confidence. Never compared
            # across tiers, which is why one column can hold both.
            row.score = float(len(entries)) if best.tier == "pattern" else best.score
            row.rank = best.rank
            row.ranked_of = best.ranked_of
            row.found_by = best.found_by
            row.occurrences = occurrences
            row.status = "pending"
            row.decided_at = None
            if existing is None:
                session.add(row)
            stats["candidates"] += 1

        # Pending rows from an earlier run whose value this run did not find
        # again: the material or the commands changed, so they go.
        for norm, row in decided.items():
            if row.status == "pending" and norm not in groups:
                await session.delete(row)

        stats["merged"] += merged
        stats["questions"].append(_question_stats(plans.get(question_id), question, groups))

    await session.flush()
    return stats


def _question_stats(entry: QuestionPlan | None, question: EvidenceQuestion, groups: dict) -> dict:
    """The funnel for one question, as the run report prints it."""
    steps = entry.steps if entry else []
    return {
        "key": question.key,
        "number": entry.number if entry else 0,
        "prompt": question.prompt,
        "values": len(groups),
        "steps": [
            {
                "kind": s.kind,
                "describe": s.describe,
                "scanned": s.scanned,
                "hit": s.hit,
                "repeats": s.repeats,
                "asked": s.asked,
                "answered": s.answered,
                "not_stated": s.not_stated,
                "failed": s.failed,
                "full": s.full,
                "offered": s.offered,
                "found": s.found,
                "matches": s.matches,
                "quote_rejected": s.quote_rejected,
                "value_rejected": s.value_rejected,
                "type_rejected": s.type_rejected,
                "ranked_not_asked": s.ranked_not_asked,
                "arbitrary": s.arbitrary,
                "error": s.error,
                "passages": s.passages,
            }
            for s in steps
        ],
    }
