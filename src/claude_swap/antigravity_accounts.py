# Antigravity(agy) 계정 여러 개의 로그인을 보관하고 사용량을 읽는 모듈
"""Save and read multiple Antigravity (``agy``) account logins.

Antigravity uses the ``gemini`` Keychain service. Its unified login is used
only while ``~/.gemini/antigravity-unified-session`` exists; otherwise ``agy``
reads the legacy login, even when both exist. This module keeps a copy of each saved account's
login blob under its own Keychain item (service ``claude-swap-antigravity``,
account = email address) and lists usage per account.

The active account uses the ordinary ``agy`` environment.
An inactive saved account with a unified login that still carries an access
token is read through an isolated HOME and private Keychain copy, so its
refresh never touches the shared ``agy`` login. Everything else is served from
a small local cache of the last successful read. The saved login blob is still
read to verify that a row belongs to the account.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from claude_swap import fsutil, gemini_usage, macos_keychain, paths
from claude_swap.locking import FileLock

AGY_SERVICE = "gemini"
AGY_ACCOUNT = "antigravity"
UNIFIED_ACCOUNT = "antigravity-unified"
UNIFIED_BACKUP = "__restore_unified__"

STORE_SERVICE = "claude-swap-antigravity"
RESTORE_ACCOUNT = "__restore__"

BLOB_PREFIX = "go-keyring-base64:"

# Fixed, non-secret error text. Account rows and top-level responses never echo
# raw `agy` stderr, Keychain details, tokens, blobs or email addresses.
SAVED_LOGIN_MISSING = (
    "The saved Antigravity login is missing. Add the account again."
)
SAVED_LOGIN_UNREADABLE = "The saved Antigravity login could not be read."
SAVED_LOGIN_MISMATCH = (
    "The saved Antigravity login belongs to a different account. "
    "Add the account again."
)
LOGIN_CHANGED = (
    "Antigravity changed its login while this account was being read. "
    "Refresh to try again."
)
USAGE_UNREADABLE = "Antigravity usage could not be read."
USAGE_TIMED_OUT = "Antigravity usage timed out."
USAGE_MISMATCH = "Antigravity returned usage for a different account."
BUDGET_EXHAUSTED = (
    "Antigravity usage check ran out of time before every account was read."
)
RECOVERY_FAILED = (
    "A previous Antigravity account restore could not be completed. "
    "Try again before reading or changing accounts."
)
INACTIVE_USAGE_UNAVAILABLE = (
    "No cached usage for this saved account. Switch to it to read its quota."
)


class AntigravityAccountsError(gemini_usage.GeminiUsageError):
    """An Antigravity account operation failed."""


# ---------------------------------------------------------------- paths


def state_dir() -> Path:
    """Directory holding the saved-account list, marker file and lock."""
    return paths.get_backup_root() / "antigravity"


def _accounts_path() -> Path:
    return state_dir() / "accounts.json"


def _restore_path() -> Path:
    return state_dir() / "restore-pending.json"


def _lock_path() -> Path:
    return state_dir() / ".lock"


def _usage_cache_path() -> Path:
    return state_dir() / "usage-cache.json"


# Inactive rows never start ``agy``. They can only show the last successful
# active read, and only while that reading is recent enough to be useful.
USAGE_CACHE_MAX_AGE_S = 6 * 60 * 60.0


# ---------------------------------------------------------------- usage cache


def _cache_key(email: str) -> str:
    return email.strip().lower()


def _load_usage_cache() -> dict[str, dict[str, Any]]:
    """Read the local cache; any unreadable/corrupt file is simply empty."""
    try:
        data = json.loads(_usage_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("accounts")
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def _save_usage_cache(entries: dict[str, dict[str, Any]]) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "accounts": entries}
    fsutil.atomic_write_text(_usage_cache_path(), json.dumps(payload) + "\n")


def _usage_from_json(data: dict[str, Any]) -> gemini_usage.GeminiUsage | None:
    """Rebuild a cached :class:`GeminiUsage`, keeping its original fetch time."""
    fetched_at = gemini_usage._parse_iso_ts(data.get("fetchedAt"))
    if fetched_at is None:
        return None
    email = data.get("email")
    plan = data.get("plan")
    project_id = data.get("projectId")
    if email is not None and not isinstance(email, str):
        return None
    if plan is not None and not isinstance(plan, str):
        return None
    if project_id is not None and not isinstance(project_id, str):
        return None
    raw_buckets = data.get("buckets")
    if not isinstance(raw_buckets, list):
        return None
    buckets: list[gemini_usage.QuotaBucket] = []
    for raw in raw_buckets:
        if not isinstance(raw, dict):
            return None
        model_id = raw.get("modelId")
        label = raw.get("label")
        used = raw.get("usedPercent")
        remaining = raw.get("remainingFraction")
        token_type = raw.get("tokenType")
        group = raw.get("group")
        window = raw.get("window")
        if not isinstance(model_id, str) or not isinstance(label, str):
            return None
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            return None
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            return None
        if not 0 <= used <= 100 or not 0 <= remaining <= 1:
            return None
        if token_type is not None and not isinstance(token_type, str):
            return None
        if group is not None and not isinstance(group, str):
            return None
        if window is not None and not isinstance(window, str):
            return None
        buckets.append(
            gemini_usage.QuotaBucket(
                model_id=model_id,
                label=label,
                used_percent=float(used),
                remaining_fraction=float(remaining),
                reset_at=gemini_usage._parse_iso_ts(raw.get("resetsAt")),
                token_type=token_type,
                group=group,
                window=window,
            )
        )
    return gemini_usage.GeminiUsage(
        email=email,
        plan=plan,
        project_id=project_id,
        buckets=buckets,
        fetched_at=fetched_at,
        provider="antigravity",
    )


def _cached_usage(
    email: str, *, now: float | None = None
) -> gemini_usage.GeminiUsage | None:
    """The cached usage for ``email``, or ``None`` when absent/stale/mismatched.

    The record must name the same account as the row it is served for; a
    cached row is never shown under a different email. Cache failures are
    deliberately silent: they only mean "no cached usage".
    """
    record = _load_usage_cache().get(_cache_key(email))
    if record is None or not isinstance(record.get("email"), str):
        return None
    if not _same_email(record["email"], email):
        return None
    raw_usage = record.get("usage")
    if not isinstance(raw_usage, dict):
        return None
    usage = _usage_from_json(raw_usage)
    if usage is None:
        return None
    if usage.email is not None and not _same_email(usage.email, email):
        return None
    reference = time.time() if now is None else now
    if not 0 <= reference - usage.fetched_at <= USAGE_CACHE_MAX_AGE_S:
        return None
    return usage


def _write_cached_usage(email: str, usage: gemini_usage.GeminiUsage) -> None:
    """Remember a successful active read. Never fail the read over cache I/O."""
    try:
        entries = _load_usage_cache()
        entries[_cache_key(email)] = {
            "email": email,
            "usage": usage.to_json(),
        }
        _save_usage_cache(entries)
    except (OSError, ValueError, TypeError):
        pass


def _delete_cached_usage(email: str) -> None:
    """Forget one account's cached usage; harmless when there is nothing saved."""
    try:
        entries = _load_usage_cache()
        if entries.pop(_cache_key(email), None) is None:
            return
        _save_usage_cache(entries)
    except (OSError, ValueError, TypeError):
        pass


# ---------------------------------------------------------------- login blobs


def _payload(blob: str | None) -> dict[str, Any]:
    if not blob:
        return {}
    text = blob
    try:
        if text.startswith(BLOB_PREFIX):
            encoded = text[len(BLOB_PREFIX) :]
            encoded += "=" * (-len(encoded) % 4)
            text = base64.b64decode(encoded).decode("utf-8")
        data = json.loads(text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def blob_email(blob: str | None) -> str | None:
    """Identify a raw or go-keyring-base64 login without logging credentials."""
    data = _payload(blob)
    email = data.get("id_token_email")
    if not isinstance(email, str):
        return None
    email = email.strip()
    return email or None


def _isolation_eligible(blob: str | None) -> bool:
    """Only unified agy logins support the isolated CLI environment."""
    data = _payload(blob)
    if data.get("unified") is not True:
        return False
    token = data.get("token")
    if not isinstance(token, dict):
        return False
    access = token.get("access_token")
    return isinstance(access, str) and bool(access.strip())


def supported() -> bool:
    """Antigravity account storage is a macOS-only feature."""
    return sys.platform == "darwin"


# ---------------------------------------------------------------- account registry


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _registry_entries() -> list[dict[str, str]]:
    try:
        data = json.loads(_accounts_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("accounts")
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        email = item.get("email")
        if not isinstance(email, str) or not email.strip():
            continue
        added = item.get("addedAt")
        entries.append(
            {
                "email": email.strip(),
                "addedAt": added if isinstance(added, str) else _now_iso(),
            }
        )
    return entries


def _save_accounts(entries: list[dict[str, str]]) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "accounts": entries}
    fsutil.atomic_write_text(_accounts_path(), json.dumps(payload, indent=2) + "\n")


def load_accounts() -> list[str]:
    """Saved account emails, in the order they were added."""
    return [entry["email"] for entry in _registry_entries()]


def _add_to_registry(email: str) -> bool:
    """Add ``email``; return ``True`` only when it was not there already."""
    entries = _registry_entries()
    lowered = email.lower()
    for entry in entries:
        if entry["email"].lower() == lowered:
            if entry["email"] != email:
                entry["email"] = email
                _save_accounts(entries)
            return False
    entries.append({"email": email, "addedAt": _now_iso()})
    _save_accounts(entries)
    return True


def _remove_from_registry(email: str) -> bool:
    entries = _registry_entries()
    lowered = email.lower()
    kept = [entry for entry in entries if entry["email"].lower() != lowered]
    if len(kept) == len(entries):
        return False
    _save_accounts(kept)
    return True


def _stored_email(saved: list[str], email: str) -> str:
    lowered = email.lower()
    for candidate in saved:
        if candidate.lower() == lowered:
            return candidate
    return email


# ---------------------------------------------------------------- live agy item


def _session_flag() -> Path:
    return Path.home() / ".gemini" / "antigravity-unified-session"


def _set_session_flag(on: bool) -> None:
    if on:
        _session_flag().parent.mkdir(mode=0o700, exist_ok=True)
        _session_flag().touch(mode=0o600)
    else:
        _session_flag().unlink(missing_ok=True)


def _unified_in_use() -> bool:
    """Whether ``agy`` reads its unified slot. Orca flips this per account."""
    setting = os.environ.get("AGY_UNIFIED_LOGIN", "").strip().lower()
    return setting in ("", "1", "true", "on") and _session_flag().exists()


def _read_live() -> str | None:
    unified = None
    if _unified_in_use():
        unified = macos_keychain.get_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    if unified is not None:
        if _payload(unified).get("unified") is not True or not blob_email(unified):
            raise AntigravityAccountsError(SAVED_LOGIN_UNREADABLE)
        return unified
    return macos_keychain.get_password(AGY_SERVICE, AGY_ACCOUNT)


def _write_live(blob: str) -> None:
    macos_keychain.set_password(AGY_SERVICE, AGY_ACCOUNT, blob)


def _sync_stored(email: str, blob: str) -> None:
    """Refresh a saved copy, but never replace a unified login with a legacy one.

    Only unified copies can be read while the account is inactive.
    """
    if _payload(blob).get("unified") is not True and _isolation_eligible(
        macos_keychain.get_password(STORE_SERVICE, email)
    ):
        return
    macos_keychain.set_password(STORE_SERVICE, email, blob)


def _delete_live() -> None:
    macos_keychain.delete_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    macos_keychain.delete_password(AGY_SERVICE, AGY_ACCOUNT)


# ---------------------------------------------------------------- lock + crash recovery


@contextmanager
def _lock(timeout: float) -> Iterator[None]:
    lock = FileLock(_lock_path(), timeout=timeout)
    if not lock.acquire():
        raise AntigravityAccountsError(
            "Another Antigravity account operation is in progress (a sign-in "
            "may be open in Terminal). Try again in a moment."
        )
    try:
        yield
    finally:
        lock.release()


def _write_marker(mode: str, **slots: str | bool) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_text(_restore_path(), json.dumps({"mode": mode, **slots}) + "\n")


def _same_email(left: str | None, right: str | None) -> bool:
    return (
        left is not None
        and right is not None
        and left.strip().lower() == right.strip().lower()
    )


def _same_live(left: str | None, right: str | None) -> bool:
    """Whether two live blobs name the same signed-in account (None-safe)."""
    if left is None or right is None:
        return left is right
    return _same_email(blob_email(left), blob_email(right))


def _usage_mismatch(usage: gemini_usage.GeminiUsage | None, expected: str) -> bool:
    # agy may omit email. The live Keychain identity is checked separately.
    return usage is not None and usage.email is not None and not _same_email(
        usage.email, expected
    )


def _safe_usage_error(exc: BaseException) -> str:
    """Map a provider failure to fixed text without echoing stderr or tokens."""
    text = str(exc).lower()
    if any(word in text for word in ("not signed in", "not logged in", "sign in with", "agy login")):
        return "Sign in with agy again using this account to refresh its saved login."
    if "timed out" in text or "timeout" in text:
        return USAGE_TIMED_OUT
    return USAGE_UNREADABLE


def _clear_swap() -> None:
    _restore_path().unlink(missing_ok=True)
    macos_keychain.delete_password(STORE_SERVICE, RESTORE_ACCOUNT)
    macos_keychain.delete_password(STORE_SERVICE, UNIFIED_BACKUP)


def recover_pending_swap(*, updated: str | None = None) -> bool:
    """Restore only marked slots. Old markers cover the classic slot alone."""
    marker = _restore_path()
    if not marker.exists():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        slots = [(AGY_ACCOUNT, RESTORE_ACCOUNT, data.get("mode"))]
        if "unified" in data:
            slots.append((UNIFIED_ACCOUNT, UNIFIED_BACKUP, data["unified"]))
        originals = {}
        for account, backup, mode in slots:
            if mode not in ("restore", "delete"):
                raise ValueError
            value = None
            if mode == "restore":
                value = macos_keychain.get_password(STORE_SERVICE, backup)
                if not value:
                    raise ValueError
            originals[account] = value
        if updated is not None:
            slot = UNIFIED_ACCOUNT if _payload(updated).get("unified") is True else AGY_ACCOUNT
            originals[slot] = updated
        # Validate both backups before altering either slot. Keep the marker
        # through partial restores so the next lock holder can retry.
        for account, value in originals.items():
            if value is None:
                macos_keychain.delete_password(AGY_SERVICE, account)
            elif account == AGY_ACCOUNT:
                _write_live(value)
            else:
                macos_keychain.set_password(AGY_SERVICE, account, value)
        if "session" in data:
            _set_session_flag(
                data["session"] is True or _payload(updated).get("unified") is True
            )
    except (ValueError, *macos_keychain.KEYCHAIN_ERRORS):
        raise AntigravityAccountsError(RECOVERY_FAILED) from None
    _clear_swap()
    return True


def _begin_swap(live: str | None) -> None:
    """Keep both originals in Keychain. Only presence flags go on disk."""
    unified = macos_keychain.get_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    classic = live
    if unified is not None and _unified_in_use():
        if unified != live:
            raise AntigravityAccountsError(LOGIN_CHANGED)
        classic = macos_keychain.get_password(AGY_SERVICE, AGY_ACCOUNT)
    elif _payload(live).get("unified") is True:
        raise AntigravityAccountsError(LOGIN_CHANGED)
    if unified is not None:
        macos_keychain.set_password(STORE_SERVICE, UNIFIED_BACKUP, unified)
    if classic is not None:
        macos_keychain.set_password(STORE_SERVICE, RESTORE_ACCOUNT, classic)
    _write_marker(
        "restore" if classic is not None else "delete",
        unified="restore" if unified is not None else "delete",
        session=_session_flag().exists(),
    )


def _end_swap(live: str | None) -> None:
    """Restore original slots and keep a refresh of the active credential."""
    recover_pending_swap(updated=live)


# ---------------------------------------------------------------- commands


def add_current() -> tuple[str, bool]:
    """Save the login ``agy`` is currently using. Returns ``(email, created)``."""
    if not supported():
        raise AntigravityAccountsError(
            "Antigravity accounts are only supported on macOS."
        )
    with _lock(10.0):
        recover_pending_swap()
        live = _read_live()
        if live is None:
            raise AntigravityAccountsError(
                "Antigravity (`agy`) is not signed in. Run `agy login` first."
            )
        email = blob_email(live)
        if email is None:
            raise AntigravityAccountsError(
                "Could not read the account email from the Antigravity login."
            )
        macos_keychain.set_password(STORE_SERVICE, email, live)
        created = _add_to_registry(email)
    return email, created


def remove(email: str) -> str:
    """Forget a saved login without touching the account ``agy`` is using."""
    if not supported():
        raise AntigravityAccountsError(
            "Antigravity accounts are only supported on macOS."
        )
    with _lock(10.0):
        recover_pending_swap()
        entries = _registry_entries()
        lowered = email.strip().lower()
        for entry in entries:
            if entry["email"].lower() != lowered:
                continue
            stored = entry["email"]
            _remove_from_registry(stored)
            macos_keychain.delete_password(STORE_SERVICE, stored)
            _delete_cached_usage(stored)
            return stored
        raise AntigravityAccountsError(
            "No saved Antigravity account matches that email."
        )


@dataclass(frozen=True)
class AccountRow:
    """One saved (or currently live) Antigravity account and its quota."""

    email: str | None
    active: bool
    saved: bool
    usage: gemini_usage.GeminiUsage | None
    error: str | None
    cached: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "active": self.active,
            "saved": self.saved,
            "usage": self.usage.to_json() if self.usage is not None else None,
            "error": self.error,
            "cached": self.cached,
        }


def _single_account_usage(
    *,
    agy_path: str | Path | None,
) -> list[AccountRow]:
    """Legacy single-account path used off macOS or when ``agy`` is absent."""
    try:
        if agy_path:
            usage = gemini_usage.get_gemini_usage(agy_path=agy_path)
        else:
            usage = gemini_usage.get_gemini_usage()
    except gemini_usage.GeminiUsageError as e:
        raise AntigravityAccountsError(_safe_usage_error(e)) from None
    return [
        AccountRow(
            email=usage.email,
            active=True,
            saved=False,
            usage=usage,
            error=None,
        )
    ]


def list_usage(
    *,
    agy_path: str | Path | None = None,
    runner: Callable[..., Any] | None = None,
    timeout_s: float = 20.0,
    lock_timeout: float = 25.0,
    budget_s: float | None = None,
    recovery_margin_s: float = 0.0,
    clock: Callable[[], float] | None = None,
) -> list[AccountRow]:
    """Return one :class:`AccountRow` per saved account plus the live one.

    Query saved unified logins in private homes, falling back to the most
    recent verified usage when unavailable. ``budget_s`` is an
    optional monotonic-wall-clock budget for the whole pass (lock wait
    included), and ``recovery_margin_s`` is reserved across all queries.
    ``clock`` is injectable for tests.
    """
    if not supported() or (
        runner is None and gemini_usage.find_agy(agy_path) is None
    ):
        return _single_account_usage(agy_path=agy_path)

    now_fn = clock or time.monotonic
    deadline = None if budget_s is None else now_fn() + budget_s

    def remaining() -> float | None:
        return None if deadline is None else deadline - now_fn()

    def call_timeout() -> float | None:
        left = remaining()
        if left is None:
            return timeout_s
        available = left - recovery_margin_s
        if available <= 0.0:
            return None
        return min(timeout_s, available)

    lock_wait = lock_timeout
    left = remaining()
    if left is not None:
        lock_wait = min(lock_timeout, left - recovery_margin_s)
        if lock_wait <= 0.0:
            raise AntigravityAccountsError(BUDGET_EXHAUSTED)

    with _lock(lock_wait):
        if _restore_path().exists():
            # Reading usage must never write the shared login. A pending
            # restore is only cleared by an explicit account operation.
            raise AntigravityAccountsError(RECOVERY_FAILED)
        live = _read_live()
        live_email = blob_email(live)
        saved = load_accounts()
        saved_lower = {email.lower() for email in saved}
        live_lower = live_email.lower() if live_email is not None else None

        if not saved and live is None:
            # Surface a fixed safe message rather than agy's raw stderr.
            effective = call_timeout()
            if effective is None:
                raise AntigravityAccountsError(BUDGET_EXHAUSTED)
            try:
                gemini_usage.get_antigravity_usage(
                    agy_path=agy_path, timeout_s=effective, runner=runner
                )
            except gemini_usage.GeminiUsageError as e:
                raise AntigravityAccountsError(_safe_usage_error(e)) from None
            return []

        active_usage: gemini_usage.GeminiUsage | None = None
        active_error: str | None = None
        if live_email is not None:
            effective = call_timeout()
            if effective is None:
                active_error = BUDGET_EXHAUSTED
            else:
                try:
                    active_usage = gemini_usage.get_antigravity_usage(
                        agy_path=agy_path, timeout_s=effective, runner=runner
                    )
                except gemini_usage.GeminiUsageError as e:
                    active_error = _safe_usage_error(e)
                if _usage_mismatch(active_usage, live_email):
                    # Never display another account's quota under this row.
                    active_usage = None
                    active_error = USAGE_MISMATCH
            after = _read_live()
            after_email = blob_email(after)
            if after is not None and _same_email(after_email, live_email):
                # The active account's token may have refreshed during the
                # read. Keep the saved blob in step without touching the live
                # item, and remember the successful reading for this account.
                if live_lower in saved_lower:
                    _sync_stored(_stored_email(saved, live_email), after)
                    if active_usage is not None:
                        _write_cached_usage(live_email, active_usage)
            else:
                # The live login changed while it was being read. Keep the
                # externally written value, never cache the old account's
                # quota, and drop the active marker from that stale row.
                active_usage = None
                active_error = LOGIN_CHANGED
                live_email = after_email
                live_lower = after_email.lower() if after_email is not None else None

        inactive_saved = [
            email
            for email in saved
            if live_lower is None or email.lower() != live_lower
        ]
        # A read never puts a saved login into the shared item. Eligible
        # accounts are read one at a time through an isolated HOME/Keychain
        # copy; the local cache is the fallback on failure or out of budget.
        inactive_results: dict[
            str, tuple[gemini_usage.GeminiUsage | None, str | None, bool]
        ] = {}
        changed_during_isolation = False
        for email in inactive_saved:
            key = email.lower()
            try:
                blob = macos_keychain.get_password(STORE_SERVICE, email)
            except macos_keychain.KEYCHAIN_ERRORS:
                inactive_results[key] = (None, SAVED_LOGIN_UNREADABLE, False)
                continue
            if blob is None:
                inactive_results[key] = (None, SAVED_LOGIN_MISSING, False)
                continue
            if not _same_email(blob_email(blob), email):
                # Never serve a cache row under an account whose stored login
                # belongs to somebody else.
                inactive_results[key] = (None, SAVED_LOGIN_MISMATCH, False)
                continue

            usage: gemini_usage.GeminiUsage | None = None
            error: str | None = None
            cached = False
            if _isolation_eligible(blob):
                from claude_swap.antigravity_isolation import fetch

                effective = call_timeout()
                if changed_during_isolation or active_error == LOGIN_CHANGED:
                    error = LOGIN_CHANGED
                elif effective is None:
                    error = BUDGET_EXHAUSTED
                elif not _same_live(live, _read_live()):
                    changed_during_isolation = True
                    error = LOGIN_CHANGED
                else:
                    try:
                        fetched = fetch(email, blob, agy_path=agy_path, timeout_s=effective)
                    except gemini_usage.GeminiUsageError as exc:
                        error = _safe_usage_error(exc)
                    else:
                        if _usage_mismatch(fetched, email):
                            error = USAGE_MISMATCH
                        else:
                            usage = fetched
                            _write_cached_usage(email, usage)
                    if not _same_live(live, _read_live()):
                        changed_during_isolation = True

            if usage is None:
                fallback = _cached_usage(email)
                if fallback is not None:
                    usage = fallback
                    cached = True
                elif error is None:
                    error = INACTIVE_USAGE_UNAVAILABLE
            inactive_results[key] = (usage, error, cached)

        order: list[tuple[str, bool]] = []
        if live_email is not None and live_lower not in saved_lower:
            order.append((live_email, False))
        order.extend((email, True) for email in saved)

        rows: list[AccountRow] = []
        for email, is_saved in order:
            is_active = live_lower is not None and email.lower() == live_lower
            if is_active:
                rows.append(
                    AccountRow(
                        email=email,
                        active=not changed_during_isolation,
                        saved=is_saved,
                        usage=None if changed_during_isolation else active_usage,
                        error=LOGIN_CHANGED if changed_during_isolation else active_error,
                    )
                )
            else:
                usage, row_error, row_cached = inactive_results.get(
                    email.lower(),
                    (None, SAVED_LOGIN_MISSING, False),
                )
                rows.append(
                    AccountRow(
                        email=email,
                        active=False,
                        saved=is_saved,
                        usage=usage,
                        error=row_error,
                        cached=row_cached,
                    )
                )
        return rows


def login(
    *,
    agy_path: str | Path | None = None,
    interactive: Callable[[list[str]], int] | None = None,
    out: Callable[[str], None] = print,
) -> tuple[str, bool]:
    """Sign in to another Antigravity account and save it.

    The lock is held for the whole sign-in so nothing else swaps the live
    Keychain item while ``agy login`` is running. Returns ``(email, created)``.
    """
    if not supported():
        raise AntigravityAccountsError(
            "Antigravity accounts are only supported on macOS."
        )
    exe = gemini_usage.find_agy(agy_path)
    if exe is None:
        raise AntigravityAccountsError(
            "Antigravity CLI (`agy`) not found. Install Antigravity "
            "(https://antigravity.google) first."
        )
    if interactive is not None:
        run_interactive = interactive
    else:

        def run_interactive(argv: list[str]) -> int:
            return subprocess.run(argv).returncode

    with _lock(10.0):
        recover_pending_swap()
        original = _read_live()
        orig_email = blob_email(original)
        if original is not None and orig_email is not None:
            _sync_stored(orig_email, original)
            _add_to_registry(orig_email)
            out("Saved the current Antigravity login.")

        _begin_swap(original)
        keep_new = False
        try:
            _delete_live()
            out("Opening the Antigravity sign-in page in your browser...")
            rc = run_interactive([str(exe), "login"])
            new = _read_live()
            new_email = blob_email(new)
            if rc != 0 or new_email is None or new is None:
                raise AntigravityAccountsError(
                    "Antigravity sign-in did not finish, so nothing was added."
                )
            macos_keychain.set_password(STORE_SERVICE, new_email, new)
            created = _add_to_registry(new_email)
            keep_new = original is None or _same_email(orig_email, new_email)
        finally:
            if keep_new and original is not None:
                _end_swap(new)
            elif keep_new:
                _clear_swap()
            else:
                # A failed restore leaves recovery to the next locked operation.
                _end_swap(original)
        if not keep_new:
            out("Antigravity stays signed in to the previous account.")
        return new_email, created
