"""The command surface.

Exit codes and output format are the contract a script depends on, so those
are what these tests pin — along with the rule that data goes to stdout and
diagnostics to stderr, which is what makes `-o json | jq` work.
"""

from __future__ import annotations

import json
import sys

import pytest
from typer.testing import CliRunner

from tm.cli import EXIT_CONFIG, EXIT_WARNINGS, _register_subcommands, app
from tm.cli.output import format_bytes, format_duration, render, short_hash, truncate
from tm.cli.serve import SWITCH_INTERVAL, AnnouncingServer
from tm.poller import Poller

_register_subcommands()
runner = CliRunner()


@pytest.fixture
def workspace(tmp_path):
    """A config pointing at a scratch database."""
    config = tmp_path / "config.yaml"
    config.write_text(
        f"database:\n  path: {tmp_path / 'tm.db'}\n"
        "log:\n  level: error\n  format: json\n"
        "security:\n  cookie_secure: false\n"
    )
    return config


def tm(workspace, *args: str):
    return runner.invoke(app, ["--config", str(workspace), *args])


# ── Root ─────────────────────────────────────────────────────────────────


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "tm " in result.stdout


def test_help_lists_every_command_group() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for group in ("instance", "tracker", "torrent", "content", "upload", "prowlarr", "user"):
        assert group in result.stdout


def test_a_bad_output_format_is_a_usage_error(workspace) -> None:
    result = tm(workspace, "-o", "xml", "stats")
    assert result.exit_code == EXIT_CONFIG


def test_a_missing_config_is_a_usage_error(tmp_path) -> None:
    result = runner.invoke(app, ["--config", str(tmp_path / "absent.yaml"), "stats"])
    assert result.exit_code == EXIT_CONFIG


# ── migrate ──────────────────────────────────────────────────────────────


def test_migrate_reports_the_schema(workspace) -> None:
    result = tm(workspace, "migrate")
    assert result.exit_code == 0
    assert "applied:" in result.stdout
    assert "pending:   none" in result.stdout


def test_migrate_status_does_not_migrate(workspace) -> None:
    """`--status` must not change a database it is reporting on."""
    result = tm(workspace, "migrate", "--status")
    assert result.exit_code == 0
    assert "applied:   0" in result.stdout


# ── instance ─────────────────────────────────────────────────────────────


def test_instance_lifecycle(workspace) -> None:
    tm(workspace, "migrate")
    assert (
        tm(workspace, "instance", "add", "--name", "box", "--url", "http://b.test").exit_code == 0
    )

    listed = tm(workspace, "instance", "list")
    assert "box" in listed.stdout

    assert tm(workspace, "instance", "edit", "1", "--name", "renamed").exit_code == 0
    assert "renamed" in tm(workspace, "instance", "list").stdout

    assert tm(workspace, "-y", "instance", "remove", "1").exit_code == 0
    assert "(no rows)" in tm(workspace, "instance", "list").stdout


def test_an_instance_poll_interval(workspace) -> None:
    def interval() -> int:
        listed = tm(workspace, "-o", "json", "instance", "list").stdout
        return json.loads(listed)[0]["poll_interval"]

    tm(workspace, "init")
    tm(workspace, "instance", "add", "--name", "box", "--url", "http://b.test")
    assert interval() == 0
    assert tm(workspace, "instance", "edit", "box", "--poll-interval", "30").exit_code == 0
    assert interval() == 30
    tm(workspace, "instance", "edit", "box", "--name", "renamed")
    assert interval() == 30
    assert tm(workspace, "instance", "edit", "1", "--poll-interval", "-5").exit_code != 0
    assert interval() == 30


def test_a_duplicate_instance_name_is_a_usage_error(workspace) -> None:
    tm(workspace, "migrate")
    tm(workspace, "instance", "add", "--name", "dupe", "--url", "http://a.test")
    result = tm(workspace, "instance", "add", "--name", "dupe", "--url", "http://b.test")
    assert result.exit_code == EXIT_CONFIG


def test_editing_an_unknown_instance_is_not_found(workspace) -> None:
    tm(workspace, "migrate")
    assert tm(workspace, "instance", "edit", "nope", "--name", "x").exit_code == EXIT_CONFIG


def test_an_instance_password_is_never_printed(workspace) -> None:
    tm(workspace, "migrate")
    tm(workspace, "instance", "add", "--name", "box", "--url", "http://b.test", "-p", "s3cret")
    for args in (["instance", "list"], ["-o", "json", "instance", "list"]):
        assert "s3cret" not in tm(workspace, *args).stdout


# ── tracker ──────────────────────────────────────────────────────────────


def test_tracker_and_policy(workspace) -> None:
    tm(workspace, "migrate")
    assert (
        tm(workspace, "tracker", "add", "hd", "--name", "HD", "--host", "t.hd.example").exit_code
        == 0
    )
    assert tm(workspace, "tracker", "policy", "set", "hd", "--min-ratio", "1.0").exit_code == 0

    shown = tm(workspace, "tracker", "show", "hd")
    assert "t.hd.example" in shown.stdout
    assert "min_ratio=1.0" in shown.stdout


def test_an_unknown_tracker_is_not_found(workspace) -> None:
    tm(workspace, "migrate")
    assert tm(workspace, "tracker", "show", "nope").exit_code == EXIT_CONFIG


def test_hosts_can_be_bound_and_unbound(workspace) -> None:
    tm(workspace, "migrate")
    tm(workspace, "tracker", "add", "hd")
    assert tm(workspace, "tracker", "hosts", "add", "hd", "a.example").exit_code == 0
    assert "a.example" in tm(workspace, "tracker", "show", "hd").stdout
    assert tm(workspace, "tracker", "hosts", "remove", "a.example").exit_code == 0


# ── torrent ──────────────────────────────────────────────────────────────


def test_a_tracker_answers_for_library_subcategories(workspace) -> None:
    tm(workspace, "tracker", "add", "hd", "--name", "HD")
    # A top-level category stands for each of its subcategories.
    assert tm(workspace, "tracker", "subcategories", "set", "hd", "ignored", "video").exit_code == 0
    set_one = tm(workspace, "tracker", "subcategories", "set", "hd", "allowed", "video/movies")
    assert set_one.exit_code == 0 and "video/movies" in set_one.stdout
    listed = json.loads(
        tm(workspace, "-o", "json", "tracker", "subcategories", "list", "hd").stdout
    )
    states = {s["path"]: s["state"] for s in listed}
    assert states["video/movies"] == "allowed"
    assert {v for p, v in states.items() if p.startswith("video/") and p != "video/movies"} == {
        "ignored"
    }
    assert {v for p, v in states.items() if not p.startswith("video/")} == {"unset"}
    assert "1 subcategories allowed" in tm(workspace, "tracker", "show", "hd").stdout

    bad = tm(workspace, "tracker", "subcategories", "set", "hd", "maybe", "video/movies")
    assert bad.exit_code == EXIT_CONFIG and "unknown state" in bad.stderr


def test_torrent_list_on_an_empty_mirror(workspace) -> None:
    tm(workspace, "migrate")
    result = tm(workspace, "torrent", "list")
    assert result.exit_code == 0
    assert "(no rows)" in result.stdout


def test_a_malformed_ref_is_a_usage_error(workspace) -> None:
    """Every row prints `instance/hash`, so that is what is accepted."""
    tm(workspace, "migrate")
    assert tm(workspace, "torrent", "show", "not-a-ref").exit_code == EXIT_CONFIG
    assert tm(workspace, "torrent", "show", "abc/def").exit_code == EXIT_CONFIG


def test_an_unknown_torrent_is_not_found(workspace) -> None:
    tm(workspace, "migrate")
    assert tm(workspace, "torrent", "show", "1/deadbeef").exit_code == EXIT_CONFIG


# ── content ──────────────────────────────────────────────────────────────


def test_content_status_and_pause(workspace) -> None:
    tm(workspace, "migrate")
    assert "paused:      no" in tm(workspace, "content", "status").stdout
    assert tm(workspace, "content", "pause").exit_code == 0
    assert "paused:      yes" in tm(workspace, "content", "status").stdout
    assert tm(workspace, "content", "resume").exit_code == 0
    assert "paused:      no" in tm(workspace, "content", "status").stdout


def test_content_groups_on_an_empty_database(workspace) -> None:
    tm(workspace, "migrate")
    assert tm(workspace, "content", "groups").exit_code == 0


# ── prowlarr ─────────────────────────────────────────────────────────────


def test_prowlarr_status_without_configuration_is_not_found(workspace) -> None:
    tm(workspace, "migrate")
    assert tm(workspace, "prowlarr", "status").exit_code == EXIT_CONFIG


def test_prowlarr_sync_without_configuration_fails_clearly(workspace) -> None:
    """Diagnostics go to stderr so `-o json | jq` is never polluted."""
    tm(workspace, "migrate")
    result = tm(workspace, "prowlarr", "sync")
    assert result.exit_code != 0
    assert "not configured" in result.stderr
    assert result.stdout == ""


# ── config and secret ────────────────────────────────────────────────────


def test_config_show_round_trips_to_loadable_yaml(workspace, tmp_path) -> None:
    """`tm config show` must produce something you can actually save."""
    import yaml

    from tm.config import Config

    result = tm(workspace, "config", "show")
    assert result.exit_code == 0
    data = yaml.safe_load(result.stdout)
    Config.model_validate(data)  # must not raise


def test_config_init_uses_go_duration_spelling(workspace) -> None:
    """An operator's existing file is full of `3s` and `720h`."""
    result = tm(workspace, "config", "init")
    assert result.exit_code == 0
    assert "interval: 3s" in result.stdout


def test_config_path_reports_the_file(workspace) -> None:
    assert str(workspace) in tm(workspace, "config", "path").stdout


def test_secret_show_never_prints_the_key(workspace) -> None:
    tm(workspace, "migrate")
    result = tm(workspace, "secret", "show")
    assert result.exit_code == 0
    assert "key source:" in result.stdout
    key = (workspace.parent / "tm.db.key").read_text().strip()
    assert key not in result.stdout


def test_rotation_keeps_credentials_readable(workspace) -> None:
    """A rotation that loses the old key before writing the new one loses
    every credential."""
    tm(workspace, "migrate")
    tm(workspace, "instance", "add", "--name", "box", "--url", "http://b.test", "-p", "s3cret")
    assert tm(workspace, "-y", "secret", "rotate").exit_code == 0
    assert "credentials  1 instance(s) readable" in tm(workspace, "doctor").stdout
    assert (workspace.parent / "tm.db.key.old").exists()


# ── doctor ───────────────────────────────────────────────────────────────


def test_doctor_reports_fts5_and_wal(workspace) -> None:
    tm(workspace, "migrate")
    result = tm(workspace, "doctor")
    # Exit 2 because no account is configured yet — a warning, not a fault.
    assert result.exit_code == EXIT_WARNINGS
    assert "fts5  available" in result.stdout
    assert "journal  wal" in result.stdout


def test_doctor_exits_zero_when_everything_is_fine(workspace) -> None:
    tm(workspace, "migrate")
    runner.invoke(
        app, ["--config", str(workspace), "user", "set-password"], input="hunter2hunter2\n"
    )
    result = tm(workspace, "doctor")
    assert result.exit_code == 0
    assert "no problems found" in result.stdout


def test_doctor_separates_warnings_from_faults(workspace) -> None:
    """Exit 2 means "nothing is broken, but look at this"; a monitoring
    script needs to tell that from a real failure."""
    result = tm(workspace, "doctor")  # unmigrated: pending schema
    assert result.exit_code == EXIT_WARNINGS
    assert "warning(s)" in result.stderr


def test_a_deliberate_exit_code_is_not_swallowed(workspace) -> None:
    """typer.Exit subclasses RuntimeError, so a broad handler around the
    command body will report a deliberate code as a generic failure and
    collapse every documented exit code onto 1."""
    result = tm(workspace, "doctor")
    assert result.exit_code == EXIT_WARNINGS
    assert "tm: 2" not in result.stderr


def test_doctor_warns_about_a_missing_account(workspace) -> None:
    tm(workspace, "migrate")
    assert "no password set" in tm(workspace, "doctor").stdout


def test_doctor_warns_about_pending_migrations(workspace) -> None:
    assert "pending" in tm(workspace, "doctor").stdout


# ── serve ────────────────────────────────────────────────────────────────


def test_what_serve_connects(workspace, monkeypatch) -> None:
    """Each part has its own tests."""
    asked: list[int | str] = []
    monkeypatch.setattr(Poller, "hurry", lambda poller, instance_id: asked.append(instance_id))
    monkeypatch.setattr(Poller, "reload", lambda poller: asked.append("reload"))
    intervals: list[float] = []
    monkeypatch.setattr(sys, "setswitchinterval", intervals.append)

    async def serve(server: AnnouncingServer, sockets: object = None) -> None:
        deps = server.config.app.state.deps
        try:
            deps.actions._hurry(7)
            deps.pollers.reload()
        finally:
            await deps.aclose()

    monkeypatch.setattr(AnnouncingServer, "serve", serve)
    assert tm(workspace, "serve").exit_code == 0
    assert asked == [7, "reload"]
    assert intervals == [SWITCH_INTERVAL]


# ── Output helpers ───────────────────────────────────────────────────────


def test_json_output_is_parseable(workspace) -> None:
    tm(workspace, "migrate")
    tm(workspace, "tracker", "add", "hd", "--name", "HD")
    result = tm(workspace, "-o", "json", "tracker", "list")
    assert json.loads(result.stdout)[0]["slug"] == "hd"


def test_csv_output_has_a_header(workspace) -> None:
    tm(workspace, "migrate")
    tm(workspace, "tracker", "add", "hd", "--name", "HD")
    lines = tm(workspace, "-o", "csv", "tracker", "list").stdout.strip().splitlines()
    assert lines[0].startswith("SLUG,")
    assert lines[1].startswith("hd,")


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0 B"), (512, "512 B"), (1024, "1.0 KiB"), (1024**3, "1.0 GiB")],
)
def test_format_bytes(value: int, text: str) -> None:
    assert format_bytes(value) == text


@pytest.mark.parametrize(
    ("seconds", "text"), [(30, "30s"), (90, "1m"), (5400, "1h30m"), (90000, "1d1h")]
)
def test_format_duration(seconds: int, text: str) -> None:
    assert format_duration(seconds) == text


def test_truncate_marks_what_it_cut() -> None:
    assert truncate("abcdefgh", 4) == "abc…"
    assert truncate("abc", 10) == "abc"


def test_short_hash() -> None:
    assert short_hash("0123456789abcdef") == "01234567"


def test_an_empty_table_says_so(capsys) -> None:
    render("table", ["A"], [], None)
    assert "(no rows)" in capsys.readouterr().out
