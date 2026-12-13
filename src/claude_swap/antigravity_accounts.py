# Antigravity(agy) 계정 여러 개의 로그인을 보관하고 사용량을 읽는 모듈
"""Save and read multiple Antigravity (``agy``) account logins.

Antigravity keeps only one sign-in in the macOS Keychain (service ``gemini``,
account ``antigravity``). This module keeps a copy of each saved account's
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

STORE_SERVICE = "claude-swap-antigravity"
RESTORE_ACCOUNT = "__restore__"

BLOB_PREFIX = "go-keyring-base64:"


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


def blob_email(blob: str | None) -> str | None:
    """Return the account email embedded in an ``agy`` login blob.

    Accepts both the raw JSON string and the ``go-keyring-base64:`` prefixed,
    base64-encoded form. Any parse failure returns ``None``.
    """
    if not blob:
        return None
    text = blob
    try:
        if text.startswith(BLOB_PREFIX):
            encoded = text[len(BLOB_PREFIX) :]
            encoded += "=" * (-len(encoded) % 4)
            text = base64.b64decode(encoded).decode("utf-8")
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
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
    return macos_keychain.get_password(AGY_SERVICE, AGY_ACCOUNT)


def _write_live(blob: str) -> None:
    macos_keychain.set_password(AGY_SERVICE, AGY_ACCOUNT, blob)


def _delete_live() -> None:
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


def _write_marker(mode: str) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_text(_restore_path(), json.dumps({"mode": mode}) + "\n")


def recover_pending_swap() -> bool:
    """Finish a swap a previous run was interrupted in the middle of.

    Assumes the caller holds the account lock. Returns ``True`` when a marker
    was present and handled.
    """
    marker = _restore_path()
    if not marker.exists():
        return False
    mode: str | None = None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        raw_mode = data.get("mode")
        if raw_mode in ("restore", "delete"):
            mode = raw_mode
    if mode == "restore":
        blob = macos_keychain.get_password(STORE_SERVICE, RESTORE_ACCOUNT)
        if blob is not None:
            _write_live(blob)
    elif mode == "delete":
        _delete_live()
    macos_keychain.delete_password(STORE_SERVICE, RESTORE_ACCOUNT)
    marker.unlink(missing_ok=True)
    return True


def _begin_swap(live: str | None) -> None:
    """Back up the live login (or note that there was none) before swapping."""
    if live is not None:
        macos_keychain.set_password(STORE_SERVICE, RESTORE_ACCOUNT, live)
        mode = "restore"
    else:
        mode = "delete"
    # The marker must not claim a backup that was never written.
    _write_marker(mode)


def _end_swap(live: str | None) -> None:
    """Put the original live login back and clear the swap state."""
    if live is not None:
        _write_live(live)
    else:
        _delete_live()
    macos_keychain.delete_password(STORE_SERVICE, RESTORE_ACCOUNT)
    _restore_path().unlink(missing_ok=True)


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
            f"No saved Antigravity account {email}."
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
    if agy_path:
        usage = gemini_usage.get_gemini_usage(agy_path=agy_path)
    else:
        usage = gemini_usage.get_gemini_usage()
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
) -> list[AccountRow]:
    """Return one :class:`AccountRow` per saved account plus the live one."""
    if not supported() or (
        runner is None and gemini_usage.find_agy(agy_path) is None
    ):
        return _single_account_usage(agy_path=agy_path)

    with _lock(lock_timeout):
        recover_pending_swap()
        live = _read_live()
        live_email = blob_email(live)
        saved = load_accounts()
        saved_lower = {email.lower() for email in saved}
        live_lower = live_email.lower() if live_email is not None else None

        if not saved and live is None:
            # Surface agy's own "not signed in" message rather than an empty list.
            gemini_usage.get_antigravity_usage(
                agy_path=agy_path, timeout_s=timeout_s, runner=runner
            )
            return []

        order: list[tuple[str, bool]] = []
        if live_email is not None and live_lower not in saved_lower:
            order.append((live_email, False))
        order.extend((email, True) for email in saved)

        active_usage: gemini_usage.GeminiUsage | None = None
        active_error: str | None = None
        if live_email is not None:
            try:
                active_usage = gemini_usage.get_antigravity_usage(
                    agy_path=agy_path, timeout_s=timeout_s, runner=runner
                )
            except gemini_usage.GeminiUsageError as e:
                active_error = str(e)
            after = _read_live()
            after_email = blob_email(after)
            if (
                after is not None
                and after_email is not None
                and after_email.lower() == live_lower
                and live_lower in saved_lower
            ):
                macos_keychain.set_password(
                    STORE_SERVICE, _stored_email(saved, live_email), after
                )

        inactive_saved = [
            email
            for email in saved
            if live_lower is None or email.lower() != live_lower
        ]
        inactive_results: dict[str, tuple[gemini_usage.GeminiUsage | None, str | None]] = {}
        if inactive_saved:
            restore_value = live
            _begin_swap(live)
            try:
                for email in inactive_saved:
                    usage: gemini_usage.GeminiUsage | None = None
                    row_error: str | None = None
                    try:
                        blob = macos_keychain.get_password(STORE_SERVICE, email)
                    except macos_keychain.KEYCHAIN_ERRORS as e:
                        blob = None
                        row_error = str(e)
                    if blob is None:
                        if row_error is None:
                            row_error = (
                                "The saved Antigravity login is missing. "
                                "Add the account again."
                            )
                        inactive_results[email.lower()] = (None, row_error)
                        continue
                    try:
                        _write_live(blob)
                        try:
                            usage = gemini_usage.get_antigravity_usage(
                                agy_path=agy_path,
                                timeout_s=timeout_s,
                                runner=runner,
                            )
                        except gemini_usage.GeminiUsageError as e:
                            row_error = str(e)
                        after = _read_live()
                        after_email = blob_email(after)
                        if (
                            after is not None
                            and after_email is not None
                            and after_email.lower() == email.lower()
                        ):
                            macos_keychain.set_password(STORE_SERVICE, email, after)
                        elif (
                            after is not None
                            and after_email is not None
                            and live_lower is not None
                            and after_email.lower() == live_lower
                        ):
                            # agy rewrote the live account's token while we were
                            # reading this one; the quota we just read belongs to
                            # neither the saved row nor the live one reliably.
                            restore_value = after
                            usage = None
                            row_error = (
                                "Antigravity changed its login while this account "
                                "was being read. Refresh to try again."
                            )
                    except macos_keychain.KEYCHAIN_ERRORS as e:
                        usage = None
                        row_error = str(e)
                    inactive_results[email.lower()] = (usage, row_error)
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
                    (
                        None,
                        "The saved Antigravity login is missing. Add the account again.",
                    ),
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
            out(f"Saved the current Antigravity login ({orig_email}).")

        _begin_swap(original)
        _delete_live()
        restored = False
        try:
            out("Opening the Antigravity sign-in page in your browser...")
            rc = run_interactive([str(exe), "login"])
            new = _read_live()
            new_email = blob_email(new)
            if rc != 0 or new_email is None:
                _end_swap(original)
                restored = True
                raise AntigravityAccountsError(
                    "Antigravity sign-in did not finish, so nothing was added."
                )
            assert new is not None  # guaranteed by new_email
            macos_keychain.set_password(STORE_SERVICE, new_email, new)
            created = _add_to_registry(new_email)
            if original is not None and (
                orig_email is None or orig_email.lower() != new_email.lower()
            ):
                _end_swap(original)
                restored = True
                out(f"Antigravity stays signed in to {orig_email or 'the previous login'}.")
            else:
                macos_keychain.delete_password(STORE_SERVICE, RESTORE_ACCOUNT)
                _restore_path().unlink(missing_ok=True)
                restored = True
            return new_email, created
        except BaseException:
            if not restored:
                _end_swap(original)
            raise
