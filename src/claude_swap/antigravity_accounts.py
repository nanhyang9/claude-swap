# Antigravity(agy) 계정 여러 개의 로그인을 보관하고 사용량을 읽는 모듈
"""Save and read multiple Antigravity (``agy``) account logins.

Antigravity uses the ``gemini`` Keychain service. Its unified login takes
precedence over the legacy login when both exist. This module keeps a copy of each saved account's
login blob under its own Keychain item (service ``claude-swap-antigravity``,
account = email address) and lists usage per account.

Reading an inactive account's quota means temporarily putting that account's
blob into ``agy``'s own Keychain item, running ``agy usage --json``, and
putting the live value back. A marker file plus a backup item make that swap
recoverable if the process dies mid-read, and a file lock keeps two cswap
processes (or a concurrent ``agy login`` in Terminal) from interleaving.
"""

from __future__ import annotations

import base64
import json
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


def _read_live() -> str | None:
    unified = macos_keychain.get_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    if unified is not None:
        if _payload(unified).get("unified") is not True or not blob_email(unified):
            raise AntigravityAccountsError(SAVED_LOGIN_UNREADABLE)
        return unified
    return macos_keychain.get_password(AGY_SERVICE, AGY_ACCOUNT)


def _write_live(blob: str) -> None:
    macos_keychain.set_password(AGY_SERVICE, AGY_ACCOUNT, blob)


def _delete_live() -> None:
    macos_keychain.delete_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    macos_keychain.delete_password(AGY_SERVICE, AGY_ACCOUNT)


def _install_saved(blob: str) -> None:
    if _payload(blob).get("unified") is True:
        macos_keychain.set_password(AGY_SERVICE, UNIFIED_ACCOUNT, blob)
        macos_keychain.delete_password(AGY_SERVICE, AGY_ACCOUNT)
    else:
        _write_live(blob)
        macos_keychain.delete_password(AGY_SERVICE, UNIFIED_ACCOUNT)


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


def _write_marker(mode: str, **slots: str) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_text(_restore_path(), json.dumps({"mode": mode, **slots}) + "\n")


def _same_email(left: str | None, right: str | None) -> bool:
    return (
        left is not None
        and right is not None
        and left.strip().lower() == right.strip().lower()
    )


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
    except (ValueError, *macos_keychain.KEYCHAIN_ERRORS):
        raise AntigravityAccountsError(RECOVERY_FAILED) from None
    _clear_swap()
    return True


def _begin_swap(live: str | None) -> None:
    """Keep both originals in Keychain. Only presence flags go on disk."""
    unified = macos_keychain.get_password(AGY_SERVICE, UNIFIED_ACCOUNT)
    classic = live
    if unified is None and _payload(live).get("unified") is True:
        raise AntigravityAccountsError(LOGIN_CHANGED)
    if unified is not None:
        if unified != live:
            raise AntigravityAccountsError(LOGIN_CHANGED)
        classic = macos_keychain.get_password(AGY_SERVICE, AGY_ACCOUNT)
        macos_keychain.set_password(STORE_SERVICE, UNIFIED_BACKUP, unified)
    if classic is not None:
        macos_keychain.set_password(STORE_SERVICE, RESTORE_ACCOUNT, classic)
    _write_marker(
        "restore" if classic is not None else "delete",
        unified="restore" if unified is not None else "delete",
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

    def to_json(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "active": self.active,
            "saved": self.saved,
            "usage": self.usage.to_json() if self.usage is not None else None,
            "error": self.error,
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

    ``budget_s`` is an optional monotonic-wall-clock budget for the whole
    pass (lock wait included). ``recovery_margin_s`` is held back so the
    final ``_end_swap`` can put the live login back; once less than that
    remains, no new account swap is started and unqueried rows carry a fixed
    error instead. ``clock`` is injectable for tests.
    """
    if not supported() or (
        runner is None and gemini_usage.find_agy(agy_path) is None
    ):
        return _single_account_usage(agy_path=agy_path)

    now_fn = clock or time.monotonic
    deadline = None if budget_s is None else now_fn() + budget_s

    def remaining() -> float | None:
        return None if deadline is None else deadline - now_fn()

    def can_start_swap() -> bool:
        left = remaining()
        return left is None or left - recovery_margin_s >= timeout_s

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
        recover_pending_swap()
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

        order: list[tuple[str, bool]] = []
        if live_email is not None and live_lower not in saved_lower:
            order.append((live_email, False))
        order.extend((email, True) for email in saved)

        active_usage: gemini_usage.GeminiUsage | None = None
        active_error: str | None = None
        external_change = False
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
                # read. Use that live value both for the saved blob and for the
                # restore backup the inactive pass writes back later.
                live = after
                if live_lower in saved_lower:
                    macos_keychain.set_password(
                        STORE_SERVICE, _stored_email(saved, live_email), after
                    )
            else:
                # The live item now belongs to some other account: keep the
                # externally written value, stop swapping, and do not label
                # the active row with usage we can no longer vouch for.
                external_change = True
                active_usage = None
                active_error = LOGIN_CHANGED

        inactive_saved = [
            email
            for email in saved
            if live_lower is None or email.lower() != live_lower
        ]
        inactive_results: dict[str, tuple[gemini_usage.GeminiUsage | None, str | None]] = {}
        if inactive_saved:
            if external_change or not can_start_swap():
                reason = LOGIN_CHANGED if external_change else BUDGET_EXHAUSTED
                for email in inactive_saved:
                    inactive_results[email.lower()] = (None, reason)
            else:
                restore_value = live
                _begin_swap(restore_value)
                try:
                    for index, email in enumerate(inactive_saved):
                        if not can_start_swap():
                            for rest in inactive_saved[index:]:
                                inactive_results[rest.lower()] = (
                                    None,
                                    BUDGET_EXHAUSTED,
                                )
                            break
                        usage: gemini_usage.GeminiUsage | None = None
                        row_error: str | None = None
                        try:
                            blob = macos_keychain.get_password(
                                STORE_SERVICE, email
                            )
                        except macos_keychain.KEYCHAIN_ERRORS:
                            blob = None
                            row_error = SAVED_LOGIN_UNREADABLE
                        if blob is None:
                            if row_error is None:
                                row_error = SAVED_LOGIN_MISSING
                            inactive_results[email.lower()] = (None, row_error)
                            continue
                        stored_email = blob_email(blob)
                        if not _same_email(
                            stored_email, email
                        ):
                            # A stored keychain item must never be installed for
                            # a different account, or its quota would be
                            # attributed to the wrong row.
                            inactive_results[email.lower()] = (
                                None,
                                SAVED_LOGIN_MISMATCH,
                            )
                            continue
                        effective = call_timeout()
                        if effective is None or effective < timeout_s:
                            for rest in inactive_saved[index:]:
                                inactive_results[rest.lower()] = (
                                    None,
                                    BUDGET_EXHAUSTED,
                                )
                            break
                        try:
                            _install_saved(blob)
                            try:
                                usage = gemini_usage.get_antigravity_usage(
                                    agy_path=agy_path,
                                    timeout_s=effective,
                                    runner=runner,
                                )
                            except gemini_usage.GeminiUsageError as e:
                                row_error = _safe_usage_error(e)
                            after = _read_live()
                            after_email = blob_email(after)
                            if after is not None and _same_email(
                                after_email, email
                            ):
                                if _usage_mismatch(usage, email):
                                    usage = None
                                    row_error = USAGE_MISMATCH
                                else:
                                    macos_keychain.set_password(
                                        STORE_SERVICE, email, after
                                    )
                            else:
                                # agy rewrote the live item (to the original
                                # live account or a third one) while we were
                                # reading this row. Keep that value, reject the
                                # quota, and stop starting further swaps.
                                if after_email is not None:
                                    restore_value = after
                                usage = None
                                row_error = LOGIN_CHANGED
                                external_change = True
                        except macos_keychain.KEYCHAIN_ERRORS:
                            usage = None
                            row_error = SAVED_LOGIN_UNREADABLE
                        inactive_results[email.lower()] = (usage, row_error)
                        if external_change:
                            for rest in inactive_saved[index + 1 :]:
                                inactive_results[rest.lower()] = (
                                    None,
                                    LOGIN_CHANGED,
                                )
                            break
                finally:
                    _end_swap(restore_value)

        rows: list[AccountRow] = []
        for email, is_saved in order:
            is_active = live_lower is not None and email.lower() == live_lower
            if is_active:
                rows.append(
                    AccountRow(
                        email=email,
                        active=True,
                        saved=is_saved,
                        usage=active_usage,
                        error=active_error,
                    )
                )
            else:
                usage, row_error = inactive_results.get(
                    email.lower(),
                    (None, SAVED_LOGIN_MISSING),
                )
                rows.append(
                    AccountRow(
                        email=email,
                        active=False,
                        saved=is_saved,
                        usage=usage,
                        error=row_error,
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
            macos_keychain.set_password(STORE_SERVICE, orig_email, original)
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
