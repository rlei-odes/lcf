"""The schema has two backends, so a migration only PostgreSQL can run is a
broken installation for the other one — and it breaks silently, at install time,
for whoever chose Turso. Nothing else in the suite would notice.

See ARCHITECTURE §4 for the rule this asserts: variant types rather than `JSONB`,
`sa.func.now()` rather than `sa.text('now()')`, `batch_alter_table` for anything
SQLite's dialect, which Turso shares, cannot do in place.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import uuid

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.db import create
from lcf.ingest.values import normalise
from lcf.models.tables import Base, EvidenceCandidate, EvidenceCase, EvidenceQuestion

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _upgrade(path, to: str = "head") -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", to],
        cwd=ROOT,
        env=os.environ | {"LCF_DB_URL": f"sqlite+aioturso:///{path}"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_migration_runs_on_turso(tmp_path):
    _upgrade(tmp_path / "lcf.db")


async def test_the_migrated_turso_schema_is_the_one_the_models_describe(tmp_path):
    """A migration that runs is not the same as a migration that is complete."""
    path = tmp_path / "lcf.db"
    _upgrade(path)
    engine = create(f"sqlite+aioturso:///{path}")
    try:
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda c: inspect(c).get_table_names())
    finally:
        await engine.dispose()
    assert set(names) - {"alembic_version"} == set(Base.metadata.tables)


async def test_hot_query_indexes_exist_after_migration(tmp_path):
    path = tmp_path / "lcf.db"
    _upgrade(path)
    engine = create(f"sqlite+aioturso:///{path}")
    try:
        async with engine.connect() as conn:
            found = await conn.run_sync(
                lambda c: {
                    idx["name"]
                    for table in (
                        "document",
                        "proposal",
                        "job",
                        "export",
                        "assessment",
                        "check_result",
                    )
                    for idx in inspect(c).get_indexes(table)
                }
            )
    finally:
        await engine.dispose()
    expected = {
        "ix_document_doc_type_version_id",
        "ix_proposal_block_id",
        "ix_job_document_created",
        "ix_job_status_scope",
        "ix_export_document_id",
        "ix_assessment_document_id",
        "ix_check_result_assessment_id",
    }
    assert expected <= found


async def test_number_candidates_are_rekeyed_without_losing_a_decision(tmp_path):
    """Rows written under the first-number key, brought to the whole-value one."""
    path = tmp_path / "lcf.db"
    _upgrade(path, "4a9c2f7e1b03")

    rows = [
        # value, old key, status
        ("12 pcs", "12", "dismissed"),
        ("1.234,56 mm", "1.234", "pending"),
        ("1234.56 mm", "1234.56", "accepted"),
        ("1'234.50", "1", "dismissed"),
        ("1234.5", "1234.5", "accepted"),
        # Its new key is the old key of the row after it.
        ("5,0", "5.0-old", "accepted"),
        ("5 mm", "5", "accepted"),
        ("unclear", "unclear", "dismissed"),
    ]
    engine = create(f"sqlite+aioturso:///{path}")
    case_id, number, text = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        async with AsyncSession(engine) as s:
            s.add(EvidenceCase(id=case_id, title="old"))
            await s.flush()
            for qid, kind in ((number, "number"), (text, "text")):
                s.add(EvidenceQuestion(id=qid, case_id=case_id, key=kind, prompt="?", type=kind))
            await s.flush()
            for value, norm, status in rows:
                s.add(
                    EvidenceCandidate(
                        question_id=number, value=value, value_norm=norm, status=status
                    )
                )
            s.add(EvidenceCandidate(question_id=text, value="12 mm", value_norm="12 mm"))
            await s.commit()
    finally:
        await engine.dispose()

    # A copy, because Turso keeps the file this process wrote locked to it.
    seeded, path = path, tmp_path / "copy.db"
    for source in tmp_path.glob("lcf.db*"):
        shutil.copy(source, tmp_path / source.name.replace(seeded.name, path.name))
    _upgrade(path)

    engine = create(f"sqlite+aioturso:///{path}")
    try:
        async with AsyncSession(engine) as s:
            after = list(await s.scalars(select(EvidenceCandidate)))
    finally:
        await engine.dispose()

    keys = {r.value: r.value_norm for r in after if r.question_id == number}
    assert "1.234,56 mm" not in keys, "a pending duplicate is offered again by the next run"
    assert keys.pop("1'234.50").startswith("duplicate of 1234.5 "), "a decided one is kept"
    assert keys == {
        "12 pcs": "12pcs",
        "1234.56 mm": "1234.56mm",
        "1234.5": "1234.5",
        "5,0": "5",
        "5 mm": "5mm",
        "unclear": "unclear",
    }
    assert [r.value_norm for r in after if r.question_id == text] == ["12 mm"]
    was = {value: status for value, _, status in rows}
    assert all(r.status == was[r.value] for r in after if r.question_id == number)


def test_the_migration_makes_the_key_the_application_makes():
    """Its copy is frozen. When the application's key next changes, that change
    brings a migration of its own and this comparison goes."""
    spec = importlib.util.spec_from_file_location(
        "rekey", os.path.join(ROOT, "alembic/versions/a7d3e9b15c42_number_candidate_keys.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for value in (
        "1'234.50 CHF", "1.234,56 mm", "1,234.56", "1,234", "1.2340", "12,05 mm", "M8 x 45",
        "10 – 20 mm", "<12 mm", ".5 mm", "12.03.2026", "1 234 mm", "007", "none", '12"',
    ):  # fmt: skip
        assert module._key(value) == normalise(value, "number"), value
