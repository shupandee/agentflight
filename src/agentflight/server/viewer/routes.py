"""Viewer routes: sign-in, sign-out and pages."""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from sqlalchemy.orm import Session
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentflight import __version__, diff
from agentflight.server import agents, diffing, service
from agentflight.server.auth import permissions_for
from agentflight.server.models import Run
from agentflight.server.schemas import RunSummary
from agentflight.server.settings import Permission, Settings
from agentflight.server.viewer.format import FILTERS, parse_filters, replay_info, timeline_scale
from agentflight.server.viewer.session import (
    COOKIE_NAME,
    COOKIE_PATH,
    SessionSigner,
    current_session,
    derive_session_secret,
    is_https,
)

HERE = Path(__file__).parent
LOGIN_PATH = "/ui/login"
RUNS_PAGE = 50
EVENTS_PAGE = 100
CHILD_RUNS_SHOWN = 50

# No inline script or style anywhere; everything comes from /ui/static.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on form
    # posts, which the sign-in origin check has to refuse.
    "Referrer-Policy": "same-origin",
}


def make_environment() -> Environment:
    # Autoescape every template, whatever its extension. Templates never use |safe.
    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["version"] = __version__
    env.filters.update(FILTERS)
    return env


class LoginRequired(Exception):
    pass


def _render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    env: Environment = request.app.state.viewer_env
    settings: Settings = request.app.state.settings
    html = env.get_template(name).render(
        auth_disabled=settings.auth_disabled, path=request.url.path, **context
    )
    return HTMLResponse(html, status_code=status_code)


def require_viewer(request: Request) -> None:
    """Pages need a valid read-only session, unless auth is disabled."""
    if request.app.state.settings.auth_disabled:
        return
    if current_session(request) is None:
        raise LoginRequired


def _same_origin(request: Request) -> bool:
    """CSRF check for the sign-in and sign-out posts. Fails closed.

    Current browsers send ``Origin`` on every form POST, same-origin ones included, so a
    request without it (or with ``Origin: null``, e.g. from a sandboxed frame or a
    ``no-referrer`` page) is refused rather than trusted. A proxy in front must pass the
    original ``Host`` through.
    """
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if not origin or origin == "null" or not host:
        return False
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.netloc == host


router = APIRouter(prefix="/ui", include_in_schema=False)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    if request.app.state.settings.auth_disabled or current_session(request) is not None:
        return RedirectResponse("/ui", status_code=303)
    return _render(request, "login.html", error=None)


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    if settings.auth_disabled:
        return RedirectResponse("/ui", status_code=303)
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin sign-in refused")
    form = parse_qs((await request.body()).decode("utf-8", "replace"), max_num_fields=5)
    key = (form.get("key") or [""])[0].strip()
    perms = permissions_for(key, settings.api_keys) if key else frozenset()
    if Permission.READ not in perms:
        error = "That key is not valid." if not perms else "That key has no read permission."
        return _render(request, "login.html", status_code=401, error=error)
    signer: SessionSigner = request.app.state.session_signer
    response = RedirectResponse("/ui", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        signer.issue(key),
        max_age=signer.max_age_seconds,
        path=COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=is_https(request, settings),
    )
    return response


@router.post("/logout")
def logout(request: Request) -> Response:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin sign-out refused")
    settings: Settings = request.app.state.settings
    response = RedirectResponse(LOGIN_PATH if not settings.auth_disabled else "/ui", 303)
    response.delete_cookie(
        COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=is_https(request, settings),
    )
    return response


def _session(request: Request) -> Iterator[Session]:
    with request.app.state.sessions() as session:
        yield session


DB = Annotated[Session, Depends(_session)]
Viewer = Depends(require_viewer)


def _abandoned_before(request: Request) -> int | None:
    settings: Settings = request.app.state.settings
    return settings.abandoned_before_ns(time.time_ns())


def _run_list(request: Request, db: Session) -> dict[str, Any]:
    form = parse_filters(request.query_params)
    runs: list[RunSummary] = []
    total = 0
    if not form.errors:
        runs, total = service.list_runs(
            db,
            limit=RUNS_PAGE,
            offset=form.offset,
            filters=form.filters,
            abandoned_before_ns=_abandoned_before(request),
        )
    return {
        "form": form,
        "runs": [r.model_dump() for r in runs],
        "total": total,
        "page_size": RUNS_PAGE,
        "statuses": service.STATUSES,
    }


@router.get("", response_class=HTMLResponse, dependencies=[Viewer])
def run_list_page(request: Request, db: DB) -> Response:
    return _render(request, "runs.html", **_run_list(request, db))


@router.get("/runs", response_class=HTMLResponse, dependencies=[Viewer])
def run_list_table(request: Request, db: DB) -> Response:
    """The run table alone, for htmx swaps; a plain visit gets the full page."""
    if not request.headers.get("hx-request"):
        query = request.url.query
        return RedirectResponse("/ui" + (f"?{query}" if query else ""), status_code=303)
    return _render(request, "_runs_table.html", **_run_list(request, db))


def _timeline_page(
    request: Request, db: Session, run_id: str, offset: int, span: str | None = None
) -> dict[str, Any] | None:
    # Paged and payload-free, like the run API, but in span tree order with depths. With
    # ``span``: only that span's subtree (an agent's box in the agents view).
    found = service.get_run_tree_page(
        db,
        run_id,
        offset=offset,
        limit=EVENTS_PAGE,
        abandoned_before_ns=_abandoned_before(request),
        root=span,
    )
    if found is None:
        return None
    run, depths, total = found
    children = service.child_runs(
        db, run_id, limit=CHILD_RUNS_SHOWN, abandoned_before_ns=_abandoned_before(request)
    )
    spawned_at: dict[str, list[dict[str, Any]]] = {}
    for child in children:
        if child.parent_span_id:
            spawned_at.setdefault(child.parent_span_id, []).append(child.model_dump())
    parent = db.get(Run, run.parent_run_id) if run.parent_run_id else None
    detail = run.model_dump()
    for event, depth in zip(detail["events"], depths, strict=True):
        event["depth"] = depth
    return {
        "run": detail,
        "events": detail["events"],
        "scale": timeline_scale(detail),
        "children": [c.model_dump() for c in children],
        "spawned_at": spawned_at,
        "parent_name": parent.name if parent else None,
        "parent_known": parent is not None,
        "span": span,
        "subtree_count": total,
        "next_offset": offset + EVENTS_PAGE if offset + EVENTS_PAGE < total else None,
    }


def _valid_span(span: str | None) -> bool:
    return span is None or service.valid_span_id(span)


@router.get("/runs/{run_id}", response_class=HTMLResponse, dependencies=[Viewer])
def run_page(request: Request, db: DB, run_id: str, span: str | None = None) -> Response:
    page = _timeline_page(request, db, run_id, 0, span) if _valid_span(span) else None
    if page is None:
        return _render(request, "not_found.html", status_code=404, what="run")
    focus = None
    if span is not None:
        event = service.get_event(db, run_id, span)
        if event is None and not page["events"]:
            return _render(request, "not_found.html", status_code=404, what="span")
        settings: Settings = request.app.state.settings
        abandoned = _abandoned_before(request)
        box = agents.box_for_span(
            db,
            run_id,
            span,
            max_spans=settings.max_agent_view_spans,
            abandoned_before_ns=abandoned,
        )
        if box is None:  # a plain span, or a run over the agents-view cap
            run_status = page["run"]["status"]
            box = {
                "type": "pending" if event is None else "span",
                "status": agents.span_status(event.status, event.end_time_ns, run_status)
                if event is not None
                else ("running" if run_status == "running" else "unknown"),
                "errors": 0,
            }
        focus = {"span_id": span, "event": event.model_dump() if event else None, "box": box}
    root = None
    root_span_id = page["run"].get("root_span_id")
    if root_span_id:
        event = service.get_event(db, run_id, root_span_id)
        root = event.model_dump() if event else None
    return _render(request, "run.html", replay=replay_info(root), focus=focus, **page)


@router.get("/runs/{run_id}/events", response_class=HTMLResponse, dependencies=[Viewer])
def run_events(
    request: Request,
    db: DB,
    run_id: str,
    offset: Annotated[int, Query(ge=0)] = 0,
    span: str | None = None,
) -> Response:
    """More timeline rows (htmx "load more")."""
    page = _timeline_page(request, db, run_id, offset, span) if _valid_span(span) else None
    if page is None:
        return _render(request, "not_found.html", status_code=404, what="run")
    return _render(request, "_timeline_rows.html", **page)


@router.get("/runs/{run_id}/agents", response_class=HTMLResponse, dependencies=[Viewer])
def agents_page(
    request: Request,
    db: DB,
    run_id: str,
    all_nodes: bool = False,
    sort: str = "start",
) -> Response:
    """The run's agents: a box per agent with roll-ups (see agentflight.server.agents)."""
    settings: Settings = request.app.state.settings
    sort = sort if sort in agents.SORTS else "start"
    run = db.get(Run, run_id)
    if run is None:
        return _render(request, "not_found.html", status_code=404, what="run")
    summary = service.summarize(run, _abandoned_before(request)).model_dump()
    try:
        view = agents.agents_view(
            db,
            run_id,
            max_spans=settings.max_agent_view_spans,
            all_nodes=all_nodes,
            sort=sort,
            abandoned_before_ns=_abandoned_before(request),
        )
    except agents.AgentsTooLarge as exc:
        return _render(
            request,
            "agents.html",
            status_code=413,
            run=summary,
            view=None,
            too_large={"spans": exc.spans, "limit": exc.limit},
            all_nodes=all_nodes,
            sort=sort,
        )
    if view is None:
        return _render(request, "not_found.html", status_code=404, what="run")
    return _render(
        request,
        "agents.html",
        run=summary,
        view=view,
        highlights=agents.highlights(view),
        too_large=None,
        all_nodes=all_nodes,
        sort=sort,
    )


@router.get("/runs/{run_id}/events/{span_id}", response_class=HTMLResponse, dependencies=[Viewer])
def event_panel(request: Request, db: DB, run_id: str, span_id: str) -> Response:
    """One event with all of its payloads, loaded when a timeline row is opened."""
    event = service.get_event(db, run_id, span_id)
    if event is None:
        return _render(request, "not_found.html", status_code=404, what="event")
    template = "_event.html" if request.headers.get("hx-request") else "event.html"
    return _render(request, template, run_id=run_id, event=event.model_dump())


def _diff_error(request: Request, exc: Exception, fragment: bool) -> Response | None:
    """The page for an error a diff can raise, or None if it is not one of them."""
    if isinstance(exc, service.DiffRunNotFound):
        template = "_not_found.html" if fragment else "not_found.html"
        return _render(request, template, status_code=404, what="run")
    if isinstance(exc, diff.DiffTooLarge):
        template = "_diff_error.html" if fragment else "diff_error.html"
        return _render(
            request, template, status_code=413, title="Too large to compare", message=str(exc)
        )
    if isinstance(exc, diffing.DiffBusy):
        template = "_diff_error.html" if fragment else "diff_error.html"
        response = _render(request, template, status_code=429, title="Busy", message=str(exc))
        response.headers["Retry-After"] = str(diffing.RETRY_AFTER_SECONDS)
        return response
    if isinstance(exc, diffing.DiffFailed):
        template = "_diff_error.html" if fragment else "diff_error.html"
        return _render(request, template, status_code=503, title="Diff failed", message=str(exc))
    return None


def _diff(request: Request, db: Session, base: str, head: str, payload_diffs: bool) -> Any:
    return diffing.diff_by_id(
        db,
        request.app.state.settings,
        request.app.state.diff_gate,
        base,
        head,
        payload_diffs=payload_diffs,
        runner=request.app.state.diff_runner,
    )


def _run_names(db: Session, *run_ids: str) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for run_id in run_ids:
        run = db.get(Run, run_id)
        out[run_id] = run.name if run else None
    return out


@router.get("/diff", response_class=HTMLResponse, dependencies=[Viewer])
def diff_page(
    request: Request,
    db: DB,
    base: str = "",
    head: str = "",
    show: str = "differences",
) -> Response:
    """Compare two runs. Without both ids: a form. Pair statuses and changed fields only;
    values and text diffs load in the pair panel."""
    base, head = base.strip().lower(), head.strip().lower()
    if not base or not head:
        return _render(request, "diff_form.html", base=base, head=head)
    try:
        result = _diff(request, db, base, head, payload_diffs=False)
    except (
        service.DiffRunNotFound,
        diff.DiffTooLarge,
        diffing.DiffBusy,
        diffing.DiffFailed,
    ) as exc:
        response = _diff_error(request, exc, fragment=False)
        assert response is not None
        return response
    show_all = show == "all"
    pairs = [p for p in result.pairs if show_all or p.status != "same"]
    return _render(
        request,
        "diff.html",
        d=result,
        status=result.status,
        counts=result.counts(),
        pairs=pairs,
        show_all=show_all,
        names=_run_names(db, base, head),
        # shown on their own above: unfinished runs, and the same-run note
        other_warnings=[
            w
            for w in result.warnings
            if not w.startswith(("base run is still running", "head run is still running"))
            and not w.startswith(("base run never finished", "head run never finished"))
            and not w.startswith("base and head are the same run")
        ],
    )


@router.get("/diff/pair", response_class=HTMLResponse, dependencies=[Viewer])
def diff_pair_panel(
    request: Request,
    db: DB,
    base: str = "",
    head: str = "",
    b: str = "",
    h: str = "",
) -> Response:
    """One pair with its values and text diffs (htmx panel on the diff page). Loads only
    the one or two spans named in the link, each checked against its run; no whole-run
    diff and no diff slot."""
    fragment = bool(request.headers.get("hx-request"))
    try:
        pair = service.diff_stored_pair(
            db,
            base.strip().lower(),
            head.strip().lower(),
            b or None,
            h or None,
            diffing.options(request.app.state.settings),
        )
    except service.DiffRunNotFound as exc:
        what = "run" if str(exc).endswith("run not found") else "pair"
        template = "_not_found.html" if fragment else "not_found.html"
        return _render(request, template, status_code=404, what=what)
    template = "_diff_pair.html" if fragment else "diff_pair.html"
    return _render(
        request,
        template,
        pair=pair,
        base_id=base.strip().lower(),
        head_id=head.strip().lower(),
    )


class ViewerHeaders:
    """Adds the viewer's security headers (and ``Cache-Control: no-store`` on pages) to
    responses under ``/ui``.

    A plain ASGI middleware rather than ``@app.middleware("http")``: that one re-wraps
    streamed bodies and ends them cleanly even when the stream fails, which would hide an
    aborted export from the client."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not (path == "/ui" or path.startswith("/ui/")):
            await self.app(scope, receive, send)
            return

        started = False

        async def with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
                if not path.startswith("/ui/static/"):
                    # Pages show recorded payloads; keep them out of shared caches and
                    # history.
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, with_headers)
        except Exception:
            # An unhandled error reaches Starlette's outermost error middleware, outside
            # this one, whose 500 page would go out without these headers. Send the 500
            # here (with them) and re-raise, so the error is still logged.
            if started:
                raise
            await with_headers(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": b"Internal Server Error"})
            raise


def install_viewer(app: FastAPI, settings: Settings) -> None:
    if settings.session_secret:
        secret = settings.session_secret.encode()
    elif settings.api_keys:
        secret = derive_session_secret(settings.api_keys)
    else:  # auth disabled: there are no sessions to sign
        secret = secrets.token_bytes(32)
    app.state.session_signer = SessionSigner(
        secret, max_age_seconds=int(settings.session_hours * 3600)
    )
    app.state.viewer_env = make_environment()

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired) -> Response:
        if request.headers.get("hx-request"):
            # htmx swaps would put the login page inside the current one; redirect the page.
            return Response(status_code=401, headers={"HX-Redirect": LOGIN_PATH})
        return RedirectResponse(LOGIN_PATH, status_code=303)

    app.add_middleware(ViewerHeaders)

    app.include_router(router)
    app.mount("/ui/static", StaticFiles(directory=HERE / "static"), name="viewer-static")
