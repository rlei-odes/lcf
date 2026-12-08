"""Evidence Desk case lifecycle and shared exceptions."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from loguru import logger
from sqlalchemy import func, select, update
from sqlalchemy.exc import DatabaseError
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.db import after_commit
from lcf.core.db import session as db_session
from lcf.ingest.text import clean_line
from lcf.models.tables import (
    EvidenceCandidate,
    EvidenceCase,
    EvidenceQuestion,
    EvidenceSource,
)
from lcf.services import events


class NotFound(Exception):
    """Something asked for by URL is not there."""


class Refused(Exception):
    """A request that cannot be carried out, with a reason for a person."""


async def create_case(session: AsyncSession, title: str, from_set: str = "") -> EvidenceCase:
    """Start a case, optionally seeded with a saved question set."""
    from lcf.services.evidence.questions import load_set

    case = EvidenceCase(
        title=clean_line(title) or "Untitled case", from_set=from_set.strip() or None
    )
    session.add(case)
    await session.flush()
    if from_set.strip():
        await load_set(session, case.id, from_set.strip())
    await events.record(
        "case.created",
        f"Started case {case.title}",
        category="document",
        session=session,
    )
    return case


async def get_case(session: AsyncSession, case_id: UUID) -> EvidenceCase:
    case = await session.get(EvidenceCase, case_id)
    if case is None:
        raise NotFound(f"no case {case_id}")
    return case


async def delete_case(session: AsyncSession, case_id: UUID) -> None:
    case = await get_case(session, case_id)
    await session.delete(case)


@dataclass
class CaseRow:
    """One case as the list shows it."""

    id: UUID
    title: str
    sources: int
    questions: int
    findings: int
    created_at: datetime

    @property
    def started(self) -> bool:
        return bool(self.sources or self.questions)


async def recent_cases(session: AsyncSession, limit: int = 40) -> list[CaseRow]:
    sources = (
        select(EvidenceSource.case_id, func.count().label("n"))
        .group_by(EvidenceSource.case_id)
        .subquery()
    )
    questions = (
        select(EvidenceQuestion.case_id, func.count().label("n"))
        .group_by(EvidenceQuestion.case_id)
        .subquery()
    )
    findings = (
        select(EvidenceQuestion.case_id, func.count().label("n"))
        .join(EvidenceCandidate, EvidenceCandidate.question_id == EvidenceQuestion.id)
        .where(EvidenceCandidate.status == "accepted")
        .group_by(EvidenceQuestion.case_id)
        .subquery()
    )
    rows = await session.execute(
        select(EvidenceCase, sources.c.n, questions.c.n, findings.c.n)
        .outerjoin(sources, sources.c.case_id == EvidenceCase.id)
        .outerjoin(questions, questions.c.case_id == EvidenceCase.id)
        .outerjoin(findings, findings.c.case_id == EvidenceCase.id)
        .order_by(EvidenceCase.updated_at.desc())
        .limit(limit)
    )
    return [
        CaseRow(
            id=case.id,
            title=case.title,
            sources=int(n_sources or 0),
            questions=int(n_questions or 0),
            findings=int(n_findings or 0),
            created_at=case.created_at,
        )
        for case, n_sources, n_questions, n_findings in rows.all()
    ]


async def touch(session: AsyncSession, case_id: UUID) -> None:
    """Mark a case as worked on, so the list orders by what is live.

    After the caller commits rather than inside its transaction: every change to
    a case writes this one row, and the parses of a multi-file upload run while
    the upload is still adding files. Inside the work, those would fail each
    other on Turso over a timestamp.
    """
    after_commit(session, lambda: _touch(case_id))


async def _touch(case_id: UUID) -> None:
    last: DatabaseError | None = None
    for attempt in range(5):
        try:
            async with db_session() as s:
                await s.execute(
                    update(EvidenceCase)
                    .where(EvidenceCase.id == case_id)
                    .values(updated_at=datetime.now(UTC))
                )
            return
        except DatabaseError as exc:
            last = exc
            await asyncio.sleep(0.02 * (attempt + 1))
    logger.warning("case {}: not marked as worked on ({})", case_id, last)
