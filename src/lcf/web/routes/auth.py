"""Sign-in, sign-out, OIDC callback, and administrator auth configuration.

Administrators configure LDAPS (Active Directory) or OIDC directly in the app,
test unsaved settings with one click before saving, run a live test sign-in as
a real directory/OIDC user, and manage local and external accounts.
"""

from __future__ import annotations

import asyncio
import math
import secrets
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import httpx2
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from ldap3.core.exceptions import LDAPException
from loguru import logger

from lcf.core.config import settings
from lcf.core.db import session
from lcf.services import auth, directory, events, oidc, setup
from lcf.web.auth import (
    OIDC_COOKIE_PATH,
    OIDC_STATE_COOKIE,
    clear_session_cookie,
    client_address,
    cookie_is_secure,
    current_user,
    require_user,
    safe_next,
    set_session_cookie,
    token_of,
)
from lcf.web.pages import page, redirect

router = APIRouter()


# --- Sign in & sign out ------------------------------------------------------


_LOGIN_ERRORS = {
    "oidc": "Sign-in at the identity provider did not complete. Please try again.",
    "disabled": "This account has been disabled. Contact an administrator.",
    "session": "Your session has ended. Please sign in again.",
}


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/", error: str = ""):
    if current_user(request) is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    async with session() as s:
        d = await directory.load(s)
    return page(
        request,
        "login.html",
        directory=d,
        next_url=safe_next(next),
        error=_LOGIN_ERRORS.get(error, ""),
        username="",
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    form = await request.form()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    next_url = safe_next(str(form.get("next") or "/"))
    address = client_address(request)
    logged_name = auth.login_name(username)

    async with session() as s:
        d = await directory.load(s)
        wait = await auth.login_wait(s, username, address)

    if wait is not None:
        await auth.record_login_event("blocked", username=logged_name, address=address)
        minutes = max(1, math.ceil(wait / 60))
        return page(
            request,
            "login.html",
            directory=d,
            next_url=next_url,
            error=f"Too many failed sign-in attempts. Try again in {minutes} minute(s).",
            username=username,
            status_code=429,
        )

    try:
        result = await auth.login(username, password)
    except LDAPException as exc:
        logger.error(
            "LDAPS sign-in failed — directory unreachable: {}: {}", type(exc).__name__, exc
        )
        await auth.record_login_event(
            "error",
            username=logged_name,
            address=address,
            method="ldap",
            error=type(exc).__name__,
        )
        return page(
            request,
            "login.html",
            directory=d,
            next_url=next_url,
            error="The directory server could not be reached. Please try again later.",
            username=username,
            status_code=503,
        )

    if result is None:
        await auth.record_login_event("failed", username=logged_name, address=address)
        return page(
            request,
            "login.html",
            directory=d,
            next_url=next_url,
            error="Incorrect username or password, or the account is disabled.",
            username=username,
            status_code=401,
        )

    user, token, method = result
    await auth.record_login_event("success", username=user.username, address=address, method=method)
    response = RedirectResponse(next_url, status_code=303)
    set_session_cookie(response, request, token)
    return response


@router.post("/logout")
async def logout_submit(request: Request):
    token = token_of(request)
    user = current_user(request)
    if token:
        async with session() as s:
            await auth.logout(s, token)
            if user is not None:
                await events.record(
                    "auth.logout",
                    f"Signed out {user.username}",
                    category="auth",
                    meta={"username": user.username},
                    session=s,
                )
    response = redirect(request, "/login")
    clear_session_cookie(response, request)
    return response


# --- OpenID Connect flow -----------------------------------------------------


def _clear_oidc_cookie(response: RedirectResponse, request: Request) -> RedirectResponse:
    response.delete_cookie(
        OIDC_STATE_COOKIE,
        path=OIDC_COOKIE_PATH,
        httponly=True,
        secure=cookie_is_secure(request),
        samesite="lax",
    )
    return response


@router.get("/auth/oidc/login")
async def oidc_login_start(request: Request, next: str = "/"):
    async with session() as s:
        d = await directory.load(s)
        if d.method != "oidc":
            return RedirectResponse("/login?error=oidc", status_code=303)
        try:
            url, state = await oidc.start(s, d)
        except (oidc.LoginError, httpx2.HTTPError) as exc:
            logger.error("OIDC sign-in could not start: {}", exc)
            return RedirectResponse("/login?error=oidc", status_code=303)

    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        OIDC_STATE_COOKIE,
        f"{state}|{safe_next(next)}",
        max_age=oidc.PENDING_MINUTES * 60,
        path=OIDC_COOKIE_PATH,
        httponly=True,
        secure=cookie_is_secure(request),
        samesite="lax",
    )
    return response


@router.get("/auth/oidc/callback")
async def oidc_callback(
    request: Request, state: str = "", code: str = "", error: str = ""
):
    address = client_address(request)
    async with session() as s:
        p = await oidc.pending(s, state) if state else None

    refused: str | None = "unknown or expired state" if p is None else None
    next_url = "/"

    if p is not None and p["test_by"] is None:
        raw_cookie = request.cookies.get(OIDC_STATE_COOKIE, "")
        cookie_state, _, cookie_next = raw_cookie.partition("|")
        next_url = safe_next(cookie_next)
        if not secrets.compare_digest(cookie_state, state):
            refused = "state not started by this browser"
        else:
            async with session() as s:
                if not await oidc.take(s, state):
                    refused = "unknown or expired state"

    if refused or p is None:
        await auth.record_login_event(
            "failed", address=address, method="oidc", error=refused or "unknown state"
        )
        return _clear_oidc_cookie(RedirectResponse("/login?error=oidc", status_code=303), request)

    is_test = p["test_by"] is not None
    if is_test:
        d = p["settings"]
        if d is None:
            return RedirectResponse("/admin/auth", status_code=303)
        test_secret = oidc.pop_test_secret(state)
    else:
        async with session() as s:
            d = await directory.load(s)
        test_secret = None

    steps = directory.Steps(
        ["Provider sign-in", "ID token & claims", "User identity", "Groups", "Roles in LCF"]
    )
    try:
        if error:
            raise oidc.LoginError(f"provider returned {error!r}")
        steps.ok("Signed in at the identity provider.")
        found = await asyncio.to_thread(oidc.finish, d, p, code, client_secret=test_secret)
        steps.ok(f"ID token verified — claims received: {', '.join(found['claims'])}")
    except (oidc.LoginError, httpx2.HTTPError) as exc:
        detail = str(exc) or type(exc).__name__
        if is_test:
            async with session() as s:
                await oidc.keep_result(s, state, steps.fail(detail))
            return RedirectResponse(
                f"/admin/auth/oidc-test?{urlencode({'state': state})}", status_code=303
            )
        await auth.record_login_event("failed", address=address, method="oidc", error=detail)
        logger.warning("OIDC sign-in failed: {}", detail)
        return _clear_oidc_cookie(RedirectResponse("/login?error=oidc", status_code=303), request)

    if is_test:
        steps.ok(f"{found['username']} ({found['display_name']})")
        groups = found["groups"]
        if groups:
            preview = ", ".join(groups[:5]) + (", …" if len(groups) > 5 else "")
            steps.ok(f"{len(groups)} group(s) from {d.oidc_groups_claim!r}: {preview}")
        else:
            steps.ok(
                f"No groups in claim {d.oidc_groups_claim!r} "
                "(users can still sign in as regular creators)."
            )
        is_admin, is_rb = directory.resolve_roles(
            groups, d.oidc_admin_group, d.oidc_rule_builder_group
        )
        steps.ok(directory.format_roles(is_admin, is_rb, d.oidc_rule_builder_group))
        async with session() as s:
            await oidc.keep_result(s, state, steps.steps)
        return RedirectResponse(
            f"/admin/auth/oidc-test?{urlencode({'state': state})}", status_code=303
        )

    async with session() as s:
        signed_in = await auth.oidc_login(
            s,
            found["username"],
            found["display_name"],
            found["groups"],
            admin_group=d.oidc_admin_group,
            rule_builder_group=d.oidc_rule_builder_group,
        )
    if signed_in is None:
        await auth.record_login_event(
            "failed",
            username=found["username"],
            address=address,
            method="oidc",
            error="account disabled",
        )
        return _clear_oidc_cookie(
            RedirectResponse("/login?error=disabled", status_code=303), request
        )

    user, token = signed_in
    await auth.record_login_event("success", username=user.username, address=address, method="oidc")
    response = _clear_oidc_cookie(RedirectResponse(next_url, status_code=303), request)
    set_session_cookie(response, request, token)
    return response


# --- Admin: Authentication & Accounts ---------------------------------------


def _directory_from_form(
    form: Any, base: directory.Directory
) -> tuple[directory.Directory, str | None, str | None]:
    """Parse auth form fields onto a copy of `base`, returning `(d, ldap_pw, oidc_secret)`."""
    method = str(form.get("method") or base.method).strip().lower()
    if method not in ("local", "ldap", "oidc"):
        method = base.method

    def opt(key: str, default: str | None) -> str | None:
        if key not in form:
            return default
        val = str(form.get(key) or "").strip()
        return val or None

    def req(key: str, default: str) -> str:
        if key not in form:
            return default
        return str(form.get(key) or "").strip()

    try:
        timeout_s = int(str(form.get("timeout_s") or base.timeout_s).strip())
    except ValueError:
        timeout_s = base.timeout_s

    # Checkboxes submit only when checked; a hidden sentinel `local_login_present`
    # distinguishes an unchecked box from a form that did not include the field.
    if "local_login_present" in form:
        local_login = form.get("local_login") in ("1", "true", "on", "yes")
    else:
        local_login = base.local_login
    if method == "local":
        local_login = True

    d = directory.Directory(
        method=method,
        local_login=local_login,
        url=opt("url", base.url),
        bind_template=req("bind_template", base.bind_template),
        base_dn=req("base_dn", base.base_dn),
        user_attribute=req("user_attribute", base.user_attribute),
        display_name_attribute=req("display_name_attribute", base.display_name_attribute),
        search_bind_dn=opt("search_bind_dn", base.search_bind_dn),
        admin_group=opt("admin_group", base.admin_group),
        rule_builder_group=opt("rule_builder_group", base.rule_builder_group),
        ca_pem=opt("ca_pem", base.ca_pem),
        timeout_s=timeout_s,
        oidc_issuer=opt("oidc_issuer", base.oidc_issuer),
        oidc_client_id=req("oidc_client_id", base.oidc_client_id),
        oidc_scopes=req("oidc_scopes", base.oidc_scopes),
        oidc_username_claim=req("oidc_username_claim", base.oidc_username_claim),
        oidc_display_name_claim=req("oidc_display_name_claim", base.oidc_display_name_claim),
        oidc_groups_claim=req("oidc_groups_claim", base.oidc_groups_claim),
        oidc_admin_group=opt("oidc_admin_group", base.oidc_admin_group),
        oidc_rule_builder_group=opt("oidc_rule_builder_group", base.oidc_rule_builder_group),
        oidc_ca_pem=opt("oidc_ca_pem", base.oidc_ca_pem),
        public_url=opt("public_url", base.public_url),
    )

    typed_ldap_pw = str(form.get("search_bind_password") or "") or None
    typed_oidc_secret = str(form.get("oidc_client_secret") or "") or None
    return d, typed_ldap_pw, typed_oidc_secret


def _auth_secrets_context() -> dict[str, Any]:
    s = settings()
    return {
        "ldap_pw_set": bool(s.ldap_search_bind_password),
        "ldap_pw_shadowed": bool(setup.shadowed(["LCF_LDAP_SEARCH_BIND_PASSWORD"])),
        "oidc_secret_set": bool(s.oidc_client_secret),
        "oidc_secret_shadowed": bool(setup.shadowed(["LCF_OIDC_CLIENT_SECRET"])),
    }


@router.get("/admin/auth", response_class=HTMLResponse)
async def admin_auth_page(request: Request):
    async with session() as s:
        d = await directory.load(s)
        users = await auth.list_users(s)
    # Suggest the current request origin as Public URL when none is configured yet.
    suggested_public_url = str(request.base_url).rstrip("/")
    return page(
        request,
        "admin_auth.html",
        directory=d,
        users=users,
        suggested_public_url=suggested_public_url,
        me=current_user(request),
        **_auth_secrets_context(),
    )


@router.post("/admin/auth/check", response_class=HTMLResponse)
async def admin_auth_check(request: Request):
    """Quick test: verify unsaved settings (connection, TLS, discovery, client)."""
    form = await request.form()
    async with session() as s:
        base = await directory.load(s)
    d, typed_ldap_pw, typed_oidc_secret = _directory_from_form(form, base)

    if d.method == "local":
        steps = [
            {
                "step": "Local authentication",
                "ok": True,
                "detail": "Local accounts in the database are active — no external server needed.",
                "optional": False,
            }
        ]
    elif d.method == "ldap":
        steps = await asyncio.to_thread(
            directory.check, d, search_bind_password=typed_ldap_pw
        )
    else:
        steps = await asyncio.to_thread(oidc.check, d, client_secret=typed_oidc_secret)

    all_ok, headline = directory.summarize_steps(steps)
    return page(
        request,
        "partials/auth_steps.html",
        steps=steps,
        all_ok=all_ok,
        headline=headline,
        title="Quick test",
    )


@router.post("/admin/auth/test-ldap", response_class=HTMLResponse)
async def admin_auth_test_ldap(request: Request):
    """Test a real AD / LDAPS user login with current unsaved settings."""
    form = await request.form()
    async with session() as s:
        base = await directory.load(s)
    d, typed_ldap_pw, _ = _directory_from_form(form, base)
    d.method = "ldap"

    raw_user = str(form.get("test_username") or "")
    test_pw = str(form.get("test_password") or "")
    name = auth.normalize_username(raw_user)
    if name is None:
        steps = [
            {
                "step": "Bind as user",
                "ok": False,
                "detail": "Enter a valid username to test.",
                "optional": False,
            }
        ]
    else:
        steps = await asyncio.to_thread(
            directory.test_login, d, name, test_pw, search_bind_password=typed_ldap_pw
        )

    all_ok, headline = directory.summarize_steps(steps)
    return page(
        request,
        "partials/auth_steps.html",
        steps=steps,
        all_ok=all_ok,
        headline=headline,
        title="Test AD login",
    )


@router.post("/admin/auth/test-oidc")
async def admin_auth_test_oidc(request: Request) -> JSONResponse:
    """Start an interactive OIDC test sign-in with current unsaved settings."""
    form = await request.form()
    user = require_user(request)
    async with session() as s:
        base = await directory.load(s)
    d, _, typed_oidc_secret = _directory_from_form(form, base)
    d.method = "oidc"

    try:
        async with session() as s:
            url, state = await oidc.start(
                s, d, test_by=user.id, client_secret=typed_oidc_secret
            )
    except (oidc.LoginError, httpx2.HTTPError) as exc:
        return JSONResponse({"error": str(exc) or type(exc).__name__}, status_code=422)
    return JSONResponse({"url": url, "state": state})


@router.get("/admin/auth/oidc-test", response_class=HTMLResponse)
async def admin_auth_oidc_test_page(request: Request, state: str = ""):
    """Popup landing page after OIDC test callback."""
    user = require_user(request)
    async with session() as s:
        p = await oidc.pending(s, state) if state else None
    if p is None or p["test_by"] != user.id:
        return page(
            request,
            "admin_oidc_test.html",
            state=state,
            steps=None,
            all_ok=False,
            headline="No matching OIDC test sign-in found, or it has expired.",
        )
    steps = p["result"] or []
    all_ok, headline = (
        directory.summarize_steps(steps) if steps else (False, "Test did not finish.")
    )
    return page(
        request,
        "admin_oidc_test.html",
        state=state,
        steps=steps,
        all_ok=all_ok,
        headline=headline,
    )


@router.get("/admin/auth/oidc-test/{state}", response_class=HTMLResponse)
async def admin_auth_oidc_test_partial(request: Request, state: str):
    """HTML fragment swapped into `/admin/auth` when the OIDC test popup reports back."""
    user = require_user(request)
    async with session() as s:
        p = await oidc.pending(s, state)
    if p is None or p["test_by"] != user.id or not p["result"]:
        steps = [
            {
                "step": "OIDC test sign-in",
                "ok": False,
                "detail": "Test sign-in expired or not found.",
                "optional": False,
            }
        ]
    else:
        steps = p["result"]
    all_ok, headline = directory.summarize_steps(steps)
    return page(
        request,
        "partials/auth_steps.html",
        steps=steps,
        all_ok=all_ok,
        headline=headline,
        title="Test OIDC sign-in",
    )


@router.post("/admin/auth/save", response_class=HTMLResponse)
async def admin_auth_save(request: Request):
    """Validate and save authentication settings and any newly entered secrets."""
    form = await request.form()
    user = require_user(request)

    async with session() as s:
        base = await directory.load(s)
    d, typed_ldap_pw, typed_oidc_secret = _directory_from_form(form, base)

    problems = d.problems(
        search_bind_password=typed_ldap_pw,
        oidc_client_secret=typed_oidc_secret,
    )
    if problems:
        return page(
            request,
            "partials/auth_save.html",
            ok=False,
            message="Please fix these settings before saving:",
            problems=problems,
        )

    # Save any newly provided secret to `.env` (chmod 0600), respecting env var shadowing.
    secret_writes: dict[str, str] = {}
    if typed_ldap_pw:
        secret_writes["LCF_LDAP_SEARCH_BIND_PASSWORD"] = typed_ldap_pw
    if typed_oidc_secret:
        secret_writes["LCF_OIDC_CLIENT_SECRET"] = typed_oidc_secret

    if secret_writes:
        try:
            setup.write(secret_writes)
        except setup.Refused as exc:
            return page(
                request,
                "partials/auth_save.html",
                ok=False,
                message=str(exc),
                problems={},
            )

    async with session() as s:
        await directory.save(s, d)
        await events.record(
            "auth.admin",
            f"{user.username} saved authentication settings (method: {d.method})",
            category="auth",
            meta={"username": user.username, "method": d.method},
            session=s,
        )

    method_label = {
        "local": "Local accounts",
        "ldap": "LDAPS (Active Directory)",
        "oidc": "OpenID Connect (OIDC)",
    }.get(d.method, d.method)
    note = f"Saved — sign-in method is now {method_label}. Takes effect from the next sign-in."
    return page(request, "partials/auth_save.html", ok=True, message=note, problems={})


# --- Admin: Account management ----------------------------------------------


async def _accounts_panel(
    request: Request, *, notice: str | None = None, error: str | None = None
) -> HTMLResponse:
    async with session() as s:
        users = await auth.list_users(s)
    return page(
        request,
        "partials/admin_accounts.html",
        users=users,
        me=current_user(request),
        notice=notice,
        error=error,
    )


@router.post("/admin/auth/users", response_class=HTMLResponse)
async def admin_create_user(request: Request):
    form = await request.form()
    actor = require_user(request)
    username = str(form.get("username") or "").strip()
    display_name = str(form.get("display_name") or "").strip()
    password = str(form.get("password") or "")
    is_admin = form.get("is_admin") in ("1", "true", "on", "yes")
    is_rb = form.get("is_rule_builder") in ("1", "true", "on", "yes")
    try:
        async with session() as s:
            created = await auth.create_local_user(
                s,
                username,
                password,
                display_name,
                is_admin=is_admin,
                is_rule_builder=is_rb,
            )
            await events.record(
                "auth.admin",
                f"{actor.username} created local account {created.username}",
                category="auth",
                meta={"username": created.username, "actor": actor.username},
                session=s,
            )
    except ValueError as exc:
        return await _accounts_panel(request, error=str(exc))
    return await _accounts_panel(request, notice=f"Created local account {created.username}.")


@router.post("/admin/auth/users/{user_id}/roles", response_class=HTMLResponse)
async def admin_update_roles(request: Request, user_id: UUID):
    form = await request.form()
    actor = require_user(request)
    is_admin = form.get("is_admin") in ("1", "true", "on", "yes")
    is_rb = form.get("is_rule_builder") in ("1", "true", "on", "yes")
    try:
        async with session() as s:
            updated = await auth.set_local_roles(
                s, user_id, is_admin=is_admin, is_rule_builder=is_rb
            )
            if updated is None:
                return await _accounts_panel(
                    request, error="Only local account roles can be edited here."
                )
            await events.record(
                "auth.admin",
                f"{actor.username} updated roles for {updated.username}",
                category="auth",
                meta={"username": updated.username, "actor": actor.username},
                session=s,
            )
    except ValueError as exc:
        return await _accounts_panel(request, error=str(exc))
    return await _accounts_panel(request, notice=f"Updated roles for {updated.username}.")


@router.post("/admin/auth/users/{user_id}/password", response_class=HTMLResponse)
async def admin_reset_password(request: Request, user_id: UUID):
    form = await request.form()
    actor = require_user(request)
    password = str(form.get("password") or "")
    try:
        async with session() as s:
            name = await auth.set_local_password(s, user_id, password)
            if name is None:
                return await _accounts_panel(
                    request, error="Only local account passwords can be reset here."
                )
            await events.record(
                "auth.admin",
                f"{actor.username} reset password for {name}",
                category="auth",
                meta={"username": name, "actor": actor.username},
                session=s,
            )
    except ValueError as exc:
        return await _accounts_panel(request, error=str(exc))
    return await _accounts_panel(
        request, notice=f"Reset password for {name} and signed out their active sessions."
    )


@router.post("/admin/auth/users/{user_id}/status", response_class=HTMLResponse)
async def admin_toggle_user(request: Request, user_id: UUID):
    form = await request.form()
    actor = require_user(request)
    disabled = form.get("disabled") in ("1", "true", "on", "yes")
    try:
        async with session() as s:
            updated = await auth.set_disabled(s, user_id, disabled)
            if updated is None:
                return await _accounts_panel(request, error="Account not found.")
            verb = "disabled" if disabled else "enabled"
            await events.record(
                "auth.admin",
                f"{actor.username} {verb} account {updated.username}",
                category="auth",
                meta={"username": updated.username, "actor": actor.username},
                session=s,
            )
    except ValueError as exc:
        return await _accounts_panel(request, error=str(exc))
    verb = "Disabled" if disabled else "Enabled"
    return await _accounts_panel(request, notice=f"{verb} account {updated.username}.")


# --- First-run bootstrap admin (on /setup) -----------------------------------


@router.post("/setup/admin", response_class=HTMLResponse)
async def setup_bootstrap_admin(request: Request):
    """Create the very first local administrator account and sign them in."""
    form = await request.form()
    username = str(form.get("username") or "").strip()
    display_name = str(form.get("display_name") or "").strip()
    password = str(form.get("password") or "")
    confirm = str(form.get("password_confirm") or "")

    error: str | None = None
    token: str | None = None
    created: auth.User | None = None

    if password != confirm:
        error = "The two passwords do not match."
    else:
        try:
            async with session() as s:
                created, token = await auth.bootstrap_admin(
                    s, username, password, display_name
                )
        except ValueError as exc:
            error = str(exc)

    fresh = await setup.state()
    response: Response = page(
        request,
        "partials/setup_admin.html",
        admin_step=fresh.by_key("admin"),
        schema_ready=fresh.by_key("schema").done,
        error=error,
        created=created,
        fresh=fresh,
        oob=True,
        oob_skip_admin=True,
    )
    if token is not None:
        set_session_cookie(response, request, token)
    return response
