"""number candidates keyed on the whole measured value

Revision ID: a7d3e9b15c42
Revises: 4a9c2f7e1b03
Create Date: 2026-12-28 16:00:00.000000

`value_norm` for a `number` question is the whole value, unit included, rather
than the first number in it. Rows are rekeyed from `value`, which holds the
text as it was found, so every decision stays with the value on its card.

Where two rows of one question arrive at the same key, an accepted one takes it
over a dismissed one, and either over a pending one. A pending row that loses is
deleted, since the next run offers it again; a decided one is kept, under a key
no run produces.
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3e9b15c42"
down_revision: str | None = "4a9c2f7e1b03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

question = sa.table("evidence_question", sa.column("id", sa.Uuid()), sa.column("type", sa.String()))
candidate = sa.table(
    "evidence_candidate",
    sa.column("id", sa.Uuid()),
    sa.column("question_id", sa.Uuid()),
    sa.column("value", sa.Text()),
    sa.column("value_norm", sa.Text()),
    sa.column("status", sa.String()),
    sa.column("created_at", sa.DateTime(timezone=True)),
)

_PRECEDENCE = {"accepted": 0, "dismissed": 1}


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(
            candidate.c.id,
            candidate.c.question_id,
            candidate.c.value,
            candidate.c.value_norm,
            candidate.c.status,
        )
        .join(question, question.c.id == candidate.c.question_id)
        .where(question.c.type == "number")
        .order_by(candidate.c.created_at, candidate.c.id)
    ).all()

    taken: set[tuple[object, str]] = set()
    moves: list[tuple[object, str]] = []
    for row in sorted(rows, key=lambda r: _PRECEDENCE.get(r.status, 2)):
        # A value with no number in it was stored while the question had another
        # type, and keeps the key it has.
        key = _key(row.value) or row.value_norm
        if (row.question_id, key) in taken:
            if row.status not in _PRECEDENCE:
                bind.execute(sa.delete(candidate).where(candidate.c.id == row.id))
                continue
            key = f"duplicate of {key} ({row.id})"
        taken.add((row.question_id, key))
        if key != row.value_norm:
            moves.append((row.id, key))

    # Two passes, because one row's new key may be another's old one.
    for row_id, _ in moves:
        _rekey(bind, row_id, f"moving {row_id}")
    for row_id, key in moves:
        _rekey(bind, row_id, key)


def downgrade() -> None:
    """Nothing to undo: the earlier keys merged values these keep apart."""


def _rekey(bind, row_id, key: str) -> None:
    bind.execute(sa.update(candidate).where(candidate.c.id == row_id).values(value_norm=key))


# The key as `ingest/values.py` makes it, copied so that this migration goes on
# doing what it did when that changes.

_EDGES = " .,;:!?()[]{}«»„“”"
_TOKEN = re.compile(r"\d+(?:[.,'’]\d+)*|(?<![\w.,'’])[.,]\d+")
_DASHES = str.maketrans("−–", "--")


def _key(value: str) -> str:
    if not re.search(r"\d", value or ""):
        return ""
    plain = _TOKEN.sub(lambda m: _plain(m.group(0)), value.translate(_DASHES)).strip(_EDGES)
    return re.sub(r"(?<!\d) | (?!\d)", "", plain)


def _plain(token: str) -> str:
    text = token.replace("’", "'")
    if re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", text):
        return token
    for thousands, decimal in (("'", "[.,]"), (r"\.", ","), (",", r"\.")):
        grouped = re.fullmatch(rf"(\d{{1,3}}(?:{thousands}\d{{3}})+)(?:{decimal}(\d+))?", text)
        if grouped and (thousands == "'" or grouped[2] or len(grouped[1]) > 7):
            whole, fraction = re.sub(r"\D", "", grouped[1]), grouped[2] or ""
            break
    else:
        simple = re.fullmatch(r"(\d*)(?:[.,](\d+))?", text)
        if not simple:
            return token
        whole, fraction = simple[1], simple[2] or ""
    whole, short = whole.lstrip("0") or "0", fraction.rstrip("0")
    if len(short) == 3 and len(fraction) > 3:
        short = fraction
    return f"{whole}.{short}" if short else whole
