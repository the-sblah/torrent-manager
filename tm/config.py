"""The bootstrap tier of configuration: the settings that must be known
before the process can start.

Operational state — instances, trackers, Prowlarr — lives in the database
instead, so this file stays small enough to read in one sitting and a
misconfigured deployment fails at startup rather than halfway through a poll.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from tm.duration import Duration, parse_duration


class ConfigError(Exception):
    """A configuration file that cannot be loaded or does not validate."""


class _Section(BaseModel):
    # A typo'd key is an error, not a silent default. This is the Pydantic
    # spelling of the Go decoder's KnownFields(true), and it exists because
    # a misspelled `poll.intervl` that silently kept the default was the
    # kind of bug that only shows up as "why is it slow in production".
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class TLS(_Section):
    cert_file: str = ""
    key_file: str = ""

    @property
    def enabled(self) -> bool:
        """Whether the server should terminate TLS itself."""
        return bool(self.cert_file and self.key_file)


class Server(_Section):
    listen: str = "127.0.0.1:8080"
    base_path: str = "/"
    trusted_proxies: list[str] = Field(default_factory=list)
    read_timeout: Duration = timedelta(seconds=15)
    write_timeout: Duration = timedelta(seconds=30)
    shutdown_grace: Duration = timedelta(seconds=10)
    tls: TLS = Field(default_factory=TLS)


class Database(_Section):
    path: str = "./tm.db"
    busy_timeout: Duration = timedelta(seconds=5)
    retain_samples: Duration = timedelta(hours=336)
    retain_rollups: Duration = timedelta(hours=17520)
    retain_audit: Duration = timedelta(hours=8760)
    maintenance_hour: int = 4


class Security(_Section):
    secret_key: str = ""
    secret_key_file: str = ""
    session_ttl: Duration = timedelta(hours=720)
    session_idle_ttl: Duration = timedelta(hours=168)
    cookie_secure: bool = True
    cookie_same_site: str = "lax"
    login_rate_limit: int = 5


class Poll(_Section):
    interval: Duration = timedelta(seconds=3)
    tracker_refresh: Duration = timedelta(seconds=60)
    timeout: Duration = timedelta(seconds=20)
    backoff_min: Duration = timedelta(seconds=1)
    backoff_max: Duration = timedelta(seconds=60)
    max_concurrent_instances: int = 16


class Content(_Section):
    """Bounds the content-identity scan.

    It needs one ``torrents/export`` per infohash, so the defaults are
    deliberately gentle: the scan is never urgent, and an operator on a
    metered seedbox should be able to slow it down rather than turn it off.
    """

    enabled: bool = True
    batch: int = 20
    interval: Duration = timedelta(seconds=5)
    idle_interval: Duration = timedelta(minutes=15)
    retry_backoff: Duration = timedelta(hours=1)
    max_attempts: int = 6


class Disk(_Section):
    """The media library on disk, matched to the torrents by inode.

    ``roots`` are ``path=subcategory`` pairs: a folder of the library and
    the subcategory its content is filed in. ``path_map`` translates the
    save paths qBittorrent reports into paths this process can read, as
    ``qbit-prefix=local-prefix`` pairs. No roots, no scan.
    """

    roots: list[str] = Field(default_factory=list)
    path_map: list[str] = Field(default_factory=list)
    interval: Duration = timedelta(hours=24)
    extensions: list[str] = Field(
        default_factory=lambda: [
            ".mkv",
            ".mp4",
            ".avi",
            ".m4v",
            ".ts",
            ".mov",
            ".wmv",
            ".mp3",
            ".flac",
            ".m4a",
            ".ogg",
            ".opus",
            ".aac",
        ]
    )


class Health(_Section):
    """Probing each tracker's site and announce hosts: whether they answer,
    and how fast. ``interval`` 0 turns it off."""

    interval: Duration = timedelta(minutes=5)
    timeout: Duration = timedelta(seconds=15)
    retain: Duration = timedelta(days=90)


class Actions(_Section):
    require_delete_confirmation: bool = True
    max_batch: int = 500
    timeout: Duration = timedelta(seconds=60)


class Log(_Section):
    level: str = "info"
    format: str = "auto"
    include_caller: bool = False


class Metrics(_Section):
    enabled: bool = True
    path: str = "/metrics"
    listen: str = ""
    require_auth: bool = False


class Config(_Section):
    """The whole bootstrap tier. Every field has a working default, so a
    missing file is not an error."""

    server: Server = Field(default_factory=Server)
    database: Database = Field(default_factory=Database)
    security: Security = Field(default_factory=Security)
    poll: Poll = Field(default_factory=Poll)
    content: Content = Field(default_factory=Content)
    disk: Disk = Field(default_factory=Disk)
    health: Health = Field(default_factory=Health)
    actions: Actions = Field(default_factory=Actions)
    log: Log = Field(default_factory=Log)
    metrics: Metrics = Field(default_factory=Metrics)

    # Where this config was loaded from, for `tm config path`. Excluded
    # from serialisation so `tm config show` round-trips to a usable file.
    path: str = Field(default="", exclude=True)


# ── Locating ─────────────────────────────────────────────────────────────


def locate(explicit: str = "") -> str:
    """Return the first config path that exists, in the documented order.

    An empty return means "no file; use defaults".
    """
    if explicit:
        return explicit
    if env := os.environ.get("TM_CONFIG"):
        return env

    candidates = [Path("./config.yaml")]
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        candidates.append(Path(xdg) / "torrent-manager" / "config.yaml")
    else:
        candidates.append(Path.home() / ".config" / "torrent-manager" / "config.yaml")
    candidates.append(Path("/etc/torrent-manager/config.yaml"))

    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def load(explicit: str = "") -> Config:
    """Resolve the config file, apply environment overrides and validate.

    An explicit path that does not exist is an error; an absent default
    path is not.
    """
    path = locate(explicit)
    data: dict[str, Any] = {}

    if path:
        try:
            raw = Path(path).read_text()
        except FileNotFoundError:
            if explicit:
                raise ConfigError(f"config file not found: {explicit}") from None
            path = ""
        except OSError as err:
            raise ConfigError(f"reading config {path}: {err}") from err
        else:
            try:
                data = yaml.safe_load(raw) or {}
            except yaml.YAMLError as err:
                raise ConfigError(f"parsing config {path}: {err}") from err
            if not isinstance(data, dict):
                raise ConfigError(f"parsing config {path}: top level must be a mapping")
    elif explicit:
        raise ConfigError(f"config file not found: {explicit}")

    try:
        cfg = Config.model_validate(data)
    except Exception as err:
        where = f" {path}" if path else ""
        raise ConfigError(f"parsing config{where}: {err}") from err

    cfg.path = path
    apply_env(cfg)
    validate(cfg)
    return cfg


# ── Environment overrides ────────────────────────────────────────────────


def apply_env(cfg: Config, environ: Mapping[str, str] | None = None) -> None:
    """Overlay ``TM_``-prefixed environment variables onto a config.

    Only the bootstrap tier is overridable this way: instances are
    operational state and belong in the database.
    """
    _walk(cfg, "TM", os.environ if environ is None else environ)


def _walk(model: BaseModel, prefix: str, environ: Mapping[str, str]) -> None:
    for name, info in type(model).model_fields.items():
        # `exclude` marks the fields that are not part of the file format,
        # the way `yaml:"-"` does in the Go build: only `Config.path`,
        # which records where the config came from. Skipping by name here
        # would also silence TM_DATABASE_PATH and TM_METRICS_PATH.
        if info.exclude:
            continue
        key = f"{prefix}_{name.upper()}"
        current = getattr(model, name)
        if isinstance(current, BaseModel):
            _walk(current, key, environ)
            continue
        raw = environ.get(key)
        if raw is None:
            continue
        coerced = _coerce(current, raw)
        if coerced is not None:
            setattr(model, name, coerced)


def _coerce(current: Any, raw: str) -> Any:
    """Convert an environment string to the field's type.

    An unparseable value is ignored rather than fatal, matching the Go
    behaviour: an override is a convenience, and a bad one should not stop
    a service that has a perfectly good config file.
    """
    if isinstance(current, timedelta):
        try:
            return parse_duration(raw)
        except ValueError:
            return None
    if isinstance(current, list):
        return [part.strip() for part in raw.split(",")]
    if isinstance(current, bool):
        lowered = raw.strip().lower()
        if lowered in ("1", "t", "true", "yes", "on"):
            return True
        if lowered in ("0", "f", "false", "no", "off"):
            return False
        return None
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            return None
    return raw


# ── Validation ───────────────────────────────────────────────────────────


def validate(cfg: Config) -> None:
    """Check the resolved configuration, reporting every problem rather
    than only the first: fixing config one error per restart is miserable."""
    problems: list[str] = []

    if not cfg.server.listen:
        problems.append("server.listen must not be empty")
    if not cfg.server.base_path.startswith("/"):
        problems.append("server.base_path must start with /")
    cfg.server.base_path = "/" + cfg.server.base_path.strip("/")

    if not cfg.database.path:
        problems.append("database.path must not be empty")
    if not 0 <= cfg.database.maintenance_hour <= 23:
        problems.append("database.maintenance_hour must be 0-23")

    if cfg.poll.interval < timedelta(seconds=1):
        problems.append("poll.interval must be at least 1s")
    if cfg.poll.backoff_min <= timedelta(0) or cfg.poll.backoff_max < cfg.poll.backoff_min:
        problems.append("poll.backoff_min must be > 0 and <= poll.backoff_max")

    if cfg.actions.max_batch < 1:
        problems.append("actions.max_batch must be at least 1")

    if cfg.content.batch < 1:
        problems.append("content.batch must be at least 1")
    if cfg.content.interval < timedelta(seconds=1):
        problems.append("content.interval must be at least 1s")
    if cfg.content.max_attempts < 1:
        problems.append("content.max_attempts must be at least 1")

    if cfg.log.level not in ("trace", "debug", "info", "warn", "error"):
        problems.append("log.level must be one of trace|debug|info|warn|error")
    if cfg.log.format not in ("auto", "json", "console"):
        problems.append("log.format must be one of auto|json|console")
    if cfg.security.cookie_same_site.lower() not in ("lax", "strict", "none"):
        problems.append("security.cookie_same_site must be one of lax|strict|none")
    if cfg.security.secret_key and cfg.security.secret_key_file:
        problems.append("set at most one of security.secret_key and security.secret_key_file")

    if problems:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(problems))
