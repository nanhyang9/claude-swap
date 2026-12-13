# 상주 snapshot 서버를 앱처럼 다루는 실험용 Python 클라이언트
"""App-role client for the resident ``cswap snapshot --stdio`` prototype.

This is the experiment-side stand-in for the menu bar app: it starts the real
CLI lazily on the first request, sends one request at a time, validates the
response id, closes the pipes on lock/sleep/exit and waits for an in-progress
restore to finish. After a protocol, id or parse failure it uses the one-shot
``cswap snapshot`` path for the next request instead of restarting the child
immediately.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"


class SnapshotClientError(Exception):
    """The resident request failed and the next request must be one-shot."""


class SnapshotProtocolError(SnapshotClientError):
    """The child returned a malformed line, wrong id or an error envelope."""


@dataclass
class ClientStats:
    """Counters the comparison harness can print without reading secrets."""

    starts: int = 0
    requests: int = 0
    errors: int = 0
    fallbacks: int = 0


def default_command() -> list[str]:
    """The real CLI entry point, using the source tree when it is not installed."""
    return [sys.executable, "-m", "claude_swap", "snapshot"]


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{_SRC}{os.pathsep}{existing}" if existing else str(_SRC)
    )
    return env


def build_request(request_id: str, providers: Sequence[str]) -> dict[str, Any]:
    return {
        "version": 1,
        "id": request_id,
        "providers": list(providers),
    }


def parse_response(line: str, request_id: str) -> dict[str, Any]:
    """Decode and validate one resident response line."""
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SnapshotProtocolError("Snapshot response was not JSON.") from exc
    if not isinstance(payload, dict):
        raise SnapshotProtocolError("Snapshot response was not an object.")
    if payload.get("version") != 1:
        raise SnapshotProtocolError("Snapshot response version does not match.")
    if payload.get("id") != request_id:
        raise SnapshotProtocolError("Snapshot response id does not match.")
    if "error" in payload or not isinstance(payload.get("results"), dict):
        raise SnapshotProtocolError("Snapshot response reported an error.")
    return payload


@dataclass
class SnapshotClient:
    """One-request-at-a-time client with a one-shot fallback deadline."""

    command: list[str] = field(default_factory=default_command)
    timeout: float = 150.0
    shutdown_grace: float = 130.0
    stats: ClientStats = field(default_factory=ClientStats)

    def __post_init__(self) -> None:
        self._process: subprocess.Popen[str] | None = None
        self._fallback_next = False
        self._sequence = 0

    # ------------------------------------------------------------ lifecycle

    def _start(self) -> subprocess.Popen[str]:
        self._process = subprocess.Popen(
            [*self.command, "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=_child_env(),
        )
        self.stats.starts += 1
        return self._process

    def _ensure_process(self) -> subprocess.Popen[str]:
        process = self._process
        if process is not None and process.poll() is None:
            return process
        return self._start()

    def reconfigure(self, command: Sequence[str]) -> None:
        """Switch to a new CLI path safely (a logged-in CLI may have moved)."""
        new_command = list(command)
        if new_command == self.command:
            return
        self.shutdown(grace=5.0)
        self.command = new_command

    def shutdown(self, *, grace: float | None = None) -> None:
        """Close stdin, wait for the child to finish its restore, then reap it."""
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            process.wait(timeout=self.shutdown_grace if grace is None else grace)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def on_lock(self) -> None:
        self.shutdown()

    def on_sleep(self) -> None:
        self.shutdown()

    def on_app_exit(self) -> None:
        self.shutdown()

    def __enter__(self) -> SnapshotClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shutdown()

    # ------------------------------------------------------------ requests

    def request(
        self, providers: Sequence[str], *, request_id: str | None = None
    ) -> dict[str, Any]:
        """Send one request, or use the one-shot path after a failure."""
        names = list(providers)
        if request_id is None:
            self._sequence += 1
            request_id = f"app-{os.getpid()}-{self._sequence}"

        if self._fallback_next:
            self._fallback_next = False
            self.stats.fallbacks += 1
            envelope = self._one_shot(names)
            self.stats.requests += 1
            return envelope

        try:
            envelope = self._resident(names, request_id)
        except SnapshotClientError:
            self.stats.errors += 1
            self._fallback_next = True
            raise
        self.stats.requests += 1
        return envelope

    def _resident(self, providers: list[str], request_id: str) -> dict[str, Any]:
        process = self._ensure_process()
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(
                json.dumps(build_request(request_id, providers)) + "\n"
            )
            process.stdin.flush()
            line = process.stdout.readline()
        except (BrokenPipeError, OSError, ValueError) as exc:
            self.shutdown(grace=5.0)
            raise SnapshotClientError("Resident snapshot pipe failed.") from exc
        if not line:
            self.shutdown(grace=5.0)
            raise SnapshotClientError("Resident snapshot server closed.")
        try:
            return parse_response(line, request_id)
        except SnapshotProtocolError:
            self.shutdown(grace=5.0)
            raise

    def _one_shot(self, providers: list[str]) -> dict[str, Any]:
        completed = subprocess.run(
            [*self.command, "--providers", ",".join(providers), "--json"],
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=_child_env(),
        )
        if completed.returncode != 0:
            raise SnapshotClientError("One-shot snapshot failed.")
        try:
            payload = json.loads(completed.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SnapshotProtocolError("One-shot response was not JSON.") from exc
        if not isinstance(payload, dict) or not isinstance(
            payload.get("results"), dict
        ):
            raise SnapshotProtocolError("One-shot response was invalid.")
        return payload


def _demo() -> int:
    """Manual smoke path: one resident request, then close the pipes."""
    with SnapshotClient() as client:
        started = time.monotonic()
        response = client.request(["claude", "chatgpt", "antigravity"])
        print(json.dumps(response, ensure_ascii=False, indent=2))
        print(f"{time.monotonic() - started:.3f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(_demo())
