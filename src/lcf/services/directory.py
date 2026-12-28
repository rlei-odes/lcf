"""How users sign in: the method, its settings, and the LDAPS directory.

Three methods:
- `local`: local accounts stored in LCF's database (with scrypt password hashes).
- `ldap`: users bind over LDAPS as themselves (`bind_template`, `{username}`
  replaced); their entry gives the display name and direct groups (`memberOf`).
- `oidc`: an OpenID Connect provider such as Keycloak, Entra ID or Authentik
  (`lcf.services.oidc`).

Local accounts can stay enabled beside LDAPS or OIDC so the bootstrap admin
account remains available as a fallback.

Settings come from the environment (`LCF_LOGIN_METHOD`, `LCF_LDAP_*`,
`LCF_OIDC_*`, `LCF_PUBLIC_URL`) and are overlaid by what an administrator saved
in the app (`app_setting` key `"directory"`). Secrets are never stored in the
database: `LCF_LDAP_SEARCH_BIND_PASSWORD` and `LCF_OIDC_CLIENT_SECRET` live in
`.env` (chmod 0600) or process environment variables.

`check` tests LDAPS settings without any user (settings, TLS connection and
certificate, optional lookup account, base DN, admin group, rule-builder group);
`test_login` runs a real bind and lookup for a test user so the bind template
and group/role mapping are proven before saving.
"""

from __future__ import annotations

import re
import ssl
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import ldap3
from ldap3.core.exceptions import LDAPBindError, LDAPException
from ldap3.utils.conv import escape_filter_chars
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.models.tables import AppSetting

_KEY = "directory"

# A distinguished name: attribute=value pairs, comma separated.
_DN = re.compile(r"[A-Za-z][\w-]*=[^,=]+(,\s*[A-Za-z][\w-]*=[^,=]+)*")

# Entries that are groups, in Active Directory (`group`) and in LDAP directories
# such as OpenLDAP / lldap (`groupOfNames`, `groupOfUniqueNames`).
_GROUP_FILTER = "(|(objectClass=group)(objectClass=groupOfNames)(objectClass=groupOfUniqueNames))"
_MAX_GROUPS = 2000


@dataclass
class Directory:
    method: str = "local"  # local | ldap | oidc
    local_login: bool = True

    # LDAPS (Active Directory / LDAP over TLS)
    url: str | None = None  # ldaps://dc.corp.example:636
    bind_template: str = "{username}"  # "{username}@corp.example" or DN with {username}
    base_dn: str = ""
    user_attribute: str = "sAMAccountName"
    display_name_attribute: str = "displayName"
    search_bind_dn: str | None = None
    admin_group: str | None = None
    rule_builder_group: str | None = None
    ca_pem: str | None = None
    timeout_s: int = 10  # whole seconds: ldap3 packs it into a socket option

    # OIDC (Keycloak, Entra ID, Authentik, ...)
    oidc_issuer: str | None = None  # https://idp.corp.example/realms/corp
    oidc_client_id: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_username_claim: str = "preferred_username"
    oidc_display_name_claim: str = "name"
    oidc_groups_claim: str = "groups"
    oidc_admin_group: str | None = None
    oidc_rule_builder_group: str | None = None
    oidc_ca_pem: str | None = None
    public_url: str | None = None  # LCF's external URL as users open it

    def problems(
        self,
        *,
        search_bind_password: str | None = None,
        oidc_client_secret: str | None = None,
    ) -> dict[str, str]:
        """What keeps these settings from working, by field, before any network
        call; only the chosen method's fields count."""
        match self.method:
            case "local":
                out: dict[str, str] = {}
                if not self.local_login:
                    out["local_login"] = "must stay enabled when using local accounts only"
            case "ldap":
                out = self._ldap_problems(search_bind_password=search_bind_password)
            case "oidc":
                out = self._oidc_problems(oidc_client_secret=oidc_client_secret)
            case _:
                out = {"method": "must be local, ldap, or oidc"}
        if not 1 <= self.timeout_s <= 120:
            out["timeout_s"] = "must be between 1 and 120 seconds"
        return out

    def _ldap_problems(self, *, search_bind_password: str | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.url or not re.fullmatch(r"ldaps://[^\s/:]+(:\d{1,5})?/?", self.url):
            out["url"] = (
                "must be ldaps://host or ldaps://host:port "
                "(passwords never cross the network in clear text)"
            )
        if "{username}" not in self.bind_template:
            out["bind_template"] = "must contain {username}"
        if not _DN.fullmatch(self.base_dn):
            out["base_dn"] = "must be a DN such as dc=corp,dc=example"
        if not self.user_attribute.strip():
            out["user_attribute"] = "cannot be empty"
        if not self.display_name_attribute.strip():
            out["display_name_attribute"] = "cannot be empty"
        resolved_pw = (
            search_bind_password
            if search_bind_password is not None
            else settings().ldap_search_bind_password
        )
        if self.search_bind_dn and not _DN.fullmatch(self.search_bind_dn):
            out["search_bind_dn"] = "must be a DN such as cn=lcf,ou=service,dc=corp,dc=example"
        elif self.search_bind_dn and not resolved_pw:
            out["search_bind_dn"] = "set, but no lookup account password is provided or stored"
        if self.admin_group and not _DN.fullmatch(self.admin_group):
            out["admin_group"] = "must be the group's DN, as memberOf names it"
        if self.rule_builder_group and not _DN.fullmatch(self.rule_builder_group):
            out["rule_builder_group"] = "must be the group's DN, as memberOf names it"
        if self.ca_pem and "-----BEGIN CERTIFICATE-----" not in self.ca_pem:
            out["ca_pem"] = "must be a PEM certificate (-----BEGIN CERTIFICATE-----)"
        return out

    def _oidc_problems(self, *, oidc_client_secret: str | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.oidc_issuer or not re.fullmatch(r"https://[^\s/]+(/\S*)?", self.oidc_issuer):
            out["oidc_issuer"] = (
                "must be https://… (the provider's issuer URL as its discovery document names it)"
            )
        resolved_secret = (
            oidc_client_secret
            if oidc_client_secret is not None
            else settings().oidc_client_secret
        )
        if not self.oidc_client_id.strip():
            out["oidc_client_id"] = "cannot be empty"
        elif not resolved_secret:
            out["oidc_client_id"] = "set, but no OIDC client secret is provided or stored"
        if "openid" not in self.oidc_scopes.split():
            out["oidc_scopes"] = "must include openid"
        for name in ("oidc_username_claim", "oidc_display_name_claim", "oidc_groups_claim"):
            if not getattr(self, name).strip():
                out[name] = "cannot be empty"
        if not self.public_url or not re.fullmatch(
            r"(https://[^\s/]+|http://(localhost|127\.0\.0\.1)(:\d+)?)/?",
            self.public_url,
        ):
            out["public_url"] = (
                "must be https://… (or http://localhost in development), without a path"
            )
        if self.oidc_ca_pem and "-----BEGIN CERTIFICATE-----" not in self.oidc_ca_pem:
            out["oidc_ca_pem"] = "must be a PEM certificate (-----BEGIN CERTIFICATE-----)"
        return out

    def bind_name(self, username: str) -> str:
        """The name a user binds as: the template with `{username}` replaced."""
        return self.bind_template.replace("{username}", username)

    def redirect_uri(self) -> str:
        """Where the OIDC provider sends users back to; registered at the IdP."""
        return f"{(self.public_url or '').rstrip('/')}/auth/oidc/callback"


def _read_pem(path_str: str) -> str | None:
    cleaned = path_str.strip()
    if not cleaned:
        return None
    path = Path(cleaned).expanduser()
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def from_environment() -> Directory:
    s = settings()
    method = s.login_method.strip().lower()
    if method not in ("local", "ldap", "oidc"):
        method = "local"
    return Directory(
        method=method,
        local_login=s.local_login,
        url=s.ldap_url.strip() or None,
        bind_template=s.ldap_bind_template or "{username}",
        base_dn=s.ldap_base_dn.strip(),
        user_attribute=s.ldap_user_attribute.strip() or "sAMAccountName",
        display_name_attribute=s.ldap_display_name_attribute.strip() or "displayName",
        search_bind_dn=s.ldap_search_bind_dn.strip() or None,
        admin_group=s.ldap_admin_group.strip() or None,
        rule_builder_group=s.ldap_rule_builder_group.strip() or None,
        ca_pem=_read_pem(s.ldap_ca_file),
        timeout_s=s.ldap_timeout_s,
        oidc_issuer=s.oidc_issuer.strip() or None,
        oidc_client_id=s.oidc_client_id.strip(),
        oidc_scopes=s.oidc_scopes.strip() or "openid profile email",
        oidc_username_claim=s.oidc_username_claim.strip() or "preferred_username",
        oidc_display_name_claim=s.oidc_display_name_claim.strip() or "name",
        oidc_groups_claim=s.oidc_groups_claim.strip() or "groups",
        oidc_admin_group=s.oidc_admin_group.strip() or None,
        oidc_rule_builder_group=s.oidc_rule_builder_group.strip() or None,
        oidc_ca_pem=_read_pem(s.oidc_ca_file),
        public_url=s.public_url.strip() or None,
    )


async def load(session: AsyncSession) -> Directory:
    """Environment defaults overlaid by settings saved in the database."""
    d = from_environment()
    row = await session.get(AppSetting, _KEY)
    if row is not None and isinstance(row.value, dict):
        saved = row.value
        for f in fields(Directory):
            if f.name in saved:
                setattr(d, f.name, saved[f.name])
    return d


async def save(session: AsyncSession, d: Directory) -> None:
    """Persist non-secret directory settings; they take effect from the next login."""
    data = asdict(d)
    row = await session.get(AppSetting, _KEY)
    now = datetime.now(UTC)
    if row is None:
        session.add(AppSetting(key=_KEY, value=data, updated_at=now))
    else:
        row.value = data
        row.updated_at = now
    await session.flush()


def describe(problems: dict[str, str]) -> str:
    return "; ".join(f"{field}: {message}" for field, message in problems.items())


def resolve_roles(
    groups: list[str],
    admin_group: str | None,
    rule_builder_group: str | None,
) -> tuple[bool, bool]:
    """Compute `(is_admin, is_rule_builder)` from a user's lowercased groups.

    When no `rule_builder_group` is configured, every directory user may work in
    Doctype factory (matching BACKLOG §9's admin-only split). When one is set,
    only admins and members of that group hold rule-builder rights (DESIGN §3).
    """
    lower = {g.casefold() for g in groups}
    is_admin = bool(admin_group and admin_group.casefold() in lower)
    is_rule_builder = is_admin or not rule_builder_group or rule_builder_group.casefold() in lower
    return is_admin, is_rule_builder


def format_roles(is_admin: bool, is_rule_builder: bool, rule_builder_group: str | None) -> str:
    roles = ["Document creator"]
    if is_rule_builder:
        note = "" if rule_builder_group else " (all users — no rule-builder group set)"
        roles.append(f"Rule builder{note}")
    if is_admin:
        roles.append("Administrator")
    return ", ".join(roles)


# --- LDAPS connection & lookup (blocking — run via asyncio.to_thread) -------


def _resolve_search_password(override: str | None) -> str:
    return override if override is not None else settings().ldap_search_bind_password


def _server(d: Directory, *, search_bind_password: str | None = None) -> ldap3.Server:
    if problems := d.problems(search_bind_password=search_bind_password):
        raise ValueError(describe(problems))
    if not d.url:
        raise ValueError("url: empty")
    tls = ldap3.Tls(
        validate=ssl.CERT_REQUIRED,
        version=ssl.PROTOCOL_TLS_CLIENT,
        ca_certs_data=d.ca_pem or None,
    )
    return ldap3.Server(d.url, use_ssl=True, tls=tls, connect_timeout=d.timeout_s)


def _connection(
    server: ldap3.Server, user: str, password: str, d: Directory
) -> ldap3.Connection:
    """A bound connection; raises LDAPBindError on wrong credentials."""
    return ldap3.Connection(
        server, user=user, password=password, auto_bind=True, receive_timeout=d.timeout_s
    )


def _probe(server: ldap3.Server, d: Directory) -> None:
    """Open a TLS connection without binding: verifies reachability and cert."""
    probe = ldap3.Connection(server, receive_timeout=d.timeout_s)
    probe.open()
    probe.unbind()


def _search_connection(
    server: ldap3.Server,
    conn: ldap3.Connection,
    d: Directory,
    *,
    search_bind_password: str | None = None,
) -> ldap3.Connection:
    if not d.search_bind_dn:
        return conn
    return _connection(
        server, d.search_bind_dn, _resolve_search_password(search_bind_password), d
    )


def _entry(search: ldap3.Connection, username: str, d: Directory) -> list[Any]:
    search.search(
        d.base_dn,
        f"({d.user_attribute}={escape_filter_chars(username)})",
        attributes=[d.display_name_attribute, "memberOf"],
    )
    return list(search.entries)


def _identity(entry: Any, username: str, d: Directory) -> tuple[str, list[str]]:
    attrs = entry.entry_attributes_as_dict
    names = attrs.get(d.display_name_attribute) or [username]
    groups = [
        str(g).casefold()
        for k, v in attrs.items()
        if k.casefold() == "memberof"
        for g in v
    ]
    return str(names[0]), sorted(set(groups))


def identity(
    username: str,
    password: str,
    d: Directory,
    *,
    search_bind_password: str | None = None,
) -> tuple[str, list[str]] | None:
    """Return `(display_name, groups)` for a valid directory user, or None.

    Blocking; raises `LDAPException` when the directory cannot be reached.
    """
    if not password:
        return None  # empty password would attempt an anonymous bind
    server = _server(d, search_bind_password=search_bind_password)
    try:
        conn = _connection(server, d.bind_name(username), password, d)
    except LDAPBindError:
        logger.warning("LDAP login refused: bind as {} failed", d.bind_name(username))
        return None
    search = conn
    try:
        search = _search_connection(
            server, conn, d, search_bind_password=search_bind_password
        )
        entries = _entry(search, username, d)
        if len(entries) != 1:
            logger.warning(
                "LDAP login refused: {} entries match ({}={}) under {}",
                len(entries),
                d.user_attribute,
                username,
                d.base_dn,
            )
            return None
        return _identity(entries[0], username, d)
    finally:
        if search is not conn:
            search.unbind()
        conn.unbind()


# --- Step-by-step quick test & test login ------------------------------------


class Steps:
    """Structured test steps: `{step, ok, detail, optional}`.

    `ok` is True (passed), False (failed), or None (skipped / not run).
    """

    def __init__(self, names: list[str], optional: frozenset[str] = frozenset()):
        self.names = names
        self.optional = optional
        self.steps: list[dict[str, Any]] = []

    def add(self, ok: bool | None, detail: str) -> None:
        name = self.names[len(self.steps)]
        self.steps.append(
            {"step": name, "ok": ok, "detail": detail, "optional": name in self.optional}
        )

    def ok(self, detail: str) -> None:
        self.add(True, detail)

    def skip(self, detail: str) -> None:
        self.add(None, detail)

    def fail(self, detail: str) -> list[dict[str, Any]]:
        self.add(False, detail)
        while len(self.steps) < len(self.names):
            self.add(None, "not run")
        return self.steps


def summarize_steps(steps: list[dict[str, Any]]) -> tuple[bool, str]:
    """Turn a step list into an unmistakable `(all_ok, headline)` verdict."""
    failed = [s for s in steps if s.get("ok") is False]
    if failed:
        first = failed[0]
        return False, f"Failed at {first['step']}: {first['detail']}"
    passed = sum(1 for s in steps if s.get("ok") is True)
    skipped = sum(1 for s in steps if s.get("ok") is None)
    extra = f" ({skipped} skipped)" if skipped else ""
    return True, f"All {passed} checks passed{extra} — ready to use."


def check(
    d: Directory,
    *,
    search_bind_password: str | None = None,
) -> list[dict[str, Any]]:
    """Quick test for LDAPS settings without any user credentials. Blocking."""
    t = Steps(
        [
            "Settings",
            "LDAPS connection & TLS",
            "Lookup account",
            "Base DN",
            "Admin group",
            "Rule builder group",
        ],
        frozenset({"Lookup account", "Base DN", "Admin group", "Rule builder group"}),
    )
    if problems := d.problems(search_bind_password=search_bind_password):
        return t.fail(describe(problems))
    t.ok("All required LDAPS fields look valid.")

    server = _server(d, search_bind_password=search_bind_password)
    try:
        _probe(server, d)
    except LDAPException as exc:
        return t.fail(f"{type(exc).__name__}: {exc}")
    t.ok(f"Connected over TLS to {d.url} and verified the server certificate.")

    if not d.search_bind_dn:
        t.skip("Not configured — users' entries are read with their own bind.")
        t.skip("Needs a lookup account; use Test AD login below to verify Base DN.")
        t.skip("Needs a lookup account; use Test AD login below to verify Admin group.")
        t.skip("Needs a lookup account; use Test AD login below to verify Rule builder group.")
        return t.steps

    try:
        conn = _connection(
            server, d.search_bind_dn, _resolve_search_password(search_bind_password), d
        )
    except LDAPBindError:
        return t.fail(
            f"Bind as {d.search_bind_dn} was refused — check the DN and lookup password."
        )
    except LDAPException as exc:
        return t.fail(f"{type(exc).__name__}: {exc}")

    try:
        t.ok(f"Bound as {d.search_bind_dn}.")
        try:
            conn.search(d.base_dn, "(objectClass=*)", search_scope=ldap3.BASE, attributes=[])
        except LDAPException as exc:
            return t.fail(f"{type(exc).__name__}: {exc}")
        if not conn.entries:
            return t.fail(
                f"{d.base_dn} was not found or the lookup account cannot read it."
            )
        t.ok(f"Found {d.base_dn} — user entries can be searched under it.")

        for group_dn, empty_note, ok_note in (
            (
                d.admin_group,
                "Not set — only local admin accounts can administer LCF.",
                "its members are LCF administrators.",
            ),
            (
                d.rule_builder_group,
                "Not set — every signed-in AD user can use Doctype factory.",
                "its members can edit and publish document types.",
            ),
        ):
            if not group_dn:
                t.skip(empty_note)
                continue
            try:
                conn.search(group_dn, "(objectClass=*)", search_scope=ldap3.BASE, attributes=[])
            except LDAPException as exc:
                return t.fail(f"{group_dn} not found ({type(exc).__name__}: {exc})")
            if not conn.entries:
                return t.fail(f"{group_dn} was not found in the directory.")
            t.ok(f"Found {group_dn} — {ok_note}")
        return t.steps
    finally:
        conn.unbind()


def test_login(
    d: Directory,
    username: str,
    password: str,
    *,
    search_bind_password: str | None = None,
) -> list[dict[str, Any]]:
    """Test a full LDAPS login with a real user's credentials. Blocking."""
    t = Steps(["Bind as user", "Directory entry", "Groups", "Roles in LCF"])
    if problems := d.problems(search_bind_password=search_bind_password):
        return t.fail(describe(problems))
    if not password:
        return t.fail("Enter the test user's password.")

    server = _server(d, search_bind_password=search_bind_password)
    bind_name = d.bind_name(username)
    try:
        conn = _connection(server, bind_name, password, d)
    except LDAPBindError:
        return t.fail(
            f"Bind as {bind_name} was refused — check the bind template, username, or password."
        )
    except LDAPException as exc:
        return t.fail(f"{type(exc).__name__}: {exc}")
    t.ok(f"Bound as {bind_name}.")

    search = conn
    try:
        try:
            search = _search_connection(
                server, conn, d, search_bind_password=search_bind_password
            )
            entries = _entry(search, username, d)
        except LDAPException as exc:
            return t.fail(f"{type(exc).__name__}: {exc}")
        if len(entries) != 1:
            return t.fail(
                f"Found {len(entries)} entries for ({d.user_attribute}={username}) "
                f"under {d.base_dn}; exactly 1 is required."
            )
        display_name, groups = _identity(entries[0], username, d)
        t.ok(f"{entries[0].entry_dn} — display name: {display_name}")
        if groups:
            preview = ", ".join(groups[:5]) + (", …" if len(groups) > 5 else "")
            t.ok(f"{len(groups)} memberOf group(s): {preview}")
        else:
            t.ok("No memberOf groups on this entry (can still sign in as a regular user).")
        is_admin, is_rule_builder = resolve_roles(groups, d.admin_group, d.rule_builder_group)
        t.ok(format_roles(is_admin, is_rule_builder, d.rule_builder_group))
        return t.steps
    finally:
        if search is not conn:
            search.unbind()
        conn.unbind()
