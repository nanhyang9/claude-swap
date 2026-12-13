# 한 줄 JSON 요청을 받아 매번 새 snapshot을 돌리는 상주 stdio 서버
"""Resident line-delimited JSON server for ``cswap snapshot --stdio``.

The protocol is deliberately small: one JSON object per line on stdin, one
JSON envelope per line on stdout. A request is::

    {"version": 1, "id": "app-1", "providers": ["claude", "chatgpt"]}

and a response is the version-1 envelope with the same request id::

    {"version": 1, "id": "app-1", "results": {...}}

Every request goes through the same :func:`claude_swap.snapshot.snapshot`
handler as the one-shot command, which builds a fresh switcher and reads the
latest on-disk account state. Nothing from a previous request (credentials,
account objects, locks or an event loop) is retained here. A malformed line or
an invalid request ends the process after one fixed, non-secret error response
so the app can fall back to one-shot mode on its next deadline.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, TextIO

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 1_048_576

_ERROR_PROTOCOL = {
    "code": "protocol",
    "message": "Invalid snapshot request",
}
_ERROR_TOO_LARGE = {
    "code": "protocol",
    "message": "Snapshot request is too large",
}
_ERROR_UNAVAILABLE = {
    "code": "unavailable",
    "message": "Snapshot response is unavailable",
}


class ProtocolError(Exception):
    """The request line is not a valid version-1 snapshot request."""


def _valid_id(value: Any) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def parse_request(payload: Any) -> tuple[str | int, list[str]]:
    """Validate a decoded request and return ``(id, providers)``."""
    if not isinstance(payload, dict):
        raise ProtocolError("Request must be a JSON object.")
    if payload.get("version") != PROTOCOL_VERSION:
        raise ProtocolError("Unsupported snapshot protocol version.")
    request_id = payload.get("id")
    if not _valid_id(request_id):
        raise ProtocolError("Request id must be a string or integer.")
    providers = payload.get("providers")
    if not isinstance(providers, list) or not providers:
        raise ProtocolError("At least one provider is required.")
    return request_id, providers


def _response_error(
    request_id: str | int | None, error: dict[str, str]
) -> dict[str, Any]:
    return {
        "version": PROTOCOL_VERSION,
        "id": request_id,
        "error": dict(error),
    }


def _write_line(stdout: TextIO, payload: dict[str, Any]) -> None:
    stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    stdout.write("\n")
    stdout.flush()


def _request_id_of(payload: Any) -> str | int | None:
    if isinstance(payload, dict) and _valid_id(payload.get("id")):
        return payload["id"]
    return None


def serve(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    snapshot_fn: Callable[[list[str]], dict[str, Any]] | None = None,
) -> int:
    """Serve requests until EOF, returning a process exit code.

    ``snapshot_fn`` is injectable for tests; production always resolves the
    shared :func:`claude_swap.snapshot.snapshot` handler. The handler is not
    imported or called until the first request arrives.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    protocol_errors: tuple[type[BaseException], ...] = ()

    while True:
        try:
            line = stdin.readline(MAX_LINE_BYTES + 1)
        except (OSError, ValueError):
            return 1
        if line == "":
            return 0

        if len(line) > MAX_LINE_BYTES:
            _write_line(stdout, _response_error(None, _ERROR_TOO_LARGE))
            return 1

        if not line.strip():
            _write_line(stdout, _response_error(None, _ERROR_PROTOCOL))
            return 1

        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            _write_line(stdout, _response_error(None, _ERROR_PROTOCOL))
            return 1

        try:
            request_id, providers = parse_request(payload)
        except ProtocolError:
            _write_line(
                stdout, _response_error(_request_id_of(payload), _ERROR_PROTOCOL)
            )
            return 1

        if snapshot_fn is None:
            # Imported only once a real request exists: process startup does
            # not probe accounts, settings, the Keychain or the network.
            from claude_swap.snapshot import SnapshotError
            from claude_swap.snapshot import snapshot as snapshot_fn

            protocol_errors = (SnapshotError,)

        try:
            envelope = snapshot_fn(providers)
        except protocol_errors:
            _write_line(stdout, _response_error(request_id, _ERROR_PROTOCOL))
            return 1
        except Exception:  # noqa: BLE001 - fixed text, never provider details
            _write_line(stdout, _response_error(request_id, _ERROR_UNAVAILABLE))
            return 1

        if not isinstance(envelope, dict) or not isinstance(
            envelope.get("results"), dict
        ):
            _write_line(stdout, _response_error(request_id, _ERROR_UNAVAILABLE))
            return 1

        try:
            _write_line(
                stdout,
                {
                    "version": PROTOCOL_VERSION,
                    "id": request_id,
                    "results": envelope["results"],
                },
            )
        except (BrokenPipeError, OSError, ValueError):
            return 1
