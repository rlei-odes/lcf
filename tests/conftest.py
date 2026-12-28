from pathlib import Path

import pytest
from sqlalchemy import select

from lcf.core.db import session
from lcf.engine.view import DocumentView
from lcf.spec import loader
from lcf.spec.models import DocTypeSpec

EXAMPLES = Path(__file__).resolve().parents[1] / "docs/examples"
SPEC_FILES = sorted(p for p in EXAMPLES.glob("*.yaml") if not p.name.endswith("content.yaml"))


@pytest.fixture(params=SPEC_FILES, ids=lambda p: p.stem)
def any_spec(request) -> DocTypeSpec:
    return loader.load(request.param)


@pytest.fixture
def spec_4d() -> DocTypeSpec:
    return loader.load(EXAMPLES / "4d-report.yaml")


@pytest.fixture
def spec_product() -> DocTypeSpec:
    return loader.load(EXAMPLES / "product-specification.yaml")


@pytest.fixture
def sample_4d() -> dict:
    from ruamel.yaml import YAML

    # Explicit encoding, because `read_text` otherwise follows the locale and
    # Windows reads this UTF-8 file as cp1252 — the em dashes in the sample
    # content come back as mojibake and the render assertions fail there only.
    # Everything under `src/` already says utf-8; this was the gap.
    path = EXAMPLES / "4d-sample-content.yaml"
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


@pytest.fixture
def filled_4d(spec_4d, sample_4d) -> DocumentView:
    """The sample 4D as a view, every section marked complete."""
    content = {k: v.get("blocks", {}) for k, v in sample_4d["sections"].items()}
    answers = {k: v.get("answers", {}) for k, v in sample_4d["sections"].items()}
    return DocumentView(spec_4d, content, answers, completed=set(spec_4d.section_keys))


def tiny_spec(**overrides) -> DocTypeSpec:
    """A minimal two-section spec for check and state tests."""
    data = {
        "id": "tiny",
        "version": 1,
        "title": "Tiny",
        "sections": [
            {
                "key": "a",
                "title": "A",
                "questions": [{"key": "q1", "prompt": "Why?", "required": True}],
                "blocks": [
                    {"key": "text", "kind": "prose", "label": "Text"},
                    {
                        "key": "items",
                        "kind": "table",
                        "label": "Items",
                        "columns": [
                            {"key": "id", "label": "ID"},
                            {"key": "name", "label": "Name"},
                            {"key": "when", "label": "When", "type": "date"},
                            {
                                "key": "kind",
                                "label": "Kind",
                                "type": "enum",
                                "values": ["x", "y"],
                            },
                        ],
                    },
                ],
                "requirements": [
                    {"id": "a_text", "kind": "present", "block": "text"},
                ],
            },
            {
                "key": "b",
                "title": "B",
                "depends_on": ["a"],
                "blocks": [
                    {
                        "key": "refs",
                        "kind": "table",
                        "label": "Refs",
                        "columns": [
                            {"key": "item_id", "label": "Item"},
                            {"key": "note", "label": "Note"},
                        ],
                    }
                ],
                "requirements": [],
            },
        ],
    }
    data.update(overrides)
    return DocTypeSpec.model_validate(data)


async def _database_available() -> bool:
    try:
        async with session() as s:
            await s.execute(select(1))
        return True
    except Exception:
        return False


@pytest.fixture(autouse=True)
async def _close_connections():
    """The test's own loop has a pool of its own (`core/db.py`), closed with it."""
    yield
    from lcf.core import db as database

    await database.dispose()


@pytest.fixture
async def db():
    """Skip rather than fail when the database from .env is unreachable."""
    if not await _database_available():
        pytest.skip("database from .env not reachable")
    yield
    await _drain_jobs()


async def _drain_jobs() -> None:
    """Let no background job outlive the test that started it.

    A test that posts to a route which queues work and then asserts on the
    response leaves the task running. Abandoned when the test's event loop
    closes, it keeps its connection — and any uncommitted write on it — until
    the garbage collector gets to it, and on Turso a later test that writes the
    same row fails with a write-write conflict rather than waiting.
    """
    import asyncio

    from lcf.services import jobs

    leftover = list(jobs._running)
    for task in leftover:
        task.cancel()
    if leftover:
        await asyncio.gather(*leftover, return_exceptions=True)


@pytest.fixture
async def client(db):
    """An authenticated administrator TestClient against the configured DB.

    Creates a temporary local admin user and session for the duration of the
    test and deletes it on teardown so existing web tests exercise the full
    auth middleware without leaving rows behind.
    """
    import uuid

    from fastapi.testclient import TestClient
    from sqlalchemy import delete

    from lcf.models.tables import AppUser
    from lcf.services import auth
    from lcf.web.app import app
    from lcf.web.auth import SESSION_COOKIE

    username = f"test-admin-{uuid.uuid4().hex[:8]}"
    async with session() as s:
        row = await auth.create_local_user(
            s, username, "correct horse battery", "Test Admin", is_admin=True
        )
        token = await auth._create_session(s, row)
        user_id = row.id
    try:
        with TestClient(app) as c:
            c.cookies.set(SESSION_COOKIE, token)
            yield c
    finally:
        async with session() as s:
            await s.execute(delete(AppUser).where(AppUser.id == user_id))
        auth.reset_cache()


@pytest.fixture
def stub_handler():
    """Register a job handler for one test, then restore what was there."""
    from lcf.services import jobs

    saved: dict[str, object] = {}

    def register(kind, fn):
        saved.setdefault(kind, jobs._handlers.get(kind))
        jobs._handlers[kind] = fn

    yield register
    for kind, original in saved.items():
        if original is None:
            jobs._handlers.pop(kind, None)
        else:
            jobs._handlers[kind] = original
