# 프로바이더별 사용량을 하나의 JSON 봉투로 모으는 통합 스냅샷 모듈
"""One-shot provider snapshot shared by the CLI and the menu bar app.

The envelope is::

    {"version": 1, "results": {"<provider>": {"ok": true, "data": ...}}}

A provider that fails becomes ``{"ok": false, "error": {"code": ...,
"message": ...}}`` with fixed, non-secret text — raw ``agy``/HTTP stderr is
never forwarded. Only argument/protocol errors raise out of :func:`snapshot`;
ordinary provider failures keep exit code 0 for the CLI. Claude's optional
``schedule`` sits beside ``data``.
"""

from __future__ import annotations

from claude_swap import antigravity_accounts, chatgpt_usage
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.switcher import ClaudeAccountSwitcher

PROVIDERS: tuple[str, ...] = ("claude", "chatgpt", "antigravity")

# Antigravity may swap saved logins one at a time while reading inactive
# accounts. 120 s is the existing per-service limit; the margin is reserved
# for putting the live login back after the last swap.
ANTIGRAVITY_BUDGET_S = 120.0
ANTIGRAVITY_RECOVERY_MARGIN_S = 15.0

_ERROR_TIMEOUT = {"code": "timeout", "message": "Timed out"}
_ERROR_UNAVAILABLE = {"code": "unavailable", "message": "Usage unavailable"}


class SnapshotError(ClaudeSwitchError):
    """The snapshot request itself is invalid (unknown/empty provider)."""


def normalize_providers(providers: list[str]) -> list[str]:
    """Validate and deduplicate provider names, preserving request order."""
    if not isinstance(providers, (list, tuple)) or not providers:
        raise SnapshotError("At least one provider is required.")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in providers:
        name = raw.strip().lower() if isinstance(raw, str) else ""
        if not name:
            raise SnapshotError("Provider names must be non-empty.")
        if name not in PROVIDERS:
            raise SnapshotError(
                "Unknown provider. Use claude, chatgpt, or antigravity."
            )
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


def snapshot(providers: list[str]) -> dict:
    """Collect the requested providers into the version-1 JSON envelope.

    Providers run sequentially, in request order, each through the same data
    generation its individual command uses (no output re-parsing and no
    re-running ``cswap`` as a subprocess). A provider failure is isolated to
    that provider's result.
    """
    names = normalize_providers(providers)
    results: dict[str, dict] = {}
    for name in names:
        results[name] = _run_provider(name)
    return {"version": 1, "results": results}


def _run_provider(name: str) -> dict:
    try:
        if name == "claude":
            return _claude()
        if name == "chatgpt":
            return _chatgpt()
        return _antigravity()
    except Exception as exc:  # noqa: BLE001 - isolate one provider's failure
        return _failure(exc)


def _claude() -> dict:
    switcher = ClaudeAccountSwitcher()
    data = switcher.list_accounts(json_output=True)
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        return {"ok": False, "error": dict(_ERROR_UNAVAILABLE)}
    # The individual ``list --json`` payload carries the schedule as an
    # additive top-level field; the integrated envelope puts it beside data.
    data = dict(data)
    # A supported CLI with no active plan still uses the normal interval.
    schedule = data.pop("schedule", {"urgent": False})
    result: dict = {"ok": True, "data": data}
    if isinstance(schedule, dict):
        result["schedule"] = schedule
    return result


def _chatgpt() -> dict:
    usage = chatgpt_usage.get_chatgpt_usage()
    data = usage.to_json()
    if not isinstance(data, dict) or not isinstance(data.get("limits"), list):
        return {"ok": False, "error": dict(_ERROR_UNAVAILABLE)}
    return {"ok": True, "data": data}


def _antigravity() -> dict:
    rows = antigravity_accounts.list_usage(
        budget_s=ANTIGRAVITY_BUDGET_S,
        recovery_margin_s=ANTIGRAVITY_RECOVERY_MARGIN_S,
    )
    return {"ok": True, "data": {"accounts": [row.to_json() for row in rows]}}


def _failure(exc: BaseException) -> dict:
    text = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timed out" in text or "timeout" in text:
        return {"ok": False, "error": dict(_ERROR_TIMEOUT)}
    return {"ok": False, "error": dict(_ERROR_UNAVAILABLE)}
