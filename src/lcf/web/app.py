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

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from sqlalchemy import select

from lcf.core import db
from lcf.core.config import settings
from lcf.services import doc_types, documents, drafts, events, evidence, jobs, setup
from lcf.web.pages import HERE, templates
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


@app.middleware("http")
async def unconfigured(request: Request, call_next):
    """An installation with no database has one thing to offer: setup.

    Every other route would answer with the same connection error dressed up as
    a 500, so they redirect instead. This is a middleware rather than a check in
    each route because the failure is not a property of any route — it is a
    property of the installation, and a route added later must inherit it.
    """
    path = request.url.path
    if (
        path.startswith(("/setup", "/static", "/favicon.ico", "/healthz", "/readyz"))
        or not setup.needed()
    ):
        return await call_next(request)
    return RedirectResponse("/setup", status_code=307)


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
