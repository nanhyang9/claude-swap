# Orca 선택과 agy 통합 로그인을 한 잠금 안에서 함께 전환하는 동기화 모듈
"""Switch Orca's Antigravity selection and ``agy``'s unified login together.

``cswap antigravity sync --account ID --email EMAIL`` addresses the two
independent pieces of state a new Orca agent and a terminal ``agy`` session
read: Orca's own ``selectedAccountId`` and the shared ``gemini`` Keychain
login. They can disagree, so this command
verifies both, changes only what is needed, and re-verifies after every write.

Every operation runs under ``antigravity_accounts._lock`` and refuses to start
while a restore marker is pending. Only the unified Keychain item and the
session flag that makes ``agy`` read it are written; the legacy ``gemini`` /
``antigravity`` item is never changed here, though Orca may move ``agy`` back
to it when the selected account uses a legacy login. The lock serializes Claude Swap only. Keychain reads and writes are separate,
so we check for external changes before writing and before rollback.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from claude_swap import antigravity_accounts as aa
from claude_swap import gemini_usage, macos_keychain, spawn
from claude_swap.exceptions import ClaudeSwitchError

ORCA_PATH = "/Applications/Orca.app/Contents/Resources/bin/orca"

ORCA_LIST_TIMEOUT = 15.0
ORCA_SELECT_TIMEOUT = 30.0
AGY_STATUS_TIMEOUT = 10.0
LOCK_TIMEOUT = 2.0

# Fixed, non-secret messages. Raw stderr, Keychain details, blobs, tokens and
# email addresses never travel through an error message.
INVALID_REQUEST = "Provide the Orca account ID and email to sync."
NOT_MACOS = "Antigravity account sync is only supported on macOS."
PENDING = (
    "A previous Antigravity account restore is pending. "
    "Try again after it finishes."
)
KEYCHAIN_UNREADABLE = "The Antigravity login could not be read from the Keychain."
KEYCHAIN_WRITE_FAILED = "The Antigravity login could not be written to the Keychain."
TOO_LARGE = (
    "The Antigravity login is too large to store safely. Add the account again."
)
REGISTRY_INCONSISTENT = (
    "The saved Antigravity account list is inconsistent. "
    "Remove the duplicate account first."
)
LIVE_MISSING = (
    "Antigravity (`agy`) is not signed in. "
    "Sign in first, or add the account with `cswap antigravity add`."
)
CURRENT_NOT_SAVED = (
    "The current Antigravity account is not saved in Claude Swap. "
    "Add it with `cswap antigravity add` before switching."
)
CURRENT_COPY_MISMATCH = (
    "The saved Antigravity login for the current account is unusable or "
    "belongs to a different email. Add the account again."
)
LEFTOVER_NOT_SAVED = (
    "Another Antigravity login is on this Mac but not saved in Claude Swap. "
    "Select that account in Orca and add it with `cswap antigravity add` first."
)
TARGET_NOT_SAVED = (
    "The target Antigravity account is not saved in Claude Swap. "
    "Add it with `cswap antigravity add` first."
)
TARGET_INVALID = (
    "The saved Antigravity login for the target account is unusable. "
    "Add the account again."
)
ORCA_NOT_FOUND = "Orca was not found. Install Orca first."
ORCA_FAILED = "Orca did not respond. Try again."
ORCA_TIMED_OUT = "Orca did not respond in time. Try again."
ORCA_INVALID = "Orca returned an unexpected Antigravity account list."
ORCA_ACCOUNT_NOT_FOUND = "That Antigravity account is not available in Orca."
ORCA_ACCOUNT_AMBIGUOUS = (
    "More than one Orca account uses this email. Switch it in Orca instead."
)
ORCA_ID_MISMATCH = "Orca returned a different account ID than expected. Try again."
ORCA_CHANGED = (
    "Orca's Antigravity list changed during the switch, so it was not "
    "resubmitted. Antigravity may already be signed in to the target "
    "account; check Orca before retrying."
)
ORCA_UNCONFIRMED = (
    "Orca selection may have changed. Refresh and check both accounts before retrying."
)
AGY_NOT_FOUND = (
    "Antigravity CLI (`agy`) not found. Install Antigravity first."
)
AGY_STATUS_FAILED = (
    "Antigravity did not report the expected signed-in account. "
    "Sign in again with `agy login`."
)
LOGIN_CHANGED = "Antigravity changed its login during the switch. Try again."
EXTERNAL_CHANGE = (
    "Antigravity changed its login during the switch, so the newer value "
    "was kept. Check the active account before retrying."
)
RESTORE_FAILED = (
    "The previous Antigravity login could not be restored. "
    "Try again before reading or changing accounts."
)
SYNC_FAILED = "Antigravity account sync failed."

_SIGNED_IN_RE = re.compile(
    r"Signed in as\s+(\S+)\s+\(Google OAuth\)\.", re.IGNORECASE
)


class AntigravitySyncError(ClaudeSwitchError):
    """An Orca + agy account sync failed safely."""


@dataclass(frozen=True)
class SyncResult:
    """The verified outcome of one sync, safe to serialize."""

    account_id: str
    email: str
    orca_changed: bool
    agy_switched: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "account": {"id": self.account_id, "email": self.email},
            "orca": {"selected": True, "changed": self.orca_changed},
            "agy": {
                "email": self.email,
                "switched": self.agy_switched,
                "verified": True,
            },
        }


@dataclass(frozen=True)
class _OrcaAccount:
    id: str
    email: str | None


@dataclass(frozen=True)
class _OrcaSnapshot:
    selected: str | None
    accounts: list[_OrcaAccount]


Runner = Callable[..., Any]


# ---------------------------------------------------------------- safe helpers


def _same(left: str | None, right: str | None) -> bool:
    return (
        left is not None
        and right is not None
        and left.strip().lower() == right.strip().lower()
    )


def _login_email(blob: str | None) -> str | None:
    """Validate a login blob without exposing any of its fields."""
    token = aa._payload(blob).get("token")
    if not isinstance(token, dict):
        return None
    access = token.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    return aa.blob_email(blob)


def _unified_email(blob: str | None) -> str | None:
    return _login_email(blob) if aa._payload(blob).get("unified") is True else None


def _saved_key(saved: list[str], email: str) -> str | None:
    for candidate in saved:
        if _same(candidate, email):
            return candidate
    return None


def _read_registry() -> list[str]:
    saved = aa.load_accounts()
    seen: set[str] = set()
    for email in saved:
        if not isinstance(email, str) or not email.strip():
            raise AntigravitySyncError(REGISTRY_INCONSISTENT)
        lowered = email.strip().lower()
        if lowered in seen:
            raise AntigravitySyncError(REGISTRY_INCONSISTENT)
        seen.add(lowered)
    return saved


def _get(service: str, account: str) -> str | None:
    try:
        return macos_keychain.get_password(service, account)
    except macos_keychain.KEYCHAIN_ERRORS:
        raise AntigravitySyncError(KEYCHAIN_UNREADABLE) from None


def _ensure_stdin_fits(service: str, account: str, value: str) -> None:
    """Refuse a value that would make ``security -i`` fall back to argv.

    ``macos_keychain.set_password`` uses argv when the hex command overflows
    the stdin line buffer. The sync never wants a secret on a process
    command line, so check the exact command shape before writing.
    """
    hex_value = value.encode("utf-8").hex()
    command = (
        f"add-generic-password -U -a {macos_keychain._quote(account)} "
        f"-s {macos_keychain._quote(service)} -X {hex_value}\n"
    )
    if len(command.encode("utf-8")) > macos_keychain.SECURITY_STDIN_LINE_LIMIT:
        raise AntigravitySyncError(TOO_LARGE)


def _set(service: str, account: str, value: str) -> None:
    _ensure_stdin_fits(service, account, value)
    try:
        macos_keychain.set_password(service, account, value)
    except macos_keychain.KEYCHAIN_ERRORS:
        raise AntigravitySyncError(KEYCHAIN_WRITE_FAILED) from None


def _save_copy(key: str, blob: str) -> None:
    """Update a saved login; a legacy one never replaces a unified copy."""
    saved = _get(aa.STORE_SERVICE, key)
    if blob == saved or (_unified_email(saved) and not _unified_email(blob)):
        return
    _set(aa.STORE_SERVICE, key, blob)
    if _get(aa.STORE_SERVICE, key) != blob:
        raise AntigravitySyncError(KEYCHAIN_WRITE_FAILED)


def _read_live() -> str | None:
    """The login in the slot ``agy`` reads right now."""
    try:
        return aa._read_live()
    except aa.AntigravityAccountsError:
        return None
    except macos_keychain.KEYCHAIN_ERRORS:
        raise AntigravitySyncError(KEYCHAIN_UNREADABLE) from None


def _read_verified_live() -> tuple[str, str]:
    blob = _read_live()
    email = _login_email(blob)
    if blob is None or email is None:
        raise AntigravitySyncError(LIVE_MISSING)
    return blob, email


# ---------------------------------------------------------------- commands


def _run(
    argv: list[str],
    timeout: float,
    runner: Runner | None,
    *,
    failed: str,
    timed_out: str,
    env: dict[str, str] | None = None,
) -> Any:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if env is not None:
        kwargs["env"] = env
    run = runner if runner is not None else spawn.run
    try:
        return run(argv, **kwargs)
    except (subprocess.TimeoutExpired, TimeoutError):
        raise AntigravitySyncError(timed_out) from None
    except Exception:
        raise AntigravitySyncError(failed) from None


def _parse_list(stdout: Any) -> _OrcaSnapshot:
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        raise AntigravitySyncError(ORCA_INVALID) from None
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise AntigravitySyncError(ORCA_INVALID)
    result = data.get("result")
    antigravity = result.get("antigravity") if isinstance(result, dict) else None
    if not isinstance(antigravity, dict):
        raise AntigravitySyncError(ORCA_INVALID)
    raw_accounts = antigravity.get("accounts")
    if not isinstance(raw_accounts, list):
        raise AntigravitySyncError(ORCA_INVALID)

    accounts: list[_OrcaAccount] = []
    seen: set[str] = set()
    for item in raw_accounts:
        if not isinstance(item, dict):
            raise AntigravitySyncError(ORCA_INVALID)
        ident = item.get("id")
        if not isinstance(ident, str) or not ident or ident != ident.strip():
            raise AntigravitySyncError(ORCA_INVALID)
        if ident in seen:
            raise AntigravitySyncError(ORCA_INVALID)
        seen.add(ident)
        email = item.get("email")
        if email is not None and not isinstance(email, str):
            raise AntigravitySyncError(ORCA_INVALID)
        cleaned = email.strip() if isinstance(email, str) else None
        accounts.append(_OrcaAccount(ident, cleaned or None))

    selected = antigravity.get("selectedAccountId")
    if selected is not None and (
        not isinstance(selected, str)
        or not selected
        or selected != selected.strip()
    ):
        raise AntigravitySyncError(ORCA_INVALID)

    return _OrcaSnapshot(selected, accounts)


def _orca_list(orca_path: str, runner: Runner | None) -> _OrcaSnapshot:
    if runner is None and not os.access(orca_path, os.X_OK):
        raise AntigravitySyncError(ORCA_NOT_FOUND)
    proc = _run(
        [orca_path, "account", "list", "--json"],
        ORCA_LIST_TIMEOUT,
        runner,
        failed=ORCA_FAILED,
        timed_out=ORCA_TIMED_OUT,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise AntigravitySyncError(ORCA_FAILED)
    return _parse_list(getattr(proc, "stdout", "") or "")


def _matches(snapshot: _OrcaSnapshot, email: str) -> list[_OrcaAccount]:
    return [account for account in snapshot.accounts if _same(account.email, email)]


def _target(
    snapshot: _OrcaSnapshot, account_id: str, email: str
) -> _OrcaAccount:
    matches = _matches(snapshot, email)
    if not matches:
        raise AntigravitySyncError(ORCA_ACCOUNT_NOT_FOUND)
    if len(matches) != 1:
        raise AntigravitySyncError(ORCA_ACCOUNT_AMBIGUOUS)
    target = matches[0]
    if target.id != account_id:
        raise AntigravitySyncError(ORCA_ID_MISMATCH)
    return target


def _select(
    orca_path: str, target: _OrcaAccount, runner: Runner | None
) -> None:
    proc = _run(
        [
            orca_path,
            "account",
            "select",
            "--agent",
            "antigravity",
            "--account",
            target.id,
            "--json",
        ],
        ORCA_SELECT_TIMEOUT,
        runner,
        failed=ORCA_UNCONFIRMED,
        timed_out=ORCA_UNCONFIRMED,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise AntigravitySyncError(ORCA_UNCONFIRMED)


def _agy_status(
    email: str, agy_path: str | None, runner: Runner | None
) -> None:
    exe = gemini_usage.find_agy(agy_path)
    if exe is None:
        raise AntigravitySyncError(AGY_NOT_FOUND)
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    proc = _run(
        [str(exe), "login", "--status"],
        AGY_STATUS_TIMEOUT,
        runner,
        failed=AGY_STATUS_FAILED,
        timed_out=AGY_STATUS_FAILED,
        env=env,
    )
    if getattr(proc, "returncode", 1) != 0:
        raise AntigravitySyncError(AGY_STATUS_FAILED)
    text = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
    found = _SIGNED_IN_RE.findall(text)
    if not found or any(not _same(value, email) for value in found):
        raise AntigravitySyncError(AGY_STATUS_FAILED)


def _orca_finish(
    *,
    orca_path: str,
    runner: Runner | None,
    before: _OrcaSnapshot,
    target: _OrcaAccount,
    email: str,
) -> bool:
    """Reselect only when the fresh list is still the one we expected."""
    after = _orca_list(orca_path, runner)
    matches = _matches(after, email)
    if len(matches) != 1 or matches[0].id != target.id:
        raise AntigravitySyncError(ORCA_CHANGED)
    if after.selected == target.id:
        return False
    if after.selected != before.selected:
        # Someone else changed Orca; never blindly resubmit the selection.
        raise AntigravitySyncError(ORCA_CHANGED)

    if not _same(_login_email(_read_live()), email):
        raise AntigravitySyncError(LOGIN_CHANGED)
    _select(orca_path, target, runner)
    try:
        confirmed = _orca_list(orca_path, runner)
    except AntigravitySyncError:
        raise AntigravitySyncError(ORCA_UNCONFIRMED) from None
    matches = _matches(confirmed, email)
    if (
        len(matches) != 1
        or matches[0].id != target.id
        or confirmed.selected != target.id
    ):
        raise AntigravitySyncError(ORCA_UNCONFIRMED)
    return True


# ---------------------------------------------------------------- swap recovery


def _rollback(
    original: str, unified: str | None, session: bool, written: str, target_key: str
) -> None:
    """Never restore across an observed external change or token rotation.

    ``unified`` and ``session`` are the unified item and flag before the switch.
    """
    try:
        current = _get(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
        if current == unified and _read_live() == original:
            return
        # A flag that vanished after the switch means Orca moved agy itself.
        if current == written and (aa._session_flag().exists() or not session):
            aa._set_session_flag(session)
            if unified is None:
                macos_keychain.delete_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
            else:
                _set(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, unified)
            if _read_live() == original:
                return
        elif current != written and _same(_unified_email(current), target_key):
            _set(aa.STORE_SERVICE, target_key, current)
    except (AntigravitySyncError, *macos_keychain.KEYCHAIN_ERRORS):
        raise AntigravitySyncError(RESTORE_FAILED) from None
    raise AntigravitySyncError(EXTERNAL_CHANGE)


def _sync_locked(
    account_id: str, email: str, *, orca_path: str, agy_path: str | None,
    runner: Runner | None,
) -> SyncResult:
    with aa._lock(LOCK_TIMEOUT):
        if aa._restore_path().exists():
            raise AntigravitySyncError(PENDING)
        before = _orca_list(orca_path, runner)
        target = _target(before, account_id, email)
        email = target.email or email
        saved = _read_registry()
        original, live_email = _read_verified_live()
        target_key = _saved_key(saved, email)
        target_blob = _get(aa.STORE_SERVICE, target_key) if target_key else None
        switching = not _same(live_email, email)
        usable = _unified_email if switching else _login_email
        if target_key and not _same(usable(target_blob), email):
            raise AntigravitySyncError(TARGET_INVALID)

        unified = _get(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
        session = aa._session_flag().exists()
        if switching:
            current_key = _saved_key(saved, live_email)
            if not current_key:
                raise AntigravitySyncError(CURRENT_NOT_SAVED)
            current_copy = _get(aa.STORE_SERVICE, current_key)
            if not _same(aa.blob_email(current_copy), live_email):
                raise AntigravitySyncError(CURRENT_COPY_MISMATCH)
            if not target_key or not target_blob:
                raise AntigravitySyncError(TARGET_NOT_SAVED)
            if unified is not None:
                if not _saved_key(saved, aa.blob_email(unified) or ""):
                    raise AntigravitySyncError(LEFTOVER_NOT_SAVED)
                _ensure_stdin_fits(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, unified)
            _ensure_stdin_fits(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, target_blob)
            if _read_live() != original:
                raise AntigravitySyncError(EXTERNAL_CHANGE)
            # This is a permanent switch. A temporary login recovery marker
            # could later restore a stale token over a newer external login.
            _save_copy(current_key, original)
            if _get(aa.STORE_SERVICE, target_key) != target_blob or _read_live() != original:
                raise AntigravitySyncError(EXTERNAL_CHANGE)

        try:
            if switching:
                _set(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, target_blob)
                aa._set_session_flag(True)
            if not _same(_login_email(_read_live()), email):
                raise AntigravitySyncError(LOGIN_CHANGED)
            _agy_status(email, agy_path, runner)
            if not _same(_login_email(_read_live()), email):
                raise AntigravitySyncError(LOGIN_CHANGED)
            changed = _orca_finish(
                orca_path=orca_path, runner=runner, before=before, target=target, email=email
            )
            final, final_email = _read_verified_live()
            if not _same(final_email, email):
                raise AntigravitySyncError(LOGIN_CHANGED)
            if target_key:
                _save_copy(target_key, final)
            return SyncResult(target.id, email, changed, switching)
        except (Exception, KeyboardInterrupt):
            if switching and target_key and target_blob:
                _rollback(original, unified, session, target_blob, target_key)
            raise


def sync(
    account_id: str,
    email: str,
    *,
    orca_path: str = ORCA_PATH,
    agy_path: str | None = None,
    runner: Runner | None = None,
) -> SyncResult:
    """Switch Orca's Antigravity selection and the unified agy login."""
    account_id = account_id.strip() if isinstance(account_id, str) else ""
    email = email.strip() if isinstance(email, str) else ""
    if not account_id or not email:
        raise AntigravitySyncError(INVALID_REQUEST)
    if not aa.supported():
        raise AntigravitySyncError(NOT_MACOS)
    try:
        return _sync_locked(
            account_id,
            email,
            orca_path=orca_path,
            agy_path=agy_path,
            runner=runner,
        )
    except ClaudeSwitchError:
        raise
    except macos_keychain.KEYCHAIN_ERRORS:
        raise AntigravitySyncError(KEYCHAIN_WRITE_FAILED) from None
    except Exception:
        raise AntigravitySyncError(SYNC_FAILED) from None
