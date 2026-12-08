"""Evidence Desk questions, search commands, and reusable question sets."""

import re
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.ingest import values
from lcf.ingest.commands import Command, dump_commands, parse_commands
from lcf.ingest.text import clean_line
from lcf.models.tables import EvidenceCase, EvidenceQuestion, QuestionSet
from lcf.services.evidence.cases import NotFound, Refused, get_case, touch

# Keys are derived from a prompt and then locked, the same rule as section keys
# in the structured spec editor: candidates reference a key, an export names it,
# and in a text input beside "Prompt" a rename looks like a typo fix.
KEY_LENGTH = 60


def slug(text: str) -> str:
    """A key derived from a prompt, capped so the column can hold it.

    The cap is not cosmetic: a key longer than its column fails on INSERT in
    front of whoever is using the desk, a long way from whoever typed the
    prompt. The spec editor learned this the hard way and the rule is the same
    one.
    """
    folded = values.deaccent(text or "").lower()
    stripped = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")
    return (stripped or "question")[:KEY_LENGTH].strip("_") or "question"


async def add_question(
    session: AsyncSession,
    case_id: UUID,
    prompt: str,
    question_type: str = "text",
    multiple: bool = False,
    options: list[str] | None = None,
) -> EvidenceQuestion:
    await get_case(session, case_id)
    asked = clean_line(prompt or "")
    if not asked:
        raise Refused("A question needs something to ask.")
    kind = (question_type or "text").lower()
    if kind not in values.TYPES:
        raise Refused(f"{question_type!r} is not a kind of answer the desk knows")
    picks = [c for c in (clean_line(o) for o in (options or [])) if c]
    if kind == "choice" and not picks:
        raise Refused("A question answered from a fixed list needs the list.")

    existing = set(
        await session.scalars(
            select(EvidenceQuestion.key).where(EvidenceQuestion.case_id == case_id)
        )
    )
    highest = await session.scalar(
        select(func.max(EvidenceQuestion.seq)).where(EvidenceQuestion.case_id == case_id)
    )

    question = EvidenceQuestion(
        case_id=case_id,
        seq=int(highest or 0) + 1,
        key=_unique(slug(asked), existing),
        prompt=asked,
        type=kind,
        multiple=bool(multiple),
        options=picks or None,
        commands=[],
    )
    session.add(question)
    await touch(session, case_id)
    await session.flush()
    return question


def _unique(key: str, taken: set[str]) -> str:
    if key not in taken:
        return key
    for n in range(2, 100):
        candidate = f"{key[: KEY_LENGTH - 3]}_{n}"
        if candidate not in taken:
            return candidate
    return f"{key[: KEY_LENGTH - 8]}_{uuid4().hex[:6]}"


async def get_question(session: AsyncSession, question_id: UUID) -> EvidenceQuestion:
    question = await session.get(EvidenceQuestion, question_id)
    if question is None:
        raise NotFound(f"no question {question_id}")
    return question


async def questions_of(session: AsyncSession, case_id: UUID) -> list[EvidenceQuestion]:
    return list(
        await session.scalars(
            select(EvidenceQuestion)
            .where(EvidenceQuestion.case_id == case_id)
            .order_by(EvidenceQuestion.seq, EvidenceQuestion.created_at)
        )
    )


async def edit_question(
    session: AsyncSession,
    question_id: UUID,
    prompt: str | None = None,
    question_type: str | None = None,
    multiple: bool | None = None,
    options: list[str] | None = None,
) -> EvidenceQuestion:
    """Change a question's wording or its type. Its key never moves.

    The key is identity: candidates reference it and an export names it. Editing
    the prompt is editing a label, and that is all this does.
    """
    question = await get_question(session, question_id)
    if prompt is not None:
        asked = " ".join(prompt.split())
        if not asked:
            raise Refused("A question needs something to ask.")
        question.prompt = asked
    if question_type is not None:
        kind = question_type.lower()
        if kind not in values.TYPES:
            raise Refused(f"{question_type!r} is not a kind of answer the desk knows")
        question.type = kind
    if multiple is not None:
        question.multiple = bool(multiple)
    if options is not None:
        picks = [c for c in (clean_line(o) for o in options) if c]
        question.options = picks or None
    if question.type == "choice" and not question.options:
        raise Refused("A question answered from a fixed list needs the list.")
    await touch(session, question.case_id)
    await session.flush()
    return question


async def remove_question(session: AsyncSession, question_id: UUID) -> UUID:
    question = await get_question(session, question_id)
    case_id = question.case_id
    await session.delete(question)
    await touch(session, case_id)
    return case_id


async def move_question(session: AsyncSession, question_id: UUID, delta: int) -> UUID:
    """Swap a question with its neighbour."""
    question = await get_question(session, question_id)
    ordered = await questions_of(session, question.case_id)
    at = next((i for i, q in enumerate(ordered) if q.id == question.id), None)
    if at is None:
        raise NotFound("that question is not in this case")
    target = at + (1 if delta > 0 else -1)
    if 0 <= target < len(ordered):
        other = ordered[target]
        question.seq, other.seq = other.seq, question.seq
        await session.flush()
    return question.case_id


async def add_command(
    session: AsyncSession, question_id: UUID, command: Command
) -> EvidenceQuestion:
    question = await get_question(session, question_id)
    current = parse_commands(question.commands)
    current.append(command)
    question.commands = dump_commands(current)
    await touch(session, question.case_id)
    await session.flush()
    return question


async def set_commands(
    session: AsyncSession, question_id: UUID, commands: list[Command]
) -> EvidenceQuestion:
    """Replace every way this question is found, in one go.

    The whole list rather than one entry, because the surface that writes it is
    one form: how a question is found is a single decision with three parts, not
    three independent ones, and the question it asks is shared between the two
    parts that ask anything. Editing them one at a time is what made the same
    sentence appear three times on the panel.
    """
    question = await get_question(session, question_id)
    question.commands = dump_commands(commands)
    await touch(session, question.case_id)
    await session.flush()
    return question


async def remove_command(session: AsyncSession, question_id: UUID, at: int) -> EvidenceQuestion:
    question = await get_question(session, question_id)
    current = parse_commands(question.commands)
    if 0 <= at < len(current):
        current.pop(at)
        question.commands = dump_commands(current)
        await touch(session, question.case_id)
        await session.flush()
    return question


# ──────────────────────────────────────────────────────────────── question sets


async def save_set(
    session: AsyncSession, case_id: UUID, title: str, description: str = ""
) -> QuestionSet:
    """Save this case's questions as a reusable set.

    Upserted on a key derived from the title: saving twice under one name
    replaces, rather than leaving two sets a person has to tell apart. Sets are
    mutable and unversioned because nothing pins one — loading copies the
    questions into a case and from then on the case owns them.
    """
    named = clean_line(title or "")
    if not named:
        raise Refused("A set needs a name.")
    asked = await questions_of(session, case_id)
    if not asked:
        raise Refused("There are no questions to save yet.")

    key = slug(named)
    existing = await session.scalar(select(QuestionSet).where(QuestionSet.key == key))
    payload = [
        {
            "key": q.key,
            "prompt": q.prompt,
            "type": q.type,
            "multiple": q.multiple,
            "options": q.options,
            "commands": q.commands or [],
        }
        for q in asked
    ]

    if existing is not None:
        existing.title = named
        existing.description = description.strip()
        existing.questions = payload
        await session.flush()
        return existing

    saved = QuestionSet(key=key, title=named, description=description.strip(), questions=payload)
    session.add(saved)
    await session.flush()
    return saved


async def load_set(session: AsyncSession, case_id: UUID, key: str) -> int:
    """Copy a set's questions into a case, skipping any already there."""
    saved = await session.scalar(select(QuestionSet).where(QuestionSet.key == key))
    if saved is None:
        raise NotFound(f"no question set {key!r}")

    existing = set(
        await session.scalars(
            select(EvidenceQuestion.key).where(EvidenceQuestion.case_id == case_id)
        )
    )
    highest = await session.scalar(
        select(func.max(EvidenceQuestion.seq)).where(EvidenceQuestion.case_id == case_id)
    )
    seq = int(highest or 0)
    made = 0

    for entry in saved.questions or []:
        if not isinstance(entry, dict):
            continue
        asked = " ".join(str(entry.get("prompt") or "").split())
        if not asked:
            continue
        key_for = str(entry.get("key") or slug(asked))
        if key_for in existing:
            continue
        seq += 1
        kind = str(entry.get("type") or "text").lower()
        session.add(
            EvidenceQuestion(
                case_id=case_id,
                seq=seq,
                key=_unique(key_for[:KEY_LENGTH], existing),
                prompt=asked,
                type=kind if kind in values.TYPES else "text",
                multiple=bool(entry.get("multiple")),
                options=entry.get("options") or None,
                # Validated through the vocabulary on the way in, so a command
                # stored by an older version cannot enter a case unparseable.
                commands=dump_commands(parse_commands(entry.get("commands"))),
            )
        )
        existing.add(key_for)
        made += 1

    case = await session.get(EvidenceCase, case_id)
    if case is not None:
        case.from_set = saved.key
    await session.flush()
    return made


async def list_sets(session: AsyncSession) -> list[QuestionSet]:
    return list(await session.scalars(select(QuestionSet).order_by(QuestionSet.title)))


async def delete_set(session: AsyncSession, key: str) -> None:
    saved = await session.scalar(select(QuestionSet).where(QuestionSet.key == key))
    if saved is None:
        raise NotFound(f"no question set {key!r}")
    await session.delete(saved)
