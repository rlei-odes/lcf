"""The web application, assembled.

Server-rendered HTML with HTMX swaps. The server stays the only authority on what
the document is — every mutation re-renders the section panel from the database
rather than letting the browser hold a second copy of the truth.

Routes are a thin skin over `lcf.services`; no business rule lives here. They are
grouped in `lcf.web.routes`, one module per area of the application, and this
module holds only what belongs to the installation as a whole: the static mount,
the unconfigured redirect, and the handlers for failures any route can raise.
"""

from contextlib import asynccontextmanager
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from loguru import logger
from sqlalchemy import select

from lcf.core import db
from lcf.core.config import settings
from lcf.services import auth, doc_types, documents, drafts, events, evidence, jobs, setup
from lcf.web.auth import is_rule_builder_route, token_of
from lcf.web.pages import HERE, page, templates
from lcf.web.routes import ROUTERS

# Every model call is recorded from here on. Installed once, at the one place
# that knows both halves exist — the provider must not import a database.
events.install()


@asynccontextmanager
async def lifespan(_: FastAPI):
    # With the worker in this process, a restart is the end of every job it was
    # running. An unconfigured install has no database to recover.
    if settings().worker_in_process and not setup.needed():
        try:
            await jobs.recover()
        except Exception as exc:  # noqa: BLE001 — never stop the app starting
            logger.warning("could not close off interrupted work: {}", exc)
    yield
    await jobs.shutdown()
    await db.dispose()


app = FastAPI(title="Lancy Content Flow", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

for router in ROUTERS:
    app.include_router(router)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    """For clients that ask the root regardless of the page's icon link."""
    return FileResponse(HERE / "static" / "favicon.svg", media_type="image/svg+xml")


@app.get("/healthz", include_in_schema=False)
async def healthz() -> JSONResponse:
    """Cheap liveness probe: answers as soon as the process can serve HTTP."""
    return JSONResponse({"status": "ok"})


@app.get("/readyz", include_in_schema=False)
async def readyz() -> JSONResponse:
    """Readiness probe: configured and able to query the database."""
    if setup.needed():
        return JSONResponse({"status": "unconfigured"}, status_code=503)
    try:
        async with db.session() as s:
            await s.execute(select(1))
    except Exception as exc:  # noqa: BLE001 — readiness reports any DB failure as 503
        logger.warning("readiness probe failed: {}", exc)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})


_ALWAYS_PUBLIC = ("/static", "/favicon.ico", "/healthz", "/readyz")
_AUTH_PUBLIC = ("/login", "/logout", "/auth/oidc/login", "/auth/oidc/callback")


def _redirect_to(request: Request, url: str) -> Response:
    if request.headers.get("hx-request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@app.middleware("http")
async def access_gate(request: Request, call_next):
    """Setup redirect, bootstrap admin check, session resolution, and role gating.

    Lives in one middleware so every route added later inherits the exact same
    boundary:
    1. Unconfigured DB -> `/setup`.
    2. Configured DB with no users yet -> `/setup#step-admin` (first admin bootstrap).
    3. Bootstrapped -> sign-in required; `/admin` and `/setup` require admin;
       Doctype factory authoring routes require rule-builder or admin rights.
    """
    path = request.url.path
    request.state.user = None

    if path.startswith(_ALWAYS_PUBLIC):
        return await call_next(request)

    if setup.needed():
        if path.startswith("/setup"):
            return await call_next(request)
        return RedirectResponse("/setup", status_code=307)

    # Resolve session user and bootstrap state. Before migrations run, `app_user`
    # does not exist yet — treat that as unbootstrapped so `/setup` stays open.
    bootstrapped = False
    try:
        async with db.session() as s:
            bootstrapped = await auth.has_users(s)
            if bootstrapped:
                token = token_of(request)
                if token:
                    request.state.user = await auth.session_user(s, token)
    except Exception as exc:  # noqa: BLE001 — unmigrated or down DB during setup
        if path.startswith("/setup"):
            return await call_next(request)
        logger.debug("auth lookup skipped before schema ready: {}", exc)
        return RedirectResponse("/setup", status_code=307)

    if not bootstrapped:
        if path.startswith("/setup"):
            return await call_next(request)
        return _redirect_to(request, "/setup#step-admin")

    if path in _AUTH_PUBLIC:
        return await call_next(request)

    user = request.state.user
    if user is None:
        target = path + (f"?{request.url.query}" if request.url.query else "")
        login_url = "/login" if target == "/" else f"/login?{urlencode({'next': target})}"
        return _redirect_to(request, login_url)

    if path.startswith(("/admin", "/setup")) and not user.is_admin:
        return page(
            request,
            "forbidden.html",
            status_code=403,
            reason="This page is restricted to administrators.",
        )

    if is_rule_builder_route(request.method, path) and not user.can_build_rules:
        return page(
            request,
            "forbidden.html",
            status_code=403,
            reason=(
                "Editing and publishing document types requires the Rule builder "
                "or Administrator role."
            ),
        )

    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Baseline hardening headers on every response."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


@app.exception_handler(doc_types.NotFound)
@app.exception_handler(drafts.NotFound)
@app.exception_handler(evidence.NotFound)
async def gone(request: Request, exc: Exception) -> HTMLResponse:
    """Something that was asked for by URL is not there.

    Reachable by ordinary use rather than only by typing: publishing a draft
    turns it into a version and removes it, and the tab it was published from is
    still pointing at the draft. A 500 for that is an error report about nothing
    going wrong.
    """
    return templates.TemplateResponse(request, "gone.html", {"message": str(exc)}, status_code=404)


@app.exception_handler(documents.Unusable)
async def unusable(request: Request, exc: Exception) -> HTMLResponse:
    """A published version that cannot be built on.

    The rule builder is at fault, not the person trying to start a document — so
    this says what is wrong with the type and points at the one place it can be
    fixed, rather than failing where the author was standing.
    """
    return templates.TemplateResponse(
        request, "unusable_type.html", {"message": str(exc)}, status_code=409
    )


__all__ = ["app"]
