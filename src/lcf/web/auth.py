"""HTTP-layer authentication helpers: cookies, current user, safe redirects.

Keeps HTTP concerns (cookies, headers, Starlette requests) cleanly inside
`lcf.web`, leaving `lcf.services.auth` completely free of web imports.
"""

from __future__ import annotations

from fastapi import Request, Response

from lcf.core.config import settings
from lcf.services import auth

SESSION_COOKIE = "lcf_session"
OIDC_STATE_COOKIE = "lcf_oidc_state"
OIDC_COOKIE_PATH = "/auth/oidc"


def token_of(request: Request) -> str | None:
    """Extract a session token from an Authorization Bearer header or cookie."""
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        return header.removeprefix("Bearer ").strip() or None
    return request.cookies.get(SESSION_COOKIE)


def current_user(request: Request) -> auth.User | None:
    return getattr(request.state, "user", None)


def require_user(request: Request) -> auth.User:
    """Return the signed-in user on routes already gated by `access_gate`."""
    user = current_user(request)
    if user is None:
        raise RuntimeError("require_user called without an authenticated user")
    return user


def actor_of(request: Request) -> str:
    """The username recorded on revisions and proposal decisions."""
    user = current_user(request)
    return user.username if user is not None else "local"


def client_address(request: Request) -> str | None:
    return request.client.host if request.client else None


def cookie_is_secure(request: Request) -> bool:
    """Whether to set the `Secure` attribute on auth cookies.

    In `auto` mode, follows the actual transport (`https` scheme or
    `X-Forwarded-Proto: https`), because a browser drops a `Secure` cookie sent
    over plain HTTP. Set `LCF_COOKIE_SECURE=true` to require HTTPS strictly.
    """
    mode = settings().cookie_secure.strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    if request.url.scheme == "https":
        return True
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(settings().session_hours * 3600),
        httponly=True,
        secure=cookie_is_secure(request),
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=cookie_is_secure(request),
        samesite="lax",
        path="/",
    )


def safe_next(raw: str | None) -> str:
    """Allow only same-origin relative redirect targets after sign-in."""
    if not raw:
        return "/"
    cleaned = raw.strip()
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return "/"
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return "/"
    return cleaned


def is_rule_builder_route(method: str, path: str) -> bool:
    """Routes in Doctype factory that create, edit, publish, or manage types.

    Document creators may still read published document types (GET `/doc-types`,
    `/doc-types/{key}/versions/{v}`) so links from a document keep working,
    while every authoring/draft/mutation route requires rule-builder or admin
    rights (DESIGN §3).
    """
    if not path.startswith("/doc-types"):
        return False
    if method.upper() not in ("GET", "HEAD", "OPTIONS"):
        return True
    if path == "/doc-types/new" or path.startswith("/doc-types/drafts"):
        return True
    return path.endswith("/edit")
