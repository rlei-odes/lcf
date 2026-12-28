"""First run: getting an unconfigured installation to a working one.

The application boots without configuration on purpose — `settings()` is never
constructed at import time — so this can serve itself from an app that has no
database to talk to yet. Every step tests before it saves, and the commands it
offers are generated from what the deployer typed, so a copied command and the
stored configuration can never disagree.

Two rules guard what it may write, and neither is a login: a key not on the
`WRITABLE` list cannot be set by an HTTP request at all, and a database that is
already live cannot be repointed from a browser.

There is deliberately no check on where the request came from. This is normally
deployed on a headless server, so the administrator is always remote, and a
localhost-only wizard would be a wizard nobody can reach — usable only through an
SSH tunnel, which is a workaround, not a control. What this page can do is
therefore bounded by the allowlist rather than by the network, and the thing that
will properly close it is a role concept, which this product does not have yet.
"""

import asyncio
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

from lcf.core.config import data_dir, env_file, reload, settings
from lcf.core.text import count

# Everything the wizard is allowed to write. A key not on this list cannot be set
# by an HTTP request, whatever the form contains.
WRITABLE = (
    "LCF_DB_URL",
    "LCF_S3_ENDPOINT",
    "LCF_S3_ACCESS_KEY",
    "LCF_S3_SECRET_KEY",
    "LCF_LLM_BASE_URL",
    "LCF_LLM_API_KEY",
    "LCF_LLM_MODEL",
    "LCF_INTAKE_CHUNK_CHARS",
    "LCF_INTAKE_CHUNK_TOLERANCE",
    "LCF_LDAP_SEARCH_BIND_PASSWORD",
    "LCF_OIDC_CLIENT_SECRET",
)


def check_http_url(url: str, label: str = "URL") -> str:
    """Ensure a user-supplied service endpoint is an http(s) URL with a host."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise Refused(f"{label} must be an http:// or https:// URL.")
    return cleaned


class Refused(Exception):
    """The wizard declined to act, and the reason is for the deployer to read."""


def needed() -> bool:
    """Whether the app cannot serve yet, and every route should divert here.

    Deliberately cheap: it runs on every request, so it asks whether a database
    is configured, not whether it answers. A database that is configured and
    down is a broken installation, not an unconfigured one, and the admin page
    is the better place to learn that.
    """
    return not settings().configured


async def live() -> bool:
    """Whether the database is reachable *and* the schema is current.

    This is what "already set up" means. Configuring a URL is not the same as
    having a working installation, and gating on the URL alone locked the
    deployer out of the wizard one step before the migrations they still needed
    to run.
    """
    s = settings()
    if not s.configured:
        return False
    ok, _ = await test_database(s.db_url)
    if not ok:
        return False
    ready, _ = await _schema_state()
    return ready


async def guard(
    *,
    changes_database: bool = False,
    writes: tuple[str, ...] = (),
) -> None:
    """What the wizard may write, and what it may not. Not a login.

    The database is frozen once the schema is live, because repointing a running
    installation at another server from a browser is not setup, it is a migration,
    and it belongs in the configuration file where it can be reviewed.

    `writes` names the configuration keys the step will save, and only those are
    checked. A step that saves nothing — migrating, seeding, uploading the house
    style — passes none, and a key set in the environment is then none of its
    business: what it does lands in the database or the bucket, where no env var
    can shadow it.
    """
    # Checked before anything is tested: a step whose result can never be saved
    # should say so immediately, not after a connection attempt that succeeds
    # and then turns out to have been pointless.
    blocked = shadowed(list(writes))
    if blocked:
        raise Refused(
            f"{', '.join(blocked)} {'is' if len(blocked) == 1 else 'are'} set as an "
            "environment variable, which takes precedence over the configuration "
            "file. Saving here would have no effect. Unset it, or change it where "
            "it is set — your shell, the systemd unit, or the compose file."
        )
    if changes_database and await live():
        raise Refused(
            "This installation already has a working database, so the wizard will "
            f"not repoint it. Edit LCF_DB_URL in {env_file()} and restart."
        )


# --- the configuration file --------------------------------------------------


def _quote(value: str) -> str:
    """A value that survives a round-trip through the env file."""
    if value == "" or re.search(r"[\s#'\"$]", value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def shadowed(keys: list[str] | None = None) -> list[str]:
    """Keys set as real environment variables, which outrank the file.

    pydantic-settings reads the process environment before the env file, so a
    `LCF_DB_URL` exported by a systemd unit or a compose file wins over anything
    written here. Without this check the wizard would save, report success, and
    the application would go on using a different database — the worst kind of
    failure, because nothing looks wrong.

    `None` asks about every writable key, which is what the admin page wants. An
    empty list asks about none, which is what a step that writes nothing wants —
    the two must stay distinguishable, because `keys or WRITABLE` once turned
    "writes nothing" into "is blocked by any key set anywhere".
    """
    return [k for k in (WRITABLE if keys is None else keys) if k in os.environ]


def write(values: dict[str, str]) -> Path:
    """Merge `values` into the env file, keeping every other line as it was.

    Rewriting the file from the settings object would discard comments and any
    key this application does not know about, which is how a deployer loses the
    note they left themselves about why a timeout is what it is.
    """
    unknown = set(values) - set(WRITABLE)
    if unknown:
        raise Refused(f"not settable here: {', '.join(sorted(unknown))}")

    for key, value in values.items():
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise Refused(f"{key} cannot contain line breaks or control characters.")

    blocked = shadowed(list(values))
    if blocked:
        raise Refused(
            f"{', '.join(blocked)} {'is' if len(blocked) == 1 else 'are'} set as an "
            "environment variable, which takes precedence over the configuration "
            "file. Saving here would have no effect. Unset it, or change it where "
            "it is set — your shell, the systemd unit, or the compose file."
        )

    path = env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").split("\n") if path.is_file() else []

    remaining = dict(values)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in remaining:
            out.append(f"{key}={_quote(remaining.pop(key))}")
        else:
            out.append(line)

    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# Written by the setup wizard.")
        out.extend(f"{k}={_quote(v)}" for k, v in remaining.items())

    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    path.chmod(0o600)  # it holds a database password and an API key
    reload()
    return path


# --- step one: the database --------------------------------------------------

# Two backends, and the deployer picks one — there is no default, so an
# installation that has not chosen is not configured. PostgreSQL is what this is
# built for; Turso is one file and no server, for a single machine.
BACKENDS = (
    ("postgres", "PostgreSQL", "A server, shared by whoever needs it. What this is built for."),
    ("turso", "Turso", "One file on this machine. Nothing to install or run."),
)


def backend_of(url: str) -> str:
    """Which backend a stored URL names, or `""` when nothing is stored."""
    if url.startswith("sqlite"):
        return "turso"
    return "postgres" if url.strip() else ""


def _sql_ident(name: str) -> str:
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        return name
    return '"' + name.replace('"', '""') + '"'


def _sql_lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@dataclass
class Database:
    host: str = "localhost"
    port: str = "5432"
    name: str = "lcf"
    user: str = "lcf"
    password: str = ""

    def url(self) -> str:
        return (
            f"postgresql+asyncpg://{quote(self.user, safe='')}:"
            f"{quote(self.password, safe='')}@{self.host}:{self.port}/{self.name}"
        )

    def commands(self) -> list[tuple[str, str, str]]:
        """Copy-paste ways to create what this configuration expects.

        Generated from the values typed in, never from an example, so the
        command and the configuration cannot drift apart.
        """
        pw = self.password or "choose-a-password"
        sql_user = _sql_ident(self.user)
        sql_db = _sql_ident(self.name)
        create_role = f"CREATE ROLE {sql_user} LOGIN PASSWORD {_sql_lit(pw)};"
        create_db = f"CREATE DATABASE {sql_db} OWNER {sql_user};"
        return [
            (
                "If PostgreSQL is already running on this machine",
                "Create the role and the database inside it. Needs an account that "
                "may create databases — usually the postgres superuser:",
                f"sudo -u postgres psql -c {shlex.quote(create_role)} "
                f"\\\n  -c {shlex.quote(create_db)}",
            ),
            (
                "If you have no PostgreSQL at all",
                "Start one in Docker. It creates the role and the database on first "
                "boot, so there is nothing else to run:",
                f"docker run -d --name lcf-postgres -p {shlex.quote(f'{self.port}:5432')} \\\n"
                f"  -v lcf-pgdata:/var/lib/postgresql/data \\\n"
                f"  -e {shlex.quote(f'POSTGRES_USER={self.user}')} "
                f"-e {shlex.quote(f'POSTGRES_PASSWORD={pw}')} "
                f"-e {shlex.quote(f'POSTGRES_DB={self.name}')} \\\n  postgres:18",
            ),
        ]


@dataclass
class TursoFile:
    path: str = ""

    def resolved(self) -> Path:
        return Path(self.path).expanduser() if self.path.strip() else default_turso_path()

    def url(self) -> str:
        return f"sqlite+aioturso:///{self.resolved()}"


def default_turso_path() -> Path:
    return data_dir() / "lcf.db"


def parse_url(url: str) -> Database:
    """Split a URL back into fields, so the form can show what is configured."""
    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    return Database(
        host=parts.hostname or "localhost",
        port=str(parts.port or 5432),
        name=(parts.path or "/lcf").lstrip("/") or "lcf",
        user=parts.username or "lcf",
        password=parts.password or "",
    )


def parse_turso(url: str) -> TursoFile:
    from sqlalchemy.engine import make_url

    return TursoFile(path=make_url(url).database or "")


# How each backend says what it is, for the one line the step reports on success.
VERSION_SQL = {
    "postgres": "version()",
    "turso": "'Turso, compatible with SQLite ' || sqlite_version()",
}


async def test_database(url: str) -> tuple[bool, str]:
    """Open one connection and let go of it. Never creates anything.

    Except for Turso, where connecting *is* creating: the file appears on first
    open, and its directory has to exist before that works.
    """
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from lcf.core.db import make_room

    if not url.strip():
        return False, "No database URL."
    try:
        make_room(url)
    except OSError as exc:
        return False, _explain(exc)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            version = await conn.scalar(select(text(VERSION_SQL[backend_of(url)])))
        return True, str(version).split(" on ")[0]
    except Exception as exc:  # noqa: BLE001 — every failure is reported the same way
        return False, _explain(exc)
    finally:
        await engine.dispose()


def _explain(exc: Exception) -> str:
    """Turn the driver's wording into the thing to go and do."""
    text = str(exc)
    low = text.lower()
    if "does not exist" in low and "database" in low:
        return f"{text}\nThe server is reachable — the database itself is missing."
    if "password authentication failed" in low or "no password supplied" in low:
        return f"{text}\nThe server is reachable — the user or password is wrong."
    if "connect call failed" in low or "connection refused" in low:
        return f"{text}\nNothing is listening there. Is PostgreSQL running?"
    if "could not translate host name" in low or "name or service not known" in low:
        return f"{text}\nThat hostname does not resolve from this machine."
    if "unable to open database file" in low or "permission denied" in low:
        return f"{text}\nThe directory for that file cannot be written by this user."
    if "readonly database" in low:
        return f"{text}\nThe file is there but not writable by this user."
    if "not a database" in low:
        return f"{text}\nThat file exists and is not a database Turso can open."
    return text


async def snapshot() -> tuple[str | None, list[str]]:
    """Where the schema stands: the migration it is at, and the tables it holds.

    Both in one connection, because the migration step asks this twice — before
    the upgrade and after — and the difference between the two answers is what it
    reports.

    A revision of `None` means never migrated, established by the absence of
    `alembic_version` rather than by catching the error reading it would raise:
    a failed statement would also have to be rolled back before the table list
    could be asked for. `alembic_version` itself is left out of the list — it is
    Alembic's ledger, not part of the schema it keeps.
    """
    from sqlalchemy import inspect, text
    from sqlalchemy.pool import NullPool

    from lcf.core.db import create

    engine = create(settings().db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            names = sorted(await conn.run_sync(lambda c: inspect(c).get_table_names()))
            revision = None
            if "alembic_version" in names:
                revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        return revision, [n for n in names if n != "alembic_version"]
    finally:
        await engine.dispose()


def summarise(before: str | None, after: str | None, had: list[str], now: list[str]) -> str:
    """What the migration step says it did, and what the database holds now.

    Alembic's own output is a log of how it went, not a statement of where the
    schema ended up: against a database that is already current it prints two
    lines about the dialect and nothing at all about the schema, which reads as
    though something failed quietly.
    """
    created = sorted(set(now) - set(had))

    if before == after:
        done = f"Already current — nothing to apply. The schema stays at {after}."
    elif before is None:
        done = f"Migrated an empty database to {after}."
    else:
        done = f"Migrated {before} → {after}."

    parts = [done]
    if created:
        parts.append(f"Created {count(len(created), 'table')}: {', '.join(created)}.")
    parts.append(
        f"{count(len(now), 'table')} in the database: {', '.join(now)}."
        if now
        else "No tables in the database."
    )
    return "\n\n".join(parts)


async def migrate() -> tuple[bool, str]:
    """Bring the schema to head, exactly as `alembic upgrade head` would.

    Run in a thread: Alembic drives a synchronous engine of its own, and calling
    it straight from the event loop deadlocks against the running server.
    """
    import io

    try:
        before, had = await snapshot()
    except Exception as exc:  # noqa: BLE001 — the step reports it, nothing crashes
        return False, _explain(exc)

    log = io.StringIO()

    def run() -> None:
        import logging

        from alembic import command
        from alembic.config import Config

        root = Path(__file__).resolve().parents[3]
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        cfg.set_main_option("sqlalchemy.url", settings().db_url)

        # Capture Alembic's own logger rather than redirecting global sys.stdout,
        # which is not thread-safe while uvicorn serves other requests.
        alembic_logger = logging.getLogger("alembic")
        handler = logging.StreamHandler(log)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        alembic_logger.addHandler(handler)
        try:
            command.upgrade(cfg, "head")
        finally:
            alembic_logger.removeHandler(handler)

    try:
        await asyncio.to_thread(run)
    except Exception as exc:  # noqa: BLE001
        # Alembic's log is noise on success and the only evidence on failure: its
        # last "Running upgrade" line names the migration that broke, which the
        # exception on its own does not.
        trail = log.getvalue().strip()
        detail = f"{type(exc).__name__}: {exc}"
        return False, f"{detail}\n\n{trail}" if trail else detail

    after, now = await snapshot()
    return True, summarise(before, after, had, now)


# --- step two: storage -------------------------------------------------------


async def test_storage() -> tuple[bool, str]:
    """Create the buckets and write a byte, because a store that lists but
    cannot be written to is a store that fails on the first export instead."""
    import lcf.storage as storage

    def run() -> str:
        backend = storage.store()
        outcome = backend.ensure(settings().buckets)
        failed = [f"{n}: {s}" for n, s in outcome.items() if s.startswith("failed")]
        if failed:
            raise RuntimeError("; ".join(failed))
        uri = backend.put(settings().s3_bucket_exports, ".lcf-write-test", b"ok", "text/plain")
        backend.get(settings().s3_bucket_exports, ".lcf-write-test")
        # Named for what the backend actually has, so this page and the admin
        # page do not call the same three things by two different words.
        kind = "buckets" if backend.scheme == "s3" else "directories"
        return f"{backend.describe()} — {kind} ready, write verified ({uri})"

    try:
        return True, await asyncio.to_thread(run)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


# --- step three: the assistant ----------------------------------------------


async def test_llm(base_url: str, model: str, api_key: str) -> tuple[bool, str]:
    from openai import AsyncOpenAI

    if not base_url.strip():
        return False, "No endpoint."
    client = AsyncOpenAI(
        base_url=base_url, api_key=api_key or "not-needed", timeout=15, max_retries=0
    )
    try:
        served = [m.id async for m in (await client.models.list())]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            await close()

    if not model.strip():
        return False, "Reachable. It serves: " + (", ".join(served) or "nothing")
    if model in served:
        from lcf.llm.provider import honours_schema

        ok, how = await honours_schema(base_url, model, api_key)
        if ok:
            return True, f"Reachable, serving {model}, and it {how}."
        return False, (
            f"Reachable and serving {model}, but it {how}. Drafting and the quality gate "
            "need JSON-schema structured output."
        )
    return False, f"Reachable, but it does not serve {model!r}. It offers: {', '.join(served)}"


SUGGESTED = [
    ("Ollama", "http://localhost:11434/v1"),
    ("vLLM", "http://localhost:8000/v1"),
    ("LM Studio", "http://localhost:1234/v1"),
]


# --- the whole of it ---------------------------------------------------------


@dataclass
class Step:
    key: str
    title: str
    blurb: str
    done: bool = False
    detail: str = ""
    # An optional step is one the installation works without. It is shown and can
    # be completed, but it is not counted towards readiness — otherwise the meter
    # sits at "4 of 5" forever for everyone who does not want the thing.
    optional: bool = False


@dataclass
class State:
    steps: list[Step] = field(default_factory=list)
    env_path: Path = field(default_factory=env_file)

    @property
    def required(self) -> list[Step]:
        return [s for s in self.steps if not s.optional]

    @property
    def done(self) -> bool:
        return all(s.done for s in self.required)

    def by_key(self, key: str) -> Step:
        for s in self.steps:
            if s.key == key:
                return s
        raise KeyError(key)


async def state() -> State:
    """Where setup has got to, recomputed rather than remembered: the deployer
    may have created the database in a terminal while this page was open."""
    s = settings()

    db_ok, db_detail = (False, "Nothing chosen yet.")
    schema_ok, schema_detail = False, "Waiting on the database."
    if s.db_url:
        db_ok, db_detail = await test_database(s.db_url)
        if db_ok:
            schema_ok, schema_detail = await _schema_state()

    admin_ok, admin_detail = await _admin_state(schema_ok)

    # Tested for both backends. The local one needs nothing configured, which is
    # not the same as working: a storage directory that is read-only or owned by
    # another user fails at the first export instead of here. Testing it also
    # creates the directories, so this page and the admin page stop disagreeing
    # about whether storage is ready.
    store_ok, store_detail = await test_storage()

    llm_ok, llm_detail = False, "Optional. Drafting and the quality gate need it."
    if s.llm_base_url:
        llm_ok, llm_detail = await test_llm(s.llm_base_url, s.llm_model, s.llm_api_key)

    house_ok, house_detail = await _house_state(schema_ok)

    return State(
        steps=[
            Step(
                "database",
                "Database",
                "Where everything the app remembers is kept.",
                db_ok,
                db_detail,
            ),
            Step(
                "schema",
                "Schema",
                "The tables, brought to the current version.",
                schema_ok,
                schema_detail,
            ),
            Step(
                "admin",
                "Administrator account",
                "First login — gates setup, admin, and lets you configure LDAPS or OIDC.",
                admin_ok,
                admin_detail,
            ),
            Step(
                "storage",
                "Storage",
                "Where exports and Word templates are kept.",
                store_ok,
                store_detail,
            ),
            Step(
                "assistant",
                "Assistant",
                "Any OpenAI-compatible endpoint with structured output.",
                llm_ok,
                llm_detail,
            ),
            Step(
                "house",
                "House style",
                "Your Word branding on every export.",
                house_ok,
                house_detail,
                optional=True,
            ),
        ]
    )


async def _admin_state(schema_ok: bool) -> tuple[bool, str]:
    """Whether an initial administrator account exists."""
    if not schema_ok:
        return False, "Waiting on the schema."

    from lcf.core.db import session as db_session
    from lcf.services import auth, directory

    try:
        async with db_session() as s:
            if not await auth.has_users(s):
                return False, "No administrator account yet. Create one below to lock down setup."
            d = await directory.load(s)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"

    labels = {
        "local": "local accounts",
        "ldap": "LDAPS (Active Directory)",
        "oidc": "OIDC",
    }
    method_label = labels.get(d.method, d.method)
    return True, f"Administrator account ready · sign-in method: {method_label}."


async def _house_state(schema_ok: bool) -> tuple[bool, str]:
    """Whether a house style is in force, and how it was set.

    Needs the tables, so it reports its dependency rather than raising on an
    installation that has not migrated yet.
    """
    if not schema_ok:
        return False, "Waiting on the schema."

    from lcf.core.db import session as db_session
    from lcf.services import templates as templates_service

    try:
        async with db_session() as s:
            current = await templates_service.house_current(s)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"

    if current is not None:
        return True, f"{current.filename} is in force."
    if templates_service.house_path() is not None:
        return True, f"From LCF_DOCX_BASE_TEMPLATE: {settings().docx_base_template}"
    return False, "Optional. Without one, exports are plain white paper."


async def _schema_state() -> tuple[bool, str]:
    """Whether the tables are there and at the version this build expects.

    Asked over the async driver the application already depends on. Stripping
    `+asyncpg` to borrow a synchronous engine looks simpler and silently needs
    psycopg2, which is not installed — so the check failed on every healthy
    installation and reported it as a broken schema.
    """
    from alembic.script import ScriptDirectory

    try:
        head = await asyncio.to_thread(
            lambda: ScriptDirectory(
                str(Path(__file__).resolve().parents[3] / "alembic")
            ).get_current_head()
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Could not read the migration history: {exc}"

    try:
        current, tables = await snapshot()
    except Exception as exc:  # noqa: BLE001
        return False, _explain(exc)

    if current is None:
        return False, "No tables yet. Run the migrations."
    if current == head:
        # A bare revision answers a question nobody has at this point. What the
        # step is read for is whether there is anything to do here, so it says
        # that and how much schema it is talking about. The revision stays for
        # the one time it is the point: comparing two installations.
        return True, f"Up to date: {count(len(tables), 'table')}, revision {head}."
    return False, f"The database is at {current}, not {head}. Run the migrations."
