"""Bootstrap configuration: defaults, file loading, env overrides, validation."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tm import config
from tm.config import Config, ConfigError


def test_defaults_match_the_documented_values() -> None:
    cfg = Config()
    assert cfg.server.listen == "127.0.0.1:8080"
    assert cfg.server.base_path == "/"
    assert cfg.database.path == "./tm.db"
    assert cfg.database.maintenance_hour == 4
    assert cfg.poll.interval == timedelta(seconds=3)
    assert cfg.poll.max_concurrent_instances == 16
    assert cfg.content.enabled is True
    assert cfg.content.batch == 20
    assert cfg.actions.max_batch == 500
    assert cfg.security.cookie_secure is True
    assert cfg.metrics.path == "/metrics"
    assert cfg.server.sse_backlog == 20


def test_missing_file_is_not_an_error(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TM_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nowhere"))
    cfg = config.load()
    assert cfg.path == ""
    assert cfg.server.listen == "127.0.0.1:8080"


def test_explicit_missing_file_is_an_error(tmp_path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        config.load(str(tmp_path / "absent.yaml"))


def test_loads_go_style_durations(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("poll:\n  interval: 10s\n  timeout: 1m30s\ndatabase:\n  retain_samples: 720h\n")
    cfg = config.load(str(path))
    assert cfg.poll.interval == timedelta(seconds=10)
    assert cfg.poll.timeout == timedelta(seconds=90)
    assert cfg.database.retain_samples == timedelta(hours=720)
    assert cfg.path == str(path)


def test_unknown_key_is_rejected(tmp_path) -> None:
    """A typo'd key must fail loudly. Silently keeping the default is how
    `poll.intervl: 60s` turns into a mystery in production."""
    path = tmp_path / "config.yaml"
    path.write_text("poll:\n  intervl: 60s\n")
    with pytest.raises(ConfigError):
        config.load(str(path))


def test_unknown_top_level_section_is_rejected(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("serverr:\n  listen: ':9000'\n")
    with pytest.raises(ConfigError):
        config.load(str(path))


def test_empty_file_yields_defaults(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("")
    assert config.load(str(path)).server.listen == "127.0.0.1:8080"


def test_non_mapping_file_is_rejected(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- a\n- b\n")
    with pytest.raises(ConfigError, match="mapping"):
        config.load(str(path))


# ── Environment overrides ────────────────────────────────────────────────


def test_env_overrides_every_scalar_kind() -> None:
    cfg = Config()
    config.apply_env(
        cfg,
        {
            "TM_SERVER_LISTEN": "0.0.0.0:9999",
            "TM_POLL_INTERVAL": "45s",
            "TM_POLL_MAX_CONCURRENT_INSTANCES": "4",
            "TM_SECURITY_COOKIE_SECURE": "false",
            "TM_SERVER_TRUSTED_PROXIES": "10.0.0.1, 10.0.0.2",
            "TM_CONTENT_ENABLED": "0",
        },
    )
    assert cfg.server.listen == "0.0.0.0:9999"
    assert cfg.poll.interval == timedelta(seconds=45)
    assert cfg.poll.max_concurrent_instances == 4
    assert cfg.security.cookie_secure is False
    assert cfg.server.trusted_proxies == ["10.0.0.1", "10.0.0.2"]
    assert cfg.content.enabled is False


def test_env_reaches_nested_sections() -> None:
    cfg = Config()
    config.apply_env(cfg, {"TM_SERVER_TLS_CERT_FILE": "/etc/cert.pem"})
    assert cfg.server.tls.cert_file == "/etc/cert.pem"


def test_the_database_path_is_overridable_by_environment() -> None:
    """The one override a container image cannot do without: the image ships
    a config, the volume decides where the database lives."""
    cfg = Config()
    config.apply_env(cfg, {"TM_DATABASE_PATH": "/data/tm.db", "TM_METRICS_PATH": "/m"})
    assert cfg.database.path == "/data/tm.db"
    assert cfg.metrics.path == "/m"


def test_the_config_source_path_is_not_itself_overridable() -> None:
    """`Config.path` records where the config was read from. Letting
    TM_PATH rewrite it would have it disagree with reality."""
    cfg = Config(path="/etc/tm.yaml")
    config.apply_env(cfg, {"TM_PATH": "/somewhere/else.yaml"})
    assert cfg.path == "/etc/tm.yaml"


def test_unparseable_env_value_is_ignored_not_fatal() -> None:
    """An override is a convenience; a bad one must not stop a service that
    has a perfectly good config file."""
    cfg = Config()
    config.apply_env(cfg, {"TM_POLL_INTERVAL": "banana", "TM_ACTIONS_MAX_BATCH": "lots"})
    assert cfg.poll.interval == timedelta(seconds=3)
    assert cfg.actions.max_batch == 500


# ── Validation ───────────────────────────────────────────────────────────


def test_base_path_is_normalised() -> None:
    cfg = Config()
    cfg.server.base_path = "/tm/"
    config.validate(cfg)
    assert cfg.server.base_path == "/tm"


def test_root_base_path_stays_a_single_slash() -> None:
    cfg = Config()
    config.validate(cfg)
    assert cfg.server.base_path == "/"


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        ("server", "listen", "", "server.listen"),
        ("database", "path", "", "database.path"),
        ("database", "maintenance_hour", 24, "maintenance_hour"),
        ("poll", "interval", timedelta(milliseconds=500), "poll.interval"),
        ("actions", "max_batch", 0, "actions.max_batch"),
        ("content", "batch", 0, "content.batch"),
        ("content", "max_attempts", 0, "content.max_attempts"),
        ("log", "level", "loud", "log.level"),
        ("log", "format", "xml", "log.format"),
        ("security", "cookie_same_site", "maybe", "cookie_same_site"),
    ],
)
def test_validation_rejects(section: str, field: str, value: object, message: str) -> None:
    cfg = Config()
    setattr(getattr(cfg, section), field, value)
    with pytest.raises(ConfigError, match=message):
        config.validate(cfg)


def test_backoff_range_is_checked() -> None:
    cfg = Config()
    cfg.poll.backoff_min = timedelta(seconds=90)
    cfg.poll.backoff_max = timedelta(seconds=60)
    with pytest.raises(ConfigError, match="backoff"):
        config.validate(cfg)


def test_two_secret_key_sources_conflict() -> None:
    cfg = Config()
    cfg.security.secret_key = "abc"
    cfg.security.secret_key_file = "/etc/tm.key"
    with pytest.raises(ConfigError, match="at most one"):
        config.validate(cfg)


def test_every_problem_is_reported_not_just_the_first() -> None:
    """Fixing config one error per restart is miserable."""
    cfg = Config()
    cfg.server.listen = ""
    cfg.log.level = "loud"
    cfg.actions.max_batch = 0
    with pytest.raises(ConfigError) as err:
        config.validate(cfg)
    text = str(err.value)
    assert "server.listen" in text
    assert "log.level" in text
    assert "actions.max_batch" in text


# ── Locating ─────────────────────────────────────────────────────────────


def test_locate_prefers_explicit_then_env(tmp_path, monkeypatch) -> None:
    explicit = tmp_path / "explicit.yaml"
    from_env = tmp_path / "env.yaml"
    explicit.touch()
    from_env.touch()
    monkeypatch.setenv("TM_CONFIG", str(from_env))
    assert config.locate(str(explicit)) == str(explicit)
    assert config.locate("") == str(from_env)


def test_locate_finds_cwd_config(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TM_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").touch()
    assert config.locate("") == "config.yaml"


def test_a_zero_sse_backlog_is_rejected() -> None:
    from tm.config import validate

    cfg = Config()
    cfg.server.sse_backlog = 0
    with pytest.raises(ConfigError, match="sse_backlog"):
        validate(cfg)
