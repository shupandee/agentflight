"""FastAPI application: span ingest and run queries."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from agentflight import __version__, bundle, diff
from agentflight.redaction import Policy, PolicyError
from agentflight.server import agents, diffing, export, importer, otlp, service
from agentflight.server.auth import RedactingFilter, authorize, require
from agentflight.server.db import make_engine, session_factory
from agentflight.server.limits import (
    BodySizeLimit,
    PayloadTooLarge,
    check_spans,
    split_unstorable,
)
from agentflight.server.schemas import (
    EventOut,
    IngestRequest,
    IngestResponse,
    RunDetail,
    RunList,
)
from agentflight.server.settings import Permission, Settings
from agentflight.server.viewer import install_viewer

DATABASE_LOCKED_RETRY_AFTER = "2"  # seconds
INGEST_CONFLICT_RETRY_AFTER = "1"  # seconds
IMPORT_BUSY_RETRY_AFTER = "5"  # seconds
SPOOL_WRITE_BATCH = 1024 * 1024  # bytes of an import body per spill-file write


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.sessions() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]

RunStatus = Literal["running", "ok", "error", "unknown", "abandoned"]
NAME_HELP = "case-insensitive substring of the run name"
META_HELP = "metadata filter `key:value` (string values, exact match); repeat for AND"
_META_KEY = re.compile(service.META_KEY_PATTERN)


def parse_meta(raw: list[str]) -> tuple[tuple[str, str], ...]:
    out = []
    for item in raw:
        key, sep, value = item.partition(":")
        if not sep or not _META_KEY.match(key):
            raise HTTPException(
                status_code=422,
                detail="meta must be key:value with a key of letters, digits, _ . or -",
            )
        out.append((key, value))
    return tuple(out)


def run_filters(
    status: Annotated[RunStatus | None, Query()] = None,
    name: Annotated[str | None, Query(max_length=255, description=NAME_HELP)] = None,
    since_ns: Annotated[int | None, Query(description="started at or after (Unix ns)")] = None,
    until_ns: Annotated[int | None, Query(description="started before (Unix ns)")] = None,
    has_errors: bool | None = None,
    model: Annotated[str | None, Query(max_length=255)] = None,
    tool: Annotated[str | None, Query(max_length=255)] = None,
    meta: Annotated[list[str] | None, Query(max_length=5, description=META_HELP)] = None,
    parent_run_id: Annotated[
        str | None,
        Query(pattern=r"^[0-9a-f]{32}$", description="only sub-agent runs started by this run"),
    ] = None,
    has_parent: Annotated[
        bool | None,
        Query(description="true: only sub-agent runs; false: only top-level runs"),
    ] = None,
) -> service.RunFilters:
    """The run list filters (query parameters of ``GET /v1/runs`` and ``GET /v1/export``)."""
    return service.RunFilters(
        status=status,
        name=name,
        since_ns=since_ns,
        until_ns=until_ns,
        has_errors=has_errors,
        model=model,
        tool=tool,
        metadata=parse_meta(meta or []),
        parent_run_id=parent_run_id,
        has_parent=has_parent,
    )


FiltersDep = Annotated[service.RunFilters, Depends(run_filters)]
CanIngest = Depends(require(Permission.INGEST))
CanRead = Depends(require(Permission.READ))
CanDelete = Depends(require(Permission.DELETE))
CanImport = Depends(require(Permission.IMPORT))
OnConflict = Literal["skip-identical", "remap", "replace", "fail"]

_LOG_FILTER = RedactingFilter(())
LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error", "fastapi", "agentflight")


def _join_errors(errors: list[str], limit: int = 10) -> str:
    more = len(errors) - limit
    return "; ".join(errors[:limit]) + (f"; and {more} more" if more > 0 else "")


def create_app(engine: Engine | None = None, settings: Settings | None = None) -> FastAPI:
    """Build the app.

    ``engine`` overrides ``AGENTFLIGHT_DATABASE_URL`` and ``settings`` overrides the
    ``AGENTFLIGHT_*`` environment (tests). Refuses to start without an API key unless
    authentication is explicitly disabled.
    """
    settings = settings or Settings.from_env()
    settings.validate()
    if settings.auth_disabled:
        logging.getLogger("agentflight").warning(
            "AgentFlight auth is DISABLED (AGENTFLIGHT_AUTH_DISABLED); local development only"
        )
    scrub = [*settings.api_keys, *filter(None, [settings.ignored_api_key])]
    _LOG_FILTER.secrets.extend(k for k in scrub if k not in _LOG_FILTER.secrets)
    for name in LOGGERS:
        logger = logging.getLogger(name)
        if _LOG_FILTER not in logger.filters:
            logger.addFilter(_LOG_FILTER)
    for level, message in settings.startup_notices():
        logging.getLogger("agentflight").log(level, message)

    policy: Policy | None = None
    export_policy: export.ExportPolicy | None = None
    if settings.redaction_file:
        try:
            export_policy = export.ExportPolicy.from_file(
                settings.redaction_file, on_error=settings.redaction_on_error
            )
            policy = export_policy.policy
        except (PolicyError, OSError) as exc:
            raise RuntimeError(f"AGENTFLIGHT_REDACTION_FILE: {exc}") from exc
        logging.getLogger("agentflight").info(
            "server-side redaction on: %d rule(s) from %s",
            len(policy.rules),
            settings.redaction_file,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        app.state.diff_runner.close()

    app = FastAPI(title="AgentFlight", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.redaction = policy
    app.state.diff_gate = diffing.DiffGate(settings.max_concurrent_diffs)
    # one import at a time per server process; a second gets 429 (see import_bundle)
    app.state.import_lock = threading.Lock()

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 body echoes the offending input, which can be a recorded
        # payload; report only where and what.
        detail = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()[:20]
        ]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(OperationalError)
    async def database_error(request: Request, exc: OperationalError) -> Response:
        # SQLite allows one writer at a time: a write that waited out the busy timeout
        # (another write, e.g. an import, held the lock) is retryable, so 503 with
        # Retry-After, which the SDK retries or spools, rather than a 500.
        if not service.is_database_locked(exc):
            raise exc
        logging.getLogger("agentflight").warning(
            "%s %s: database is locked (busy timeout); answered 503",
            request.method,
            request.url.path,
        )
        return JSONResponse(
            {"detail": "database is busy (locked by another write); retry later"},
            status_code=503,
            headers={"Retry-After": DATABASE_LOCKED_RETRY_AFTER},
        )

    @app.exception_handler(service.IngestConflict)
    async def ingest_conflict(request: Request, exc: service.IngestConflict) -> Response:
        # Concurrent batches for the same new run or spans normally just wait for each
        # other (see service.ingest_spans); one that kept colliding was rolled back whole,
        # so it is retryable: 503 with Retry-After, which the SDK spools and retries.
        logging.getLogger("agentflight").warning(
            "%s %s: %s; answered 503", request.method, request.url.path, exc
        )
        return JSONResponse(
            {"detail": "concurrent writes to the same run; nothing stored, retry later"},
            status_code=503,
            headers={"Retry-After": INGEST_CONFLICT_RETRY_AFTER},
        )

    app.add_middleware(BodySizeLimit, max_bytes=settings.max_body_bytes)
    app.state.engine = engine or make_engine()
    app.state.sessions = session_factory(app.state.engine)
    app.state.diff_runner = diffing.DiffRunner(app.state.engine, settings)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/ready")
    def ready(session: SessionDep) -> dict[str, str]:
        """Readiness: the database is reachable and migrated."""
        try:
            session.execute(text("SELECT 1 FROM runs LIMIT 1"))
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database not ready") from exc
        return {"status": "ready"}

    @app.post("/v1/spans", response_model=IngestResponse, status_code=202, dependencies=[CanIngest])
    def ingest(body: IngestRequest, session: SessionDep) -> IngestResponse:
        check_spans(body.spans, settings)
        # A span that can't be stored (lone surrogate, nesting over the limit) is rejected
        # on its own; the rest of the batch is stored (202 with rejected/error_message).
        spans, rejected = split_unstorable(body.spans)
        stripped = service.strip_import_attributes(spans)
        redacted = service.redact_spans(policy, spans, settings.max_attribute_chars)
        rejected += redacted.rejected
        run_ids = service.ingest_spans(session, redacted.spans) if redacted.spans else []
        return IngestResponse(
            accepted=len(redacted.spans),
            runs=run_ids,
            rejected=len(rejected),
            error_message=_join_errors(rejected) if rejected else None,
            stripped_attributes=stripped,
        )

    def store_otlp(body: bytes, fmt: str, encoding: str | None) -> otlp.Converted:
        raw = otlp.decompress(body, encoding, settings.max_body_bytes)
        request = otlp.parse(raw, fmt)
        count = otlp.span_count(request)
        if count > settings.max_spans_per_batch:
            raise otlp.OTLPError(
                413,
                otlp.RESOURCE_EXHAUSTED,
                f"{count} spans in one request; the limit is {settings.max_spans_per_batch}",
            )
        converted = otlp.convert(request, settings)
        stripped = service.strip_import_attributes(converted.spans)
        if stripped:  # OTLP's response has no place for it
            logging.getLogger("agentflight").info(
                "stripped %d client-sent agentflight.import.* attribute(s)", stripped
            )
        if policy is not None and converted.spans:
            redacted = service.redact_spans(policy, converted.spans, settings.max_attribute_chars)
            for why in redacted.rejected:
                converted.reject(why)
            converted.spans = redacted.spans
        if converted.spans:
            with app.state.sessions() as session:
                service.ingest_spans(session, converted.spans, converted.roots)
        return converted

    @app.post(
        "/v1/traces",
        summary="OTLP/HTTP trace ingest (protobuf or JSON, optionally gzip)",
        response_class=Response,
    )
    async def otlp_traces(request: Request) -> Response:
        fmt = otlp.request_format(request.headers.get("content-type"))
        reply = fmt or otlp.JSON

        def error(
            status: int, code: int, message: str, headers: Mapping[str, str] | None = None
        ) -> Response:
            body = otlp.encode_status(reply, code, message)
            return Response(body, status_code=status, media_type=reply, headers=headers)

        denied = authorize(request, Permission.INGEST)
        if denied is not None:
            code = otlp.UNAUTHENTICATED if denied.status_code == 401 else otlp.PERMISSION_DENIED
            return error(denied.status_code, code, str(denied.detail), denied.headers)
        if fmt is None:
            return error(
                415,
                otlp.INVALID_ARGUMENT,
                f"Content-Type must be {otlp.PROTOBUF} or {otlp.JSON}",
            )
        body = bytearray()
        try:
            async for chunk in request.stream():
                body += chunk
        except PayloadTooLarge as exc:
            return error(413, otlp.RESOURCE_EXHAUSTED, str(exc.detail))
        encoding = request.headers.get("content-encoding")
        try:
            converted = await run_in_threadpool(store_otlp, bytes(body), fmt, encoding)
        except otlp.OTLPError as exc:
            return error(exc.status, exc.code, exc.message)
        except (OperationalError, InterfaceError, IntegrityError, service.IngestConflict):
            # Transient (database down or locked, or a batch that kept colliding with
            # concurrent writes of the same run and was rolled back): retryable.
            logging.getLogger("agentflight").warning("OTLP ingest failed", exc_info=True)
            return error(
                503, otlp.UNAVAILABLE, "database unavailable, retry later", {"Retry-After": "5"}
            )
        return Response(otlp.encode_response(fmt, converted), media_type=fmt)

    @app.get("/v1/runs", response_model=RunList, dependencies=[CanRead])
    def list_runs(
        session: SessionDep,
        filters: FiltersDep,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> RunList:
        runs, total = service.list_runs(
            session,
            limit=limit,
            offset=offset,
            filters=filters,
            abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
        )
        return RunList(runs=runs, total=total)

    @app.get("/v1/runs/{run_id}", response_model=RunDetail, dependencies=[CanRead])
    def get_run(
        run_id: str,
        session: SessionDep,
        events_limit: Annotated[int | None, Query(ge=1, le=1000)] = None,
        events_offset: Annotated[int, Query(ge=0)] = 0,
        payloads: bool = True,
    ) -> RunDetail:
        run = service.get_run(
            session,
            run_id,
            events_limit=events_limit,
            events_offset=events_offset,
            payloads=payloads,
            abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
        )
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        return run

    @app.get("/v1/runs/{run_id}/agents", dependencies=[CanRead])
    def get_run_agents(
        run_id: str,
        session: SessionDep,
        all_nodes: bool = False,
        sort: Annotated[Literal["start", "tokens", "errors"], Query()] = "start",
    ) -> dict[str, Any]:
        """The run's agents (a box per agent, with roll-ups over its subtree), in tree
        order. 404 like ``GET /v1/runs/{id}``; 413 above AGENTFLIGHT_MAX_AGENT_VIEW_SPANS.
        A run with no agents is 200 with ``agent_count`` 0."""
        try:
            view = agents.agents_view(
                session,
                run_id,
                max_spans=settings.max_agent_view_spans,
                all_nodes=all_nodes,
                sort=sort,
                abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
            )
        except agents.AgentsTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        if view is None:
            raise HTTPException(status_code=404, detail="run not found")
        return view

    @app.get("/v1/runs/{base_id}/diff/{head_id}", dependencies=[CanRead])
    def diff_runs(
        base_id: str, head_id: str, session: SessionDep, payload_diffs: bool = True
    ) -> Response:
        """Compare two stored runs (base → head). 404 if either id is malformed or not
        stored, 413 if either run is over AGENTFLIGHT_MAX_DIFF_SPANS or
        AGENTFLIGHT_MAX_DIFF_CHARS (checked before loading payloads), 429 with Retry-After
        if AGENTFLIGHT_MAX_CONCURRENT_DIFFS diffs are already running."""
        try:
            body = diffing.diff_by_id(
                session,
                settings,
                app.state.diff_gate,
                base_id,
                head_id,
                payload_diffs=payload_diffs,
                runner=app.state.diff_runner,
                as_json=True,
            )
        except service.DiffRunNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except diff.DiffTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except diffing.DiffBusy as exc:
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(diffing.RETRY_AFTER_SECONDS)},
            ) from exc
        except diffing.DiffFailed as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(body, media_type="application/json")

    def too_many_runs(exc: export.TooManyRuns) -> HTTPException:
        return HTTPException(
            status_code=413,
            detail=f"{exc.describe(f'the server export cap of {exc.cap:,} runs')} "
            "(AGENTFLIGHT_MAX_EXPORT_RUNS); "
            + ("narrow the filters (e.g. since_ns/until_ns), " if exc.matched is not None else "")
            + "raise AGENTFLIGHT_MAX_EXPORT_RUNS, or use `agentflight-server export` on the "
            "database",
        )

    def export_response(
        run_ids: list[str], apply_policy: bool, compress: bool, filename: str
    ) -> StreamingResponse:
        if apply_policy and export_policy is None:
            raise HTTPException(
                status_code=400,
                detail="apply_policy=true needs a server redaction policy "
                "(AGENTFLIGHT_REDACTION_FILE); none is loaded",
            )

        def lines() -> Iterator[bytes]:
            with app.state.sessions() as session:
                yield from export.Export(
                    session,
                    run_ids,
                    policy=export_policy if apply_policy else None,
                    max_chars=settings.max_attribute_chars,
                    max_spool_bytes=settings.max_export_spool_bytes,
                )

        body: Iterator[bytes] = bundle.gzipped(lines()) if compress else lines()
        name = filename + bundle.SUFFIX + (".gz" if compress else "")
        return StreamingResponse(
            body,
            media_type="application/gzip" if compress else bundle.MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/runs/{run_id}/export", dependencies=[CanRead])
    def export_run(
        run_id: str,
        session: SessionDep,
        with_children: bool = False,
        with_replay_source: bool = False,
        apply_policy: bool = False,
        gzip: bool = False,
    ) -> StreamingResponse:
        """One run as an AgentFlight bundle (``application/x-ndjson``; ``gzip=true`` for a
        gzipped file). Values are exported as stored; ``apply_policy=true`` applies the
        server's redaction policy to the exported copy only. Linked runs only with
        ``with_children``/``with_replay_source``. 404 for a malformed or unknown id."""
        try:
            ids = export.select_runs(
                session,
                [run_id],
                with_children=with_children,
                with_replay_source=with_replay_source,
                max_runs=settings.max_export_runs,
            )
        except export.RunNotFound as exc:
            raise HTTPException(status_code=404, detail="run not found") from exc
        except export.TooManyRuns as exc:
            raise too_many_runs(exc) from exc
        return export_response(ids, apply_policy, gzip, f"agentflight-{run_id}")

    @app.get("/v1/export", dependencies=[CanRead])
    def export_runs(
        session: SessionDep,
        filters: FiltersDep,
        with_children: bool = False,
        with_replay_source: bool = False,
        apply_policy: bool = False,
        gzip: bool = False,
    ) -> StreamingResponse:
        """Every run matching the ``GET /v1/runs`` filters (newest first), plus linked
        runs if asked for, as one bundle. 413 before anything is sent when that is more
        than AGENTFLIGHT_MAX_EXPORT_RUNS runs (linked runs count)."""
        try:
            ids = export.select_runs(
                session,
                filters=filters,
                with_children=with_children,
                with_replay_source=with_replay_source,
                abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
                max_runs=settings.max_export_runs,
            )
        except export.TooManyRuns as exc:
            raise too_many_runs(exc) from exc
        return export_response(ids, apply_policy, gzip, "agentflight-export")

    @app.get("/v1/runs/{run_id}/events/{span_id}", response_model=EventOut, dependencies=[CanRead])
    def get_event(run_id: str, span_id: str, session: SessionDep) -> EventOut:
        event = service.get_event(session, run_id, span_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        return event

    @app.delete("/v1/runs/{run_id}", status_code=204, dependencies=[CanDelete])
    def delete_run(run_id: str, session: SessionDep) -> Response:
        if not service.delete_run(session, run_id):
            raise HTTPException(status_code=404, detail="run not found")
        return Response(status_code=204)

    @app.post("/v1/import", dependencies=[CanImport])
    async def import_bundle(
        request: Request,
        on_conflict: OnConflict = "skip-identical",
        dry_run: bool = False,
        atomic: bool = False,
    ) -> JSONResponse:
        """Import an AgentFlight bundle (the body: NDJSON, or gzip). Needs the ``import``
        permission (``ingest`` isn't enough), and ``delete`` too for
        ``on_conflict=replace``. The whole bundle is checked before anything is written:
        400 if it is malformed, truncated, corrupt or from a newer AgentFlight, 413 over
        AGENTFLIGHT_MAX_BODY_BYTES (compressed body, and each line),
        AGENTFLIGHT_MAX_IMPORT_BYTES (decompressed) or AGENTFLIGHT_MAX_IMPORT_RUNS. Then
        one transaction per run, with the server's redaction policy applied. 200 with the
        report when every run is stored (imported, unchanged, remapped, replaced), 409
        with the same report when some run isn't. One import at a time per server
        process: 429 with Retry-After while another runs (checked once the body has
        been received, so a slow upload never blocks another import)."""
        if on_conflict == "replace":
            denied = authorize(request, Permission.DELETE)
            if denied is not None:
                raise HTTPException(
                    status_code=denied.status_code,
                    detail=f"on_conflict=replace needs the delete permission ({denied.detail})",
                    headers=denied.headers,
                )
        # The body is spooled first, then the import lock is taken: a slow upload holds
        # only its own spill file, never the lock, so it can't block other imports. The
        # spill file is the export one: owner-only, unnamed (gone on close or crash),
        # closed on every way out, and bounded by AGENTFLIGHT_MAX_BODY_BYTES
        # (BodySizeLimit, and counted here too). Writes go to a worker thread in batches
        # of SPOOL_WRITE_BATCH bytes, so disk I/O never stalls the event loop.
        fh = export.spill_file()
        source = importer.SpooledSource(fh)
        try:
            size = 0
            pending = bytearray()
            async for chunk in request.stream():  # 413 past AGENTFLIGHT_MAX_BODY_BYTES
                size += len(chunk)
                if size > settings.max_body_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"body over AGENTFLIGHT_MAX_BODY_BYTES ({settings.max_body_bytes})",
                    )
                pending += chunk
                if len(pending) >= SPOOL_WRITE_BATCH:
                    await run_in_threadpool(fh.write, bytes(pending))
                    pending.clear()
            if pending:
                await run_in_threadpool(fh.write, bytes(pending))
            if not app.state.import_lock.acquire(blocking=False):
                raise HTTPException(
                    status_code=429,
                    detail="another import is running on this server; retry later",
                    headers={"Retry-After": IMPORT_BUSY_RETRY_AFTER},
                )
            try:
                details = authorize(request, Permission.READ) is None
                return await run_import(source, on_conflict, dry_run, atomic, details)
            finally:
                app.state.import_lock.release()
        finally:
            source.close()

    async def run_import(
        source: importer.Source, on_conflict: str, dry_run: bool, atomic: bool, details: bool
    ) -> JSONResponse:
        limits = importer.ImportLimits(
            max_bytes=settings.max_import_bytes,
            max_line_bytes=settings.max_body_bytes,
            max_runs=settings.max_import_runs,
        )
        try:
            report = await run_in_threadpool(
                importer.import_bundle,
                app.state.sessions,
                source,
                settings=settings,
                limits=limits,
                policy=policy,
                on_conflict=on_conflict,
                dry_run=dry_run,
                atomic=atomic,
                # without read permission, reasons don't describe stored runs
                details=details,
            )
        except importer.ImportRefused as exc:
            raise HTTPException(
                status_code=413 if exc.too_large else 400,
                detail=f"import refused, nothing written: {exc}",
            ) from exc
        return JSONResponse(report.to_dict(), status_code=200 if report.ok else 409)

    install_viewer(app, settings)
    return app
