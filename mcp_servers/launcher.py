"""Process management for the demo MCP servers.

Starting a server is not part of the client protocol. These helpers live
beside the servers at the repository root so any chapter can spawn them
without importing a chapter package, and so the client's protocol module
stays about frames rather than about subprocesses.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ServerLaunchError(RuntimeError):
    """A server did not become reachable before the fixture gave up."""


def stdio_command(
    module: str, *, root: Path | None = None, extra: list[str] | None = None
) -> tuple[list[str], Path]:
    return (
        [
            sys.executable,
            "-u",
            "-m",
            f"mcp_servers.{module}",
            "--transport",
            "stdio",
            *(extra or []),
        ],
        root or ROOT,
    )


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def launch_http_server(
    module: str,
    *,
    port: int,
    root: Path | None = None,
    token: str | None = None,
    sse: bool = False,
    extra: list[str] | None = None,
) -> subprocess.Popen:
    command = [
        sys.executable,
        "-u",
        "-m",
        f"mcp_servers.{module}",
        "--transport",
        "http",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    if token is not None:
        command += ["--token", token]
    if sse:
        command.append("--sse")
    command += extra or []
    return subprocess.Popen(
        command,
        cwd=root or ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_for_port(
    host: str, port: int, *, timeout_s: float = 5.0, sleep=time.sleep
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            sleep(0.02)
    raise ServerLaunchError(f"server did not open {host}:{port} in time")


def stop_http_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
