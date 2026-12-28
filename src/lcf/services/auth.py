"""Accounts, sessions, password hashing, and rate limiting.

Users sign in with:
- a local account (scrypt password hash in `app_user`), including the first-run
  bootstrap administrator account created during setup;
- their Active Directory / LDAP account over LDAPS (`lcf.services.directory`);
- an OpenID Connect provider (`lcf.services.oidc`).

Directory and OIDC accounts are created automatically on first login, and their
display name, groups, admin flag and rule-builder flag are refreshed on every
login from the directory/IdP.

Sessions are opaque tokens (`lcf_…`) stored only as SHA-256 hashes in
`user_session`, sent in an `HttpOnly`, `SameSite=Lax` cookie (or Bearer header).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.models.tables import AppUser, Event, UserSession
from lcf.services import directory, events

SESSION_PREFIX = "lcf_"
MIN_PASSWORD_LENGTH = 12

# Characters AD forbids in a logon name, plus LDAP filter / DN metacharacters;
# a name carrying any of them never reaches the directory.
_BAD_USERNAME = re.compile(r'[\s"/\\\[\]:;|=,+*?<>()&!~\x00]')

AccountSource = Literal["local", "ldap", "oidc"]

# Fast-path flag flipped to True once at least one user exists in `app_user`.
# Avoids hitting the database on every request solely to ask whether bootstrap
# has happened. Reset by `reset_cache()` (used by config.reload() and tests).
_bootstrapped_cache: bool | None = None


def reset_cache() -> None:
    global _bootstrapped_cache
    _bootstrapped_cache = None


@dataclass(frozen=True)
class User:
    id: UUID
    source: str
    username: str
    display_name: str
    is_admin: bool
    is_rule_builder: bool
    groups: frozenset[str]

    @property
    def label(self) -> str:
        return self.display_name or self.username

    @property
    def initials(self) -> str:
        """Up to two uppercase initials for the top-bar avatar pill."""
        base = self.label.split("@", 1)[0]
        words = [w for w in re.split(r"[\s._-]+", base) if w]
        if len(words) >= 2:
            return (words[0][0] + words[1][0]).upper()
        if words:
            return words[0][:2].upper()
        return "?"

    @property
    def can_build_rules(self) -> bool:
        return self.is_admin or self.is_rule_builder


def _now() -> datetime:
    return datetime.now(UTC)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token() -> str:
    return SESSION_PREFIX + secrets.token_urlsafe(32)


def normalize_username(username: str) -> str | None:
    """Lowercase logon name, or None when it cannot be a valid username."""
    name = username.strip().casefold()
    if not name or len(name) > 104 or _BAD_USERNAME.search(name):
        return None
    return name


def login_name(username: str) -> str:
    """Normalized username for the event log, or trimmed/truncated raw attempt."""
    return normalize_username(username) or username.strip().casefold()[:100]


# --- Password hashing (scrypt) -----------------------------------------------

_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt),
            n=int(n),
            r=int(r),
            p=int(p),
        )
    except ValueError:
        return False
    return hmac.compare_digest(candidate.hex(), digest)


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")


# --- Bootstrap check ---------------------------------------------------------


async def has_users(session: AsyncSession) -> bool:
    """Whether at least one account exists in the database."""
    global _bootstrapped_cache
    if _bootstrapped_cache is True:
        return True
    count = await session.scalar(select(func.count()).select_from(AppUser)) or 0
    if count > 0:
        _bootstrapped_cache = True
        return True
    return False


async def bootstrap_admin(
    session: AsyncSession,
    username: str,
    password: str,
    display_name: str = "",
) -> tuple[User, str]:
    """Create the initial local administrator account on first run.

    Refuses once any user already exists so the bootstrap route cannot be
    replayed to mint another administrator.
    """
    global _bootstrapped_cache
    count = await session.scalar(select(func.count()).select_from(AppUser)) or 0
    if count > 0:
        _bootstrapped_cache = True
        raise ValueError("An administrator account already exists.")

    name = normalize_username(username)
    if name is None:
        raise ValueError(
            "Username may contain letters, digits, dots, hyphens or underscores, with no spaces."
        )
    check_password(password)

    row = AppUser(
        source="local",
        username=name,
        display_name=(display_name or "").strip() or name,
        password_hash=hash_password(password),
        is_admin=True,
        is_rule_builder=True,
        groups=[],
        disabled=False,
    )
    session.add(row)
    await session.flush()
    _bootstrapped_cache = True
    token = await _create_session(session, row)
    await events.record(
        "auth.admin",
        f"Created initial administrator account {name}",
        category="auth",
        meta={"username": name},
        session=session,
    )
    return _to_user(row), token


# --- Sessions & login --------------------------------------------------------


def _to_user(row: AppUser) -> User:
    return User(
        id=row.id,
        source=row.source,
        username=row.username,
        display_name=row.display_name or row.username,
        is_admin=bool(row.is_admin),
        is_rule_builder=bool(row.is_rule_builder),
        groups=frozenset(str(g).casefold() for g in (row.groups or [])),
    )


async def _create_session(session: AsyncSession, row: AppUser) -> str:
    token = _new_token()
    now = _now()
    row.last_login_at = now
    await session.execute(delete(UserSession).where(UserSession.expires_at < now))
    session.add(
        UserSession(
            token_hash=_token_hash(token),
            user_id=row.id,
            created_at=now,
            expires_at=now + timedelta(hours=settings().session_hours),
        )
    )
    await session.flush()
    return token


async def session_user(session: AsyncSession, token: str) -> User | None:
    """Resolve an unexpired session token to an active User, or None."""
    if not token or not token.startswith(SESSION_PREFIX):
        return None
    now = _now()
    row = await session.scalar(
        select(AppUser)
        .join(UserSession, UserSession.user_id == AppUser.id)
        .where(
            UserSession.token_hash == _token_hash(token),
            UserSession.expires_at > now,
            AppUser.disabled.is_(False),
        )
    )
    return _to_user(row) if row is not None else None


async def logout(session: AsyncSession, token: str) -> None:
    if not token:
        return
    await session.execute(delete(UserSession).where(UserSession.token_hash == _token_hash(token)))


async def _upsert_external_user(
    session: AsyncSession,
    *,
    source: Literal["ldap", "oidc"],
    username: str,
    display_name: str,
    groups: list[str],
    admin_group: str | None,
    rule_builder_group: str | None,
) -> AppUser | None:
    """Create or refresh a directory/OIDC user row; None if disabled by an admin."""
    global _bootstrapped_cache
    is_admin, is_rule_builder = directory.resolve_roles(groups, admin_group, rule_builder_group)
    clean_groups = sorted({g.casefold() for g in groups})
    row = await session.scalar(
        select(AppUser).where(AppUser.source == source, AppUser.username == username)
    )
    if row is not None and row.disabled:
        return None
    if row is None:
        row = AppUser(
            source=source,
            username=username,
            display_name=display_name or username,
            password_hash=None,
            is_admin=is_admin,
            is_rule_builder=is_rule_builder,
            groups=clean_groups,
            disabled=False,
        )
        session.add(row)
    else:
        row.display_name = display_name or username
        row.is_admin = is_admin
        row.is_rule_builder = is_rule_builder
        row.groups = clean_groups
    await session.flush()
    _bootstrapped_cache = True
    return row


async def login(username: str, password: str) -> tuple[User, str, str] | None:
    """Authenticate a username/password against local accounts then LDAPS.

    Returns `(user, token, method)` or None. Opens short transactions around the
    blocking LDAPS call so no database session is held across network I/O
    (ARCHITECTURE §4). Raises `LDAPException` when LDAPS is unreachable.
    """
    name = normalize_username(username)
    if name is None or not password:
        return None

    async with db_session() as s:
        d = await directory.load(s)
        if d.local_login:
            row = await s.scalar(
                select(AppUser).where(
                    AppUser.source == "local",
                    AppUser.username == name,
                    AppUser.disabled.is_(False),
                )
            )
            if row is not None and verify_password(password, row.password_hash):
                token = await _create_session(s, row)
                return _to_user(row), token, "local"

    if d.method == "ldap" and d.url:
        found = await asyncio.to_thread(directory.identity, name, password, d)
        if found is None:
            return None
        display_name, groups = found
        async with db_session() as s:
            row = await _upsert_external_user(
                s,
                source="ldap",
                username=name,
                display_name=display_name,
                groups=groups,
                admin_group=d.admin_group,
                rule_builder_group=d.rule_builder_group,
            )
            if row is None:
                return None
            token = await _create_session(s, row)
            return _to_user(row), token, "ldap"

    return None


async def oidc_login(
    session: AsyncSession,
    username: str,
    display_name: str,
    groups: list[str],
    *,
    admin_group: str | None,
    rule_builder_group: str | None,
) -> tuple[User, str] | None:
    """Create a session for an OIDC-authenticated user, or None if disabled."""
    row = await _upsert_external_user(
        session,
        source="oidc",
        username=username,
        display_name=display_name,
        groups=groups,
        admin_group=admin_group,
        rule_builder_group=rule_builder_group,
    )
    if row is None:
        return None
    token = await _create_session(session, row)
    return _to_user(row), token


# --- Rate limiting & login event log -----------------------------------------


async def login_wait(session: AsyncSession, username: str, address: str | None) -> float | None:
    """Seconds until this username or client IP may attempt login again, or None.

    Counts recent failed `auth.login` events from the event log, resetting a
    username's count after its most recent successful login.
    """
    s = settings()
    window = timedelta(minutes=s.login_window_minutes)
    now = _now()
    since = now - window
    target = login_name(username)

    rows = list(
        await session.scalars(
            select(Event)
            .where(Event.kind == "auth.login", Event.at >= since)
            .order_by(Event.at.desc())
        )
    )

    by_user: list[datetime] = []
    user_succeeded = False
    by_address: list[datetime] = []
    for ev in rows:
        meta = ev.meta or {}
        ev_at = ev.at if ev.at.tzinfo is not None else ev.at.replace(tzinfo=UTC)
        ev_user = meta.get("username")
        ev_addr = meta.get("address")
        if ev_user == target:
            if ev.ok:
                user_succeeded = True
            elif not user_succeeded and meta.get("outcome") == "failed":
                by_user.append(ev_at)
        if address and ev_addr == address and not ev.ok and meta.get("outcome") == "failed":
            by_address.append(ev_at)

    waits: list[timedelta] = []
    if len(by_user) >= s.login_max_failures:
        waits.append(by_user[s.login_max_failures - 1] + window - now)
    if address and len(by_address) >= s.login_max_failures_per_address:
        waits.append(by_address[s.login_max_failures_per_address - 1] + window - now)
    positive = [w.total_seconds() for w in waits if w.total_seconds() > 0]
    return max(positive) if positive else None


async def record_login_event(
    outcome: str,
    *,
    username: str = "",
    address: str | None = None,
    method: str = "",
    error: str | None = None,
) -> None:
    ok = outcome == "success"
    who = username or "unknown"
    via = f" via {method}" if method else ""
    detail = f": {error}" if error else ""
    summary = f"Signed in as {who}{via}" if ok else f"Sign-in {outcome} for {who}{via}{detail}"
    meta: dict[str, object] = {"outcome": outcome}
    if username:
        meta["username"] = username
    if address:
        meta["address"] = address
    if method:
        meta["method"] = method
    if error:
        meta["error"] = error
    await events.record("auth.login", summary, category="auth", ok=ok, meta=meta)


# --- Admin account management ------------------------------------------------


async def list_users(session: AsyncSession) -> list[AppUser]:
    return list(await session.scalars(select(AppUser).order_by(AppUser.username, AppUser.source)))


async def _active_admin_count(session: AsyncSession, *, exclude_id: UUID | None = None) -> int:
    q = (
        select(func.count())
        .select_from(AppUser)
        .where(AppUser.is_admin.is_(True), AppUser.disabled.is_(False))
    )
    if exclude_id is not None:
        q = q.where(AppUser.id != exclude_id)
    return await session.scalar(q) or 0


async def create_local_user(
    session: AsyncSession,
    username: str,
    password: str,
    display_name: str = "",
    *,
    is_admin: bool = False,
    is_rule_builder: bool = False,
) -> AppUser:
    global _bootstrapped_cache
    name = normalize_username(username)
    if name is None:
        raise ValueError(
            "Username may contain letters, digits, dots, hyphens or underscores, with no spaces."
        )
    check_password(password)
    existing = await session.scalar(
        select(AppUser).where(AppUser.source == "local", AppUser.username == name)
    )
    if existing is not None:
        raise ValueError(f"A local account named {name!r} already exists.")
    row = AppUser(
        source="local",
        username=name,
        display_name=(display_name or "").strip() or name,
        password_hash=hash_password(password),
        is_admin=is_admin,
        is_rule_builder=is_admin or is_rule_builder,
        groups=[],
        disabled=False,
    )
    session.add(row)
    await session.flush()
    _bootstrapped_cache = True
    return row


async def set_local_password(session: AsyncSession, user_id: UUID, password: str) -> str | None:
    """Reset a local account's password and revoke its existing sessions."""
    check_password(password)
    row = await session.get(AppUser, user_id)
    if row is None or row.source != "local":
        return None
    row.password_hash = hash_password(password)
    await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
    await session.flush()
    return row.username


async def reset_local_password_by_username(
    session: AsyncSession, username: str, password: str
) -> bool:
    """CLI escape hatch: reset a local user's password by username."""
    name = normalize_username(username)
    if name is None:
        raise ValueError("Not a valid username.")
    check_password(password)
    row = await session.scalar(
        select(AppUser).where(AppUser.source == "local", AppUser.username == name)
    )
    if row is None:
        return False
    row.password_hash = hash_password(password)
    row.disabled = False
    await session.execute(delete(UserSession).where(UserSession.user_id == row.id))
    await session.flush()
    return True


async def set_local_roles(
    session: AsyncSession,
    user_id: UUID,
    *,
    is_admin: bool,
    is_rule_builder: bool,
) -> AppUser | None:
    row = await session.get(AppUser, user_id)
    if row is None or row.source != "local":
        return None
    if row.is_admin and not is_admin and not row.disabled:
        if await _active_admin_count(session, exclude_id=row.id) == 0:
            raise ValueError("Cannot remove administrator rights from the last active admin.")
    row.is_admin = is_admin
    row.is_rule_builder = is_admin or is_rule_builder
    await session.flush()
    return row


async def set_disabled(session: AsyncSession, user_id: UUID, disabled: bool) -> AppUser | None:
    row = await session.get(AppUser, user_id)
    if row is None:
        return None
    if disabled and row.is_admin and not row.disabled:
        if await _active_admin_count(session, exclude_id=row.id) == 0:
            raise ValueError("Cannot disable the last active administrator account.")
    row.disabled = disabled
    if disabled:
        await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
    await session.flush()
    return row


logger.debug("auth service loaded")
