"""`tm serve` stopping with browsers connected.

uvicorn waits for open connections before it runs the application's own
shutdown, and an event stream never ends by itself — so every open tab used
to hold a stopping server for the whole grace period, after which uvicorn
cancelled it. The first two run the real process, because that ordering
belongs to uvicorn and only shows in a real shutdown.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn

from tm.cli.serve import AnnouncingServer
from tm.sse import Hub

PASSWORD = "shutdown-check-123"
GRACE = 20


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], str]]:
    port = _free_port()
    env = {
        **os.environ,
        "TM_DATABASE_PATH": str(tmp_path / "tm.db"),
        "TM_LOG_LEVEL": "warn",
        "TM_SERVER_LISTEN": f"127.0.0.1:{port}",
        "TM_SECURITY_COOKIE_SECURE": "false",
        # Long enough that waiting it out is unmistakable in the timing.
        "TM_SERVER_SHUTDOWN_GRACE": f"{GRACE}s",
    }
    tm = [sys.executable, "-m", "tm"]
    subprocess.run([*tm, "migrate"], env=env, check=True, capture_output=True, timeout=60)
    subprocess.run(
        [*tm, "user", "set-password"],
        env=env,
        input=f"{PASSWORD}\n{PASSWORD}\n".encode(),
        check=True,
        capture_output=True,
        timeout=60,
    )
    process = subprocess.Popen(
        [*tm, "serve", "--no-poll"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{base}/login", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline or process.poll() is not None:
            process.kill()
            pytest.fail("tm serve did not start")
        time.sleep(0.2)
    try:
        yield process, base
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()


def test_open_streams_are_told_and_the_server_stops_promptly(
    server: tuple[subprocess.Popen[bytes], str],
) -> None:
    process, base = server
    with httpx.Client(base_url=base, timeout=GRACE + 10) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        with client.stream("GET", "/api/v1/events") as stream:
            lines = stream.iter_lines()
            assert next(lines).startswith("retry: 10000"), "reconnects paced at 10 s"
            assert next(lines) == ": connected"

            process.send_signal(signal.SIGINT)
            stopped_at = time.monotonic()
            received = list(lines)

    assert "event: shutdown" in received, f"not told the server is stopping: {received}"
    assert any(line.startswith("data:") and "10000" in line for line in received)

    process.wait(timeout=GRACE + 10)
    took = time.monotonic() - stopped_at
    assert took < GRACE / 4, f"took {took:.1f}s to stop: the stream held it for the grace period"
    assert process.returncode == 0


def test_stopping_with_no_browser_connected_is_unchanged(
    server: tuple[subprocess.Popen[bytes], str],
) -> None:
    process, _ = server
    started = time.monotonic()
    process.send_signal(signal.SIGINT)
    process.wait(timeout=GRACE + 10)
    assert time.monotonic() - started < GRACE / 4
    assert process.returncode == 0


async def test_a_signal_ends_the_wait_at_once(monkeypatch) -> None:
    """Rather than being looked for ten times a second."""
    ticks: list[int] = []

    async def on_tick(server: AnnouncingServer, counter: int) -> bool:
        ticks.append(counter)
        return server.should_exit

    monkeypatch.setattr(AnnouncingServer, "on_tick", on_tick)
    server = AnnouncingServer(Hub(), uvicorn.Config("unused"))
    waiting = asyncio.create_task(server.main_loop())
    await asyncio.sleep(0.3)
    assert ticks == [0]

    server.handle_exit(signal.SIGTERM, None)
    await asyncio.wait_for(waiting, 0.5)
