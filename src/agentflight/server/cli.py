"""``agentflight-server`` command: run the server, migrate, apply retention, export and
import runs."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import IO

from sqlalchemy.orm import Session

from agentflight import bundle, redaction
from agentflight.redaction import PolicyError
from agentflight.server import export, importer, service
from agentflight.server.db import make_engine, session_factory
from agentflight.server.settings import Settings

logger = logging.getLogger("agentflight.cleanup")

NS_PER_DAY = 86_400 * 1_000_000_000


def cleanup_once(settings: Settings, *, days: float | None, dry_run: bool) -> int:
    keep_days = days if days is not None else settings.retention_days
    cutoff_ns = time.time_ns() - int(keep_days * NS_PER_DAY)
    engine = make_engine()
    try:
        with session_factory(engine)() as session:
            count = service.cleanup_expired(session, cutoff_ns=cutoff_ns, dry_run=dry_run)
    finally:
        engine.dispose()
    verb = "would delete" if dry_run else "deleted"
    logger.info("retention: %s %d runs older than %s days", verb, count, keep_days)
    print(f"{verb} {count} runs older than {keep_days:g} days")
    return count


def migrate(revision: str = "head", url: str | None = None) -> None:
    """Upgrade the database (``AGENTFLIGHT_DATABASE_URL`` unless ``url``) to ``revision``.

    Uses the migrations shipped in the package, so it works without a source checkout.
    """
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "agentflight.server:migrations")
    if url is not None:
        cfg.attributes["url"] = url
    command.upgrade(cfg, revision)


DEFAULT_MAX_RUNS = 1000
DEFAULT_MAX_IMPORT_BYTES = 4 * 1024 * 1024 * 1024  # CLI import: decompressed bundle bytes


class CliError(Exception):
    """A user-facing error: printed as ``agentflight-server: <message>``, exit 2."""


def _time_ns(value: str) -> int:
    """Unix nanoseconds, or an ISO 8601 date/time (UTC unless it has an offset)."""
    if value.isdigit():
        return int(value)
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is neither Unix nanoseconds nor an ISO 8601 date/time"
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp()) * 1_000_000_000 + moment.microsecond * 1_000


def _meta(value: str) -> tuple[str, str]:
    key, sep, val = value.partition(":")
    if not sep or not key:
        raise argparse.ArgumentTypeError("--meta must be key:value")
    return key, val


def _too_many(exc: export.TooManyRuns) -> str:
    need = exc.linked if exc.matched is None else exc.total
    linked = " (--with-children/--with-replay-source runs count too)" if exc.linked else ""
    narrow = "" if exc.matched is None else "narrow the filters or "
    return (
        f"{exc.describe(f'--max-runs ({exc.cap:,})')}{linked}; "
        f"{narrow}pass --max-runs {need} (or more) to export them"
    )


def check_at_head(session: Session) -> None:
    current, head = export.db_revision(session), export.head_revision()
    if current != head:
        where = f"at revision {current}" if current else "not migrated (no alembic revision)"
        raise CliError(
            f"the database is {where}, not {head}; run `agentflight-server migrate` first"
        )


def _write(chunks: Iterator[bytes], out: IO[bytes]) -> None:
    for chunk in chunks:
        out.write(chunk)


def export_command(args: argparse.Namespace, settings: Settings) -> int:
    policy = None
    if args.redaction_file:
        try:
            policy = export.ExportPolicy.from_file(
                args.redaction_file, on_error=settings.redaction_on_error
            )
        except (PolicyError, OSError) as exc:
            raise CliError(f"--redaction-file: {exc}") from exc
    filters = service.RunFilters(
        status=args.status,
        name=args.name,
        since_ns=args.since,
        until_ns=args.until,
        model=args.model,
        tool=args.tool,
        metadata=tuple(args.meta or ()),
        has_parent=args.has_parent,
    )
    engine = make_engine(args.url)
    try:
        sessions = session_factory(engine)
        with sessions() as session:
            check_at_head(session)
            try:
                ids = export.select_runs(
                    session,
                    args.run_ids,
                    filters=filters,
                    with_children=args.with_children,
                    with_replay_source=args.with_replay_source,
                    abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
                    max_runs=args.max_runs,
                )
            except export.RunNotFound as exc:
                raise CliError(str(exc)) from exc
            except export.TooManyRuns as exc:
                raise CliError(_too_many(exc)) from exc
        compress = args.gzip or (args.output != "-" and args.output.endswith(".gz"))
        with sessions() as session:
            job = export.Export(
                session,
                ids,
                policy=policy,
                max_chars=settings.max_attribute_chars,
                max_spool_bytes=args.max_spool_bytes or settings.max_export_spool_bytes,
            )
            chunks: Iterator[bytes] = bundle.gzipped(iter(job)) if compress else iter(job)
            try:
                if args.output == "-":
                    _write(chunks, sys.stdout.buffer)
                    sys.stdout.buffer.flush()
                else:
                    partial = args.output + ".partial"
                    try:
                        with open(partial, "wb") as fh:
                            _write(chunks, fh)
                        os.replace(partial, args.output)
                    finally:
                        if os.path.exists(partial):
                            os.remove(partial)
            except (export.ExportError, bundle.BundleError) as exc:
                raise CliError(f"export failed: {exc}") from exc
    finally:
        engine.dispose()
    where = "stdout" if args.output == "-" else args.output
    print(
        f"exported {job.encoder.runs} runs, {job.encoder.events} events to {where} "
        f"(bundle sha256 {job.sha256})",
        file=sys.stderr,
    )
    return 0


def _outcome_line(outcome: importer.RunOutcome) -> str:
    moved = (
        f" -> {outcome.stored_id}"
        if outcome.stored_id and outcome.stored_id != outcome.run_id
        else ""
    )
    reason = f": {outcome.reason}" if outcome.reason else ""
    line = f"{outcome.status:<9} {outcome.run_id}{moved} ({outcome.events} events){reason}"
    if outcome.adjustments:
        fields = ", ".join(a["field"] for a in outcome.adjustments)
        line += f" [run line disagreed with its events, recomputed: {fields}]"
    return line


def import_command(args: argparse.Namespace, settings: Settings) -> int:
    """Exit 0 when every run is in the database (imported, unchanged, remapped,
    replaced), 1 when some run isn't (conflict, refused, failed, skipped), 2 when the
    bundle is refused as a whole (nothing written)."""
    policy = None
    if settings.redaction_file:
        try:
            policy = redaction.Policy.from_file(
                settings.redaction_file, on_error=settings.redaction_on_error
            )
        except (PolicyError, OSError) as exc:
            raise CliError(f"AGENTFLIGHT_REDACTION_FILE: {exc}") from exc
    limits = importer.ImportLimits(
        max_bytes=args.max_bytes,
        max_line_bytes=settings.max_body_bytes,
        max_runs=args.max_runs,
    )
    engine = make_engine(args.url)
    source: importer.Source | None = None
    try:
        sessions = session_factory(engine)
        with sessions() as session:
            check_at_head(session)
        try:
            if args.file == "-":
                source = importer.SpooledSource.copy(sys.stdin.buffer, args.max_bytes)
            else:
                if not os.path.isfile(args.file):
                    raise CliError(f"{args.file}: no such file")
                source = importer.FileSource(args.file)
            report = importer.import_bundle(
                sessions,
                source,
                settings=settings,
                limits=limits,
                policy=policy,
                on_conflict=args.on_conflict,
                dry_run=args.dry_run,
                atomic=args.atomic,
            )
        except importer.ImportRefused as exc:
            raise CliError(f"import refused, nothing written: {exc}") from exc
    finally:
        if source is not None:
            source.close()
        engine.dispose()
    for outcome in report.runs:
        print(_outcome_line(outcome))
    counts = ", ".join(f"{n} {status}" for status, n in sorted(report.counts().items()))
    verb = "dry run of bundle" if args.dry_run else "bundle"
    print(f"{verb} {report.bundle_id}: {counts or 'no runs'}", file=sys.stderr)
    if report.error:
        print(f"agentflight-server: {report.error}", file=sys.stderr)
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentflight-server")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    mig = sub.add_parser("migrate", help="apply database migrations (AGENTFLIGHT_DATABASE_URL)")
    mig.add_argument("revision", nargs="?", default="head", help="target revision (default head)")

    clean = sub.add_parser("cleanup", help="delete runs older than the retention period")
    clean.add_argument("--days", type=float, help="override AGENTFLIGHT_RETENTION_DAYS")
    clean.add_argument("--dry-run", action="store_true", help="count, don't delete")
    clean.add_argument(
        "--loop",
        action="store_true",
        help="repeat every AGENTFLIGHT_CLEANUP_INTERVAL_HOURS instead of running once",
    )

    exp = sub.add_parser(
        "export",
        help="write runs to an AgentFlight bundle (AGENTFLIGHT_DATABASE_URL)",
        description="Write stored runs, as stored, to a versioned JSONL bundle. Give run ids, "
        "or filters to pick runs (newest first). Linked runs are added only with "
        "--with-children/--with-replay-source. Nothing is re-redacted unless "
        "--redaction-file is given (applied to the file only, never the database).",
    )
    exp.add_argument("run_ids", nargs="*", metavar="RUN_ID", help="runs to export")
    exp.add_argument("-o", "--output", default="-", help="file to write (default - for stdout)")
    exp.add_argument("--gzip", action="store_true", help="gzip (also when -o ends in .gz)")
    exp.add_argument("--url", help="database URL (default AGENTFLIGHT_DATABASE_URL)")
    exp.add_argument(
        "--status", choices=("running", "ok", "error", "unknown", "abandoned"), default=None
    )
    exp.add_argument("--name", help="case-insensitive substring of the run name")
    exp.add_argument("--since", type=_time_ns, help="started at or after (Unix ns or ISO 8601)")
    exp.add_argument("--until", type=_time_ns, help="started before (Unix ns or ISO 8601)")
    exp.add_argument("--model", help="some LLM call used this model")
    exp.add_argument("--tool", help="some tool call had this name")
    exp.add_argument("--meta", type=_meta, action="append", help="metadata key:value (repeat)")
    parent = exp.add_mutually_exclusive_group()
    parent.add_argument("--has-parent", dest="has_parent", action="store_true", default=None)
    parent.add_argument("--no-parent", dest="has_parent", action="store_false")
    exp.add_argument(
        "--with-children", action="store_true", help="add sub-agent runs (parent_run_id, down)"
    )
    exp.add_argument(
        "--with-replay-source",
        action="store_true",
        help="add the run each replay or fork came from",
    )
    exp.add_argument(
        "--redaction-file",
        help="apply this redaction policy to the exported copy (recorded in the header)",
    )
    exp.add_argument(
        "--max-runs",
        type=int,
        default=DEFAULT_MAX_RUNS,
        help=f"refuse if filters match more runs than this (default {DEFAULT_MAX_RUNS})",
    )

    exp.add_argument(
        "--max-spool-bytes",
        type=int,
        default=None,
        help="largest run (bytes of event lines) to spool to a temporary file "
        "(default AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES, 1 GiB)",
    )

    imp = sub.add_parser(
        "import",
        help="read runs from an AgentFlight bundle into the database (AGENTFLIGHT_DATABASE_URL)",
        description="Read a bundle written by `agentflight-server export` into the database. "
        "The whole bundle is checked first (format, checksums, caps); a bundle that fails is "
        "refused with nothing written. Then each run is imported in its own transaction, "
        "with this server's redaction policy (AGENTFLIGHT_REDACTION_FILE) applied. Exit 0 "
        "when every run is stored, 1 when some isn't, 2 when the bundle is refused.",
    )
    imp.add_argument("file", metavar="FILE", help="bundle file, plain or gzipped (- for stdin)")
    imp.add_argument("--url", help="database URL (default AGENTFLIGHT_DATABASE_URL)")
    imp.add_argument(
        "--on-conflict",
        choices=importer.ON_CONFLICT,
        default=importer.DEFAULT_ON_CONFLICT,
        help="a run id that is already stored: skip-identical (default: identical is "
        "unchanged, different is a conflict, not written), remap (import every run of the "
        "bundle under an id derived from its id and content hash), replace (delete the "
        "stored run, store the bundle's), "
        "fail (stop at the first stored id)",
    )
    imp.add_argument("--dry-run", action="store_true", help="check and report, write nothing")
    imp.add_argument("--atomic", action="store_true", help="all runs or none (one transaction)")
    imp.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_IMPORT_BYTES,
        help=f"refuse a bundle larger than this, decompressed (default {DEFAULT_MAX_IMPORT_BYTES})",
    )
    imp.add_argument(
        "--max-runs",
        type=int,
        default=DEFAULT_MAX_RUNS,
        help=f"refuse a bundle with more runs than this (default {DEFAULT_MAX_RUNS})",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)

    if args.command == "export":
        logging.getLogger("alembic").setLevel(logging.WARNING)  # reading the head revision
        if args.max_runs < 1:
            parser.error("--max-runs must be positive")
        if args.max_spool_bytes is not None and args.max_spool_bytes < 1:
            parser.error("--max-spool-bytes must be positive")
        try:
            return export_command(args, Settings.from_env())
        except CliError as exc:
            print(f"agentflight-server: {exc}", file=sys.stderr)
            return 2

    if args.command == "import":
        logging.getLogger("alembic").setLevel(logging.WARNING)
        if args.max_bytes < 1 or args.max_runs < 1:
            parser.error("--max-bytes and --max-runs must be positive")
        try:
            return import_command(args, Settings.from_env())
        except CliError as exc:
            print(f"agentflight-server: {exc}", file=sys.stderr)
            return 2

    if args.command == "serve":
        import uvicorn

        from agentflight.server import logs

        logs.configure_root()
        uvicorn.run(
            "agentflight.server.main:app",
            host=args.host,
            port=args.port,
            log_config=logs.uvicorn_log_config(),
        )
        return 0

    if args.command == "migrate":
        migrate(args.revision)
        return 0

    settings = Settings.from_env()
    if not settings.retention_enabled:
        print("retention disabled (AGENTFLIGHT_RETENTION_ENABLED=false); nothing to do")
        return 0
    if args.days is not None and args.days <= 0:
        parser.error("--days must be positive")
    while True:
        cleanup_once(settings, days=args.days, dry_run=args.dry_run)
        if not args.loop:
            return 0
        time.sleep(settings.cleanup_interval_hours * 3600)


if __name__ == "__main__":
    raise SystemExit(main())
