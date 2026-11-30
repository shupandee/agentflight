"""Server configuration, read from environment variables."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from enum import StrEnum


class Permission(StrEnum):
    INGEST = "ingest"
    READ = "read"
    DELETE = "delete"
    IMPORT = "import"  # POST /v1/import; not implied by ingest (replace also needs delete)


ALL_PERMISSIONS = frozenset(Permission)

# The server's all-permission key. AGENTFLIGHT_API_KEY was the only name up to 0.4.0, but it
# is also the key SDK clients send, so a client and server on one machine collided; when
# AGENTFLIGHT_ADMIN_API_KEY is set, the server ignores AGENTFLIGHT_API_KEY.
ADMIN_API_KEY_ENV = "AGENTFLIGHT_ADMIN_API_KEY"
LEGACY_API_KEY_ENV = "AGENTFLIGHT_API_KEY"
SCOPED_API_KEYS_ENV = "AGENTFLIGHT_API_KEYS"

ScopedKeys = tuple[tuple[str, frozenset[Permission]], ...]


def parse_api_keys(raw: str | None) -> ScopedKeys:
    """Parse ``AGENTFLIGHT_API_KEYS``: comma-separated ``<key>:<perm>[+<perm>...]`` entries.

    Example: ``k1:ingest,k2:read,k3:read+delete``. Errors never include the key itself.
    """
    if not raw or not raw.strip():
        return ()
    out: list[tuple[str, frozenset[Permission]]] = []
    seen: set[str] = set()
    for n, entry in enumerate(raw.split(","), start=1):
        entry = entry.strip()
        if not entry:
            continue
        key, sep, perms_raw = entry.rpartition(":")
        key = key.strip()
        if not sep or not key:
            raise RuntimeError(f"AGENTFLIGHT_API_KEYS entry {n}: expected <key>:<permissions>")
        perms: set[Permission] = set()
        for name in perms_raw.split("+"):
            name = name.strip().lower()
            try:
                perms.add(Permission(name))
            except ValueError:
                allowed = ", ".join(p.value for p in Permission)
                raise RuntimeError(
                    f"AGENTFLIGHT_API_KEYS entry {n}: unknown permission {name!r} "
                    f"(allowed: {allowed})"
                ) from None
        if key in seen:
            raise RuntimeError(f"AGENTFLIGHT_API_KEYS entry {n}: duplicate key")
        seen.add(key)
        out.append((key, frozenset(perms)))
    return tuple(out)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


DEFAULT_STALE_AFTER_MINUTES = 60.0
MIN_KEY_CHARS = 32  # API keys shorter than this are refused at startup
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB per request
# The SDK's OTel batch processor exports at most 512 spans per request by default.
DEFAULT_MAX_SPANS_PER_BATCH = 2048
# The SDK caps each payload at 32,000 characters by default (max_attr_chars).
DEFAULT_MAX_ATTRIBUTE_CHARS = 262_144
# OpenTelemetry's SDK keeps at most 128 attributes and 128 events per span by default.
DEFAULT_MAX_ATTRIBUTES_PER_SPAN = 1024
DEFAULT_MAX_EVENTS_PER_SPAN = 1024
DEFAULT_SESSION_HOURS = 12.0
# Run diff (GET /v1/runs/{a}/diff/{b}, /ui/diff). Spans per run as in the library; stored
# characters per run lower than the library's 64 Mi, from the server memory measurement in
# docs/benchmarks/diff-memory-2026-11-29.md; diffs running at once.
DEFAULT_MAX_DIFF_SPANS = 10_000
DEFAULT_MAX_DIFF_CHARS = 32 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_DIFFS = 2
# Runs one GET /v1/export (or a single run's export with linked runs) may write.
DEFAULT_MAX_EXPORT_RUNS = 500
# Largest run an export spools to a temporary file (bytes of its event lines); see export.
DEFAULT_MAX_EXPORT_SPOOL_BYTES = 1024 * 1024 * 1024
# POST /v1/import: decompressed bundle bytes and runs per request (the compressed body is
# capped by max_body_bytes, each line too). 128 MiB: on SQLite a run holds the write lock
# about 18 ms per MiB (one machine, docs/benchmarks/import-sqlite-2026-11-29.md), so an
# HTTP import stays well under the 5 s busy timeout ingest waits for.
DEFAULT_MAX_IMPORT_BYTES = 128 * 1024 * 1024
DEFAULT_MAX_IMPORT_RUNS = 500
# Largest run the agents view (/ui/runs/{id}/agents, GET /v1/runs/{id}/agents) rolls up.
# Roll-ups are computed when read; 50,000 spans took about 0.2 s on SQLite on one machine
# (docs/design/agents-view.md).
DEFAULT_MAX_AGENT_VIEW_SPANS = 50_000


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return default if raw is None or not raw.strip() else int(raw)


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return default if raw is None or not raw.strip() else float(raw)


@dataclass(frozen=True)
class Settings:
    # ``api_key`` grants every permission; ``scoped_keys`` are keys limited to some
    # permissions (e.g. ingest-only for recorders, read-only for the viewer).
    api_key: str | None = field(default=None, repr=False)
    scoped_keys: ScopedKeys = field(default=(), repr=False)
    # The environment variable ``api_key`` came from (``from_env``): ADMIN_API_KEY_ENV, or
    # LEGACY_API_KEY_ENV (deprecated on the server). None: set in code.
    api_key_env: str | None = None
    # AGENTFLIGHT_API_KEY's value when AGENTFLIGHT_ADMIN_API_KEY is set: it grants nothing
    # and isn't checked against AGENTFLIGHT_API_KEYS. Kept only to scrub it from logs.
    ignored_api_key: str | None = field(default=None, repr=False)
    auth_disabled: bool = False
    retention_enabled: bool = True
    retention_days: float = 30
    cleanup_interval_hours: float = 24
    # A ``running`` run with no span received for this long is shown as ``abandoned``.
    # Computed when runs are read, so changing it needs no data fix. 0 disables it.
    stale_after_minutes: float = DEFAULT_STALE_AFTER_MINUTES
    # Ingest limits. Generous defaults so nothing is unbounded; see README for sizing.
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    max_spans_per_batch: int = DEFAULT_MAX_SPANS_PER_BATCH
    max_attribute_chars: int = DEFAULT_MAX_ATTRIBUTE_CHARS
    max_attributes_per_span: int = DEFAULT_MAX_ATTRIBUTES_PER_SPAN
    max_events_per_span: int = DEFAULT_MAX_EVENTS_PER_SPAN
    # Viewer sessions. Without a secret, one is derived from the configured API keys, so
    # every worker and replica agrees on it; changing any key ends all sessions.
    session_secret: str | None = field(default=None, repr=False)
    session_hours: float = DEFAULT_SESSION_HOURS
    # Always mark the session cookie Secure (it is already when the request is HTTPS).
    cookie_secure: bool = False
    # OTLP ingest: read a root span whose links all point into one other trace as a
    # sub-agent run of that trace's run. Off: only explicit parents are stored.
    otlp_infer_parent_from_links: bool = True
    # Server-side redaction: a TOML policy applied to every span before it is stored (see
    # agentflight.redaction). Unset: spans are stored as sent.
    redaction_file: str | None = None
    # A value whose redaction fails: "redact" stores the span with [REDACTION_FAILED] in
    # its place; "reject" doesn't store the span (reported as rejected).
    redaction_on_error: str = "redact"
    # Run diff limits: per run, checked before a run is loaded, and diffs running at once
    # (more get 429 with Retry-After)
    max_diff_spans: int = DEFAULT_MAX_DIFF_SPANS
    max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS
    max_concurrent_diffs: int = DEFAULT_MAX_CONCURRENT_DIFFS
    # Run whole-run diffs in worker processes, off the server's GIL (False: on a server
    # thread; in-memory SQLite always runs on a thread)
    diff_processes: bool = True
    max_export_runs: int = DEFAULT_MAX_EXPORT_RUNS
    max_export_spool_bytes: int = DEFAULT_MAX_EXPORT_SPOOL_BYTES
    max_import_bytes: int = DEFAULT_MAX_IMPORT_BYTES
    max_import_runs: int = DEFAULT_MAX_IMPORT_RUNS
    max_agent_view_spans: int = DEFAULT_MAX_AGENT_VIEW_SPANS

    @property
    def api_keys(self) -> dict[str, frozenset[Permission]]:
        keys = dict(self.scoped_keys)
        if self.api_key:
            keys[self.api_key] = ALL_PERMISSIONS
        return keys

    @property
    def api_key_name(self) -> str:
        """The setting the all-permission key is named by in messages."""
        return self.api_key_env or LEGACY_API_KEY_ENV

    def startup_notices(self) -> list[tuple[int, str]]:
        """``(log level, message)`` pairs about how the all-permission key was configured."""
        notices: list[tuple[int, str]] = []
        if self.ignored_api_key is not None:
            notices.append(
                (
                    logging.INFO,
                    f"{LEGACY_API_KEY_ENV} is ignored by the server because "
                    f"{ADMIN_API_KEY_ENV} is set (it grants no permissions here; list it in "
                    f"{SCOPED_API_KEYS_ENV} if the server should accept it)",
                )
            )
        elif self.api_key and self.api_key_env == LEGACY_API_KEY_ENV:
            notices.append(
                (
                    logging.WARNING,
                    f"{LEGACY_API_KEY_ENV} as the server's all-permission key is deprecated; "
                    f"set {ADMIN_API_KEY_ENV} instead (same value; viewer sessions stay "
                    f"valid). {LEGACY_API_KEY_ENV} is the key SDK clients send, so on a "
                    "machine running both, the server would otherwise take the client's key "
                    "as its all-permission key",
                )
            )
        return notices

    def validate(self) -> None:
        if not self.auth_disabled and not self.api_key and not self.scoped_keys:
            raise RuntimeError(
                f"AgentFlight server needs {ADMIN_API_KEY_ENV} (or {SCOPED_API_KEYS_ENV}; "
                f"{LEGACY_API_KEY_ENV} still works but is deprecated on the server). For "
                "local development only, set AGENTFLIGHT_AUTH_DISABLED=true to run without "
                "authentication."
            )
        # Short keys are guessable, and there is no login rate limit yet, so refuse them.
        # Never include the key in the message.
        if self.api_key is not None and len(self.api_key) < MIN_KEY_CHARS:
            raise RuntimeError(
                f"{self.api_key_name} is shorter than {MIN_KEY_CHARS} characters; "
                "generate one with: openssl rand -hex 32"
            )
        for n, (key, _) in enumerate(self.scoped_keys, start=1):
            if len(key) < MIN_KEY_CHARS:
                raise RuntimeError(
                    f"AGENTFLIGHT_API_KEYS key #{n} is shorter than {MIN_KEY_CHARS} "
                    "characters; generate one with: openssl rand -hex 32"
                )
        if self.api_key and any(k == self.api_key for k, _ in self.scoped_keys):
            if self.api_key_name == LEGACY_API_KEY_ENV:
                raise RuntimeError(
                    f"{SCOPED_API_KEYS_ENV} repeats {LEGACY_API_KEY_ENV}. "
                    f"{LEGACY_API_KEY_ENV} is also the key SDK clients send, so a client and "
                    "the server on one machine share it: the server read the client's key "
                    f"as its all-permission key. Set {ADMIN_API_KEY_ENV} to the server's own "
                    f"all-permission key; then the server ignores {LEGACY_API_KEY_ENV}, and "
                    f"the client's key gets only the permissions {SCOPED_API_KEYS_ENV} lists"
                )
            raise RuntimeError(
                f"{SCOPED_API_KEYS_ENV} repeats {ADMIN_API_KEY_ENV}: the all-permission key "
                f"can't also be a scoped key; use a different key in {SCOPED_API_KEYS_ENV}"
            )
        if any(not perms for _, perms in self.scoped_keys):
            raise RuntimeError("every AGENTFLIGHT_API_KEYS entry needs a permission")
        if self.retention_days <= 0 or self.cleanup_interval_hours <= 0:
            raise RuntimeError("retention days and cleanup interval must be positive")
        if self.stale_after_minutes < 0:
            raise RuntimeError("AGENTFLIGHT_STALE_AFTER_MINUTES must be 0 (off) or positive")
        limits = {
            "AGENTFLIGHT_MAX_BODY_BYTES": self.max_body_bytes,
            "AGENTFLIGHT_MAX_SPANS_PER_BATCH": self.max_spans_per_batch,
            "AGENTFLIGHT_MAX_ATTRIBUTE_CHARS": self.max_attribute_chars,
            "AGENTFLIGHT_MAX_ATTRIBUTES_PER_SPAN": self.max_attributes_per_span,
            "AGENTFLIGHT_MAX_EVENTS_PER_SPAN": self.max_events_per_span,
            "AGENTFLIGHT_MAX_DIFF_SPANS": self.max_diff_spans,
            "AGENTFLIGHT_MAX_DIFF_CHARS": self.max_diff_chars,
            "AGENTFLIGHT_MAX_CONCURRENT_DIFFS": self.max_concurrent_diffs,
            "AGENTFLIGHT_MAX_EXPORT_RUNS": self.max_export_runs,
            "AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES": self.max_export_spool_bytes,
            "AGENTFLIGHT_MAX_IMPORT_BYTES": self.max_import_bytes,
            "AGENTFLIGHT_MAX_IMPORT_RUNS": self.max_import_runs,
            "AGENTFLIGHT_MAX_AGENT_VIEW_SPANS": self.max_agent_view_spans,
        }
        for name, value in limits.items():
            if value <= 0:
                raise RuntimeError(f"{name} must be positive")
        if self.redaction_on_error not in ("redact", "reject"):
            raise RuntimeError("AGENTFLIGHT_REDACTION_ON_ERROR must be 'redact' or 'reject'")
        if self.session_hours <= 0:
            raise RuntimeError("AGENTFLIGHT_SESSION_HOURS must be positive")
        if self.session_secret is not None and len(self.session_secret) < 32:
            raise RuntimeError("AGENTFLIGHT_SESSION_SECRET must be at least 32 characters")

    def abandoned_before_ns(self, now_ns: int) -> int | None:
        """Runs still ``running`` whose last span arrived before this are abandoned."""
        if self.stale_after_minutes <= 0:
            return None
        return now_ns - int(self.stale_after_minutes * 60 * 1_000_000_000)

    @classmethod
    def from_env(cls) -> Settings:
        admin_key = os.environ.get(ADMIN_API_KEY_ENV) or None
        legacy_key = os.environ.get(LEGACY_API_KEY_ENV) or None
        api_key: str | None
        api_key_env: str | None
        ignored: str | None
        if admin_key is not None:
            # AGENTFLIGHT_ADMIN_API_KEY wins; AGENTFLIGHT_API_KEY (likely a client's key on
            # the same machine) is ignored entirely, never an error.
            api_key, api_key_env, ignored = admin_key, ADMIN_API_KEY_ENV, legacy_key
        else:
            api_key = legacy_key
            api_key_env = LEGACY_API_KEY_ENV if legacy_key else None
            ignored = None
        return cls(
            api_key=api_key,
            api_key_env=api_key_env,
            ignored_api_key=ignored,
            scoped_keys=parse_api_keys(os.environ.get(SCOPED_API_KEYS_ENV)),
            auth_disabled=_bool("AGENTFLIGHT_AUTH_DISABLED", False),
            retention_enabled=_bool("AGENTFLIGHT_RETENTION_ENABLED", True),
            retention_days=float(os.environ.get("AGENTFLIGHT_RETENTION_DAYS", "30")),
            cleanup_interval_hours=float(
                os.environ.get("AGENTFLIGHT_CLEANUP_INTERVAL_HOURS", "24")
            ),
            stale_after_minutes=_float(
                "AGENTFLIGHT_STALE_AFTER_MINUTES", DEFAULT_STALE_AFTER_MINUTES
            ),
            max_body_bytes=_int("AGENTFLIGHT_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
            max_spans_per_batch=_int(
                "AGENTFLIGHT_MAX_SPANS_PER_BATCH", DEFAULT_MAX_SPANS_PER_BATCH
            ),
            max_attribute_chars=_int(
                "AGENTFLIGHT_MAX_ATTRIBUTE_CHARS", DEFAULT_MAX_ATTRIBUTE_CHARS
            ),
            max_attributes_per_span=_int(
                "AGENTFLIGHT_MAX_ATTRIBUTES_PER_SPAN", DEFAULT_MAX_ATTRIBUTES_PER_SPAN
            ),
            max_events_per_span=_int(
                "AGENTFLIGHT_MAX_EVENTS_PER_SPAN", DEFAULT_MAX_EVENTS_PER_SPAN
            ),
            session_secret=os.environ.get("AGENTFLIGHT_SESSION_SECRET") or None,
            session_hours=_float("AGENTFLIGHT_SESSION_HOURS", DEFAULT_SESSION_HOURS),
            cookie_secure=_bool("AGENTFLIGHT_COOKIE_SECURE", False),
            otlp_infer_parent_from_links=_bool("AGENTFLIGHT_OTLP_INFER_PARENT_FROM_LINKS", True),
            redaction_file=os.environ.get("AGENTFLIGHT_REDACTION_FILE") or None,
            redaction_on_error=(
                os.environ.get("AGENTFLIGHT_REDACTION_ON_ERROR", "redact").strip().lower()
            ),
            max_diff_spans=_int("AGENTFLIGHT_MAX_DIFF_SPANS", DEFAULT_MAX_DIFF_SPANS),
            max_diff_chars=_int("AGENTFLIGHT_MAX_DIFF_CHARS", DEFAULT_MAX_DIFF_CHARS),
            max_concurrent_diffs=_int(
                "AGENTFLIGHT_MAX_CONCURRENT_DIFFS", DEFAULT_MAX_CONCURRENT_DIFFS
            ),
            diff_processes=_bool("AGENTFLIGHT_DIFF_PROCESSES", True),
            max_export_runs=_int("AGENTFLIGHT_MAX_EXPORT_RUNS", DEFAULT_MAX_EXPORT_RUNS),
            max_export_spool_bytes=_int(
                "AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES", DEFAULT_MAX_EXPORT_SPOOL_BYTES
            ),
            max_import_bytes=_int("AGENTFLIGHT_MAX_IMPORT_BYTES", DEFAULT_MAX_IMPORT_BYTES),
            max_import_runs=_int("AGENTFLIGHT_MAX_IMPORT_RUNS", DEFAULT_MAX_IMPORT_RUNS),
            max_agent_view_spans=_int(
                "AGENTFLIGHT_MAX_AGENT_VIEW_SPANS", DEFAULT_MAX_AGENT_VIEW_SPANS
            ),
        )
