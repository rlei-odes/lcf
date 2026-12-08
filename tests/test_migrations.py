"""The schema has two backends, so a migration only PostgreSQL can run is a
broken installation for the other one — and it breaks silently, at install time,
for whoever chose Turso. Nothing else in the suite would notice.

See ARCHITECTURE §4 for the rule this asserts: variant types rather than `JSONB`,
`sa.func.now()` rather than `sa.text('now()')`, `batch_alter_table` for anything
SQLite's dialect, which Turso shares, cannot do in place.
"""

import os
import subprocess
import sys

from sqlalchemy import inspect

from lcf.core.db import create
from lcf.models.tables import Base

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _upgrade(path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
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
