"""Login through an OpenID Connect provider (Keycloak, Entra ID, Authentik, …).

Authorization Code flow with PKCE as a confidential client: `start` sends the
browser to the provider with a fresh state, nonce and S256 code challenge; the
provider sends the browser back to `{public_url}/auth/oidc/callback`, where
`finish` exchanges the code for tokens (client secret in HTTP Basic, plus PKCE
code_verifier) and reads the user from the ID token and userinfo endpoint.

Per OpenID Connect Core 1.0 §3.1.3.7 (6), the ID token arrives directly from the
HTTPS token endpoint over verified TLS in exchange for a code bound to this
client and PKCE verifier; its issuer, audience, expiry and nonce are checked.

Pending logins live in `oidc_login` for ten minutes. A real login's state is
also stored in an HttpOnly cookie of the browser that started it to prevent
login CSRF. An admin test login carries the unsaved settings in `oidc_login`
(never its client secret, which stays in a short-lived in-memory map if
unsaved) and records its step-by-step result without touching any session.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import ssl
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

import httpx2
from sqlalchemy import CursorResult, delete
from sqlalchemy.ext.asyncio import AsyncSession

from lcf.core.config import settings
from lcf.models.tables import OidcLogin
from lcf.services.directory import Directory, Steps, describe

PENDING_MINUTES = 10
TIMEOUT_S = 10
LEEWAY_S = 60

# Short-lived in-memory store for an unsaved client secret during an admin's
# interactive OIDC test login, keyed by state -> (expires_monotonic, secret).
# Keeps unsaved secrets completely out of the database.
_TEST_SECRETS: dict[str, tuple[float, str]] = {}


class LoginError(Exception):
    """An OIDC login or check that did not complete; never contains secrets."""


def _prune_test_secrets() -> None:
    now = time.monotonic()
    stale = [k for k, (exp, _) in _TEST_SECRETS.items() if exp <= now]
    for k in stale:
        _TEST_SECRETS.pop(k, None)


def _store_test_secret(state: str, secret: str) -> None:
    _prune_test_secrets()
    _TEST_SECRETS[state] = (time.monotonic() + PENDING_MINUTES * 60, secret)


def pop_test_secret(state: str) -> str | None:
    _prune_test_secrets()
    entry = _TEST_SECRETS.pop(state, None)
    return entry[1] if entry is not None else None


def _client(d: Directory) -> httpx2.Client:
    verify: ssl.SSLContext | bool = True
    if d.oidc_ca_pem:
        verify = ssl.create_default_context(cadata=d.oidc_ca_pem)
    return httpx2.Client(verify=verify, timeout=TIMEOUT_S)


def _secret(override: str | None = None) -> str:
    secret = override if override else settings().oidc_client_secret
    if not secret:
        raise LoginError("OIDC client secret is not set.")
    return secret


def _json(r: httpx2.Response, what: str) -> dict[str, Any]:
    try:
        data = r.json()
    except ValueError as exc:
        raise LoginError(f"{what}: HTTP {r.status_code}, response was not JSON") from exc
    if not isinstance(data, dict):
        raise LoginError(f"{what}: HTTP {r.status_code}, response was not a JSON object")
    return data


def _error(r: httpx2.Response) -> str:
    try:
        data = r.json()
    except ValueError:
        return ""
    return str(data.get("error", "")) if isinstance(data, dict) else ""


def discovery(d: Directory) -> dict[str, Any]:
    """Fetch and validate the provider's OIDC discovery document. Blocking."""
    issuer = (d.oidc_issuer or "").rstrip("/")
    url = f"{issuer}/.well-known/openid-configuration"
    with _client(d) as http:
        r = http.get(url)
    if r.status_code != 200:
        raise LoginError(f"discovery: HTTP {r.status_code} from {url}")
    doc = _json(r, "discovery")
    if str(doc.get("issuer", "")).rstrip("/") != issuer:
        raise LoginError(
            f"discovery: document reports issuer {doc.get('issuer')!r}, expected {issuer!r}"
        )
    for key in ("authorization_endpoint", "token_endpoint"):
        if not doc.get(key):
            raise LoginError(f"discovery: missing {key}")
    return doc


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def start(
    session: AsyncSession,
    d: Directory,
    *,
    test_by: UUID | None = None,
    client_secret: str | None = None,
) -> tuple[str, str]:
    """Begin an OIDC authorization request; returns `(authorize_url, state)`.

    Discovery runs in a worker thread before touching the database session so no
    DB transaction is held open across network I/O.
    """
    if problems := d.problems(oidc_client_secret=client_secret):
        raise LoginError(describe(problems))
    doc = await asyncio.to_thread(discovery, d)

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=PENDING_MINUTES)

    await session.execute(delete(OidcLogin).where(OidcLogin.created_at < cutoff))
    session.add(
        OidcLogin(
            state=state,
            nonce=nonce,
            verifier=verifier,
            test_by=test_by,
            settings=asdict(d) if test_by is not None else None,
            created_at=now,
        )
    )
    await session.flush()

    if test_by is not None and client_secret:
        _store_test_secret(state, client_secret)

    query = urlencode(
        {
            "response_type": "code",
            "client_id": d.oidc_client_id,
            "redirect_uri": d.redirect_uri(),
            "scope": d.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
    )
    return f"{doc['authorization_endpoint']}?{query}", state


async def pending(session: AsyncSession, state: str) -> dict[str, Any] | None:
    """Return a pending login row if it exists and has not expired."""
    row = await session.get(OidcLogin, state)
    if row is None:
        return None
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if created < datetime.now(UTC) - timedelta(minutes=PENDING_MINUTES):
        return None
    return {
        "state": row.state,
        "nonce": row.nonce,
        "verifier": row.verifier,
        "test_by": row.test_by,
        "settings": Directory(**row.settings) if isinstance(row.settings, dict) else None,
        "result": row.result,
        "created_at": created,
    }


async def take(session: AsyncSession, state: str) -> bool:
    """Consume a pending login state atomically; True only for the first caller."""
    result = cast(
        CursorResult[Any],
        await session.execute(delete(OidcLogin).where(OidcLogin.state == state)),
    )
    return (result.rowcount or 0) > 0


async def keep_result(session: AsyncSession, state: str, steps: list[dict[str, Any]]) -> None:
    row = await session.get(OidcLogin, state)
    if row is not None:
        row.result = steps
        await session.flush()


def _claims(id_token: str) -> dict[str, Any]:
    try:
        payload = id_token.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        data = json.loads(decoded)
    except (IndexError, ValueError) as exc:
        raise LoginError("the ID token is not a valid JWT") from exc
    if not isinstance(data, dict):
        raise LoginError("the ID token payload is not a JSON object")
    return data


def _check(claims: dict[str, Any], issuer: str, client_id: str, nonce: str) -> None:
    if str(claims.get("iss", "")).rstrip("/") != issuer.rstrip("/"):
        raise LoginError(f"the ID token's issuer is {claims.get('iss')!r}")
    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    if client_id not in audiences or (len(audiences) > 1 and claims.get("azp") != client_id):
        raise LoginError("the ID token is not intended for this client")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time() - LEEWAY_S:
        raise LoginError("the ID token has expired")
    if claims.get("nonce") != nonce:
        raise LoginError("the ID token's nonce does not match this login")


def finish(
    d: Directory,
    p: dict[str, Any],
    code: str,
    *,
    client_secret: str | None = None,
) -> dict[str, Any]:
    """Exchange the authorization code and extract user identity & groups. Blocking."""
    doc = discovery(d)
    secret = _secret(client_secret)
    with _client(d) as http:
        r = http.post(
            doc["token_endpoint"],
            auth=(d.oidc_client_id, secret),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": d.redirect_uri(),
                "code_verifier": p["verifier"],
            },
        )
        if r.status_code != 200:
            raise LoginError(f"token endpoint: HTTP {r.status_code} {_error(r)}".strip())
        tokens = _json(r, "token endpoint")
        if "id_token" not in tokens:
            raise LoginError("token response has no id_token — is 'openid' in the scopes?")
        claims = _claims(str(tokens["id_token"]))
        _check(claims, str(doc["issuer"]), d.oidc_client_id, str(p["nonce"]))
        # Userinfo may carry claims (often groups) omitted from the ID token;
        # require the same subject before merging.
        if doc.get("userinfo_endpoint") and tokens.get("access_token"):
            u = http.get(
                str(doc["userinfo_endpoint"]),
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            info = _json(u, "userinfo endpoint") if u.status_code == 200 else {}
            if info.get("sub") == claims.get("sub"):
                claims = {**info, **claims}

    username = claims.get(d.oidc_username_claim)
    if not isinstance(username, str) or not username.strip():
        raise LoginError(
            f"missing {d.oidc_username_claim!r} claim; received claims: {', '.join(sorted(claims))}"
        )
    display_name = claims.get(d.oidc_display_name_claim)
    raw_groups = claims.get(d.oidc_groups_claim) or []
    groups = sorted(
        {str(g).casefold() for g in (raw_groups if isinstance(raw_groups, list) else [raw_groups])}
    )
    return {
        "username": username.strip().casefold(),
        "display_name": (
            display_name if isinstance(display_name, str) and display_name.strip() else username
        ),
        "groups": groups,
        "claims": sorted(claims),
    }


def check(
    d: Directory,
    *,
    client_secret: str | None = None,
) -> list[dict[str, Any]]:
    """Quick test for OIDC settings without a user login. Blocking.

    Checks settings completeness, OIDC discovery over verified TLS, and client
    credentials against the token endpoint.
    """
    t = Steps(["Settings", "OIDC discovery", "Client credentials"])
    if problems := d.problems(oidc_client_secret=client_secret):
        return t.fail(describe(problems))
    t.ok(f"Valid — register {d.redirect_uri()} as the Redirect URI at your provider.")

    try:
        doc = discovery(d)
    except (LoginError, httpx2.HTTPError) as exc:
        return t.fail(str(exc) or type(exc).__name__)
    t.ok(f"Discovered {d.oidc_issuer} (authorize at {doc['authorization_endpoint']}).")

    try:
        secret = _secret(client_secret)
        with _client(d) as http:
            r = http.post(
                str(doc["token_endpoint"]),
                auth=(d.oidc_client_id, secret),
                data={"grant_type": "client_credentials"},
            )
    except (LoginError, httpx2.HTTPError) as exc:
        return t.fail(str(exc) or type(exc).__name__)

    ct = r.headers.get("content-type", "")
    err = r.json().get("error") if r.content and ct.startswith("application/json") else None
    if r.status_code == 200 or err in (
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    ):
        t.ok(f"Client {d.oidc_client_id!r} and its secret were accepted by the token endpoint.")
    elif err == "invalid_client":
        return t.fail(f"Client {d.oidc_client_id!r} or its client secret was refused.")
    else:
        return t.fail(f"Token endpoint returned HTTP {r.status_code} {err or ''}".strip())
    return t.steps
