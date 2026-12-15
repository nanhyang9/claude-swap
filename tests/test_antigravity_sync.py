# Orca 선택과 agy 통합 로그인 동기화 시험
"""Tests for `claude_swap.antigravity_sync` and `cswap antigravity sync`."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from claude_swap import antigravity_accounts as aa
from claude_swap import antigravity_sync as sync_mod
from claude_swap import gemini_usage as gu
from claude_swap.cli import main as cli_main
from claude_swap.exceptions import ClaudeSwitchError

ORCA = "/fake/Orca.app/Contents/Resources/bin/orca"
AGY = "/fake/agy"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Antigravity accounts use the macOS Keychain"
)


@pytest.fixture(autouse=True)
def _mac(monkeypatch):
    monkeypatch.setattr(aa, "supported", lambda: True)
    monkeypatch.setattr(gu, "find_agy", lambda *a, **k: Path(AGY))


def _blob(email: str, token: str = "tok", *, unified: bool = True) -> str:
    payload: dict[str, Any] = {
        "id_token_email": email,
        "token": {"access_token": token, "refresh_token": "r"},
    }
    if unified:
        payload["unified"] = True
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return aa.BLOB_PREFIX + encoded


def _legacy(email: str, token: str = "legacy") -> str:
    return _blob(email, token, unified=False)


def _seed(
    store: Any,
    live: str | None,
    saved: tuple[str, ...] = (),
    *,
    live_token: str = "live",
) -> None:
    if live is not None:
        store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, _blob(live, live_token))
        aa._session_flag().parent.mkdir(exist_ok=True)
        aa._session_flag().touch()
    for email in saved:
        store.set_password(aa.STORE_SERVICE, email, _blob(email, f"stored-{email}"))
    aa._save_accounts(
        [{"email": email, "addedAt": "2024-01-01T00:00:00+00:00"} for email in saved]
    )


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Env:
    """Fake Orca and agy commands backed by the in-memory Keychain."""

    def __init__(
        self,
        store: Any,
        accounts: list[tuple[str, str]],
        selected: str | None,
    ) -> None:
        self.store = store
        self.accounts = [{"id": ident, "email": email} for ident, email in accounts]
        self.selected = selected
        self.calls: list[list[str]] = []
        self.list_count = 0
        self.on_list: Callable[[Env, int], None] | None = None
        self.on_status: Callable[[Env], None] | None = None
        self.on_select: Callable[[Env], None] | None = None
        # None reports the login in the slot agy would really read.
        self.status_email: str | None = accounts[0][1] if accounts else ""
        self.status_rc = 0
        self.status_stdout: str | None = None
        self.status_stderr = ""
        self.select_rc = 0
        self.select_effect: str | None = None
        self.orca_stderr = ""

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "result": {
                "antigravity": {
                    "selectedAccountId": self.selected,
                    "accounts": list(self.accounts),
                }
            },
        }

    def run(self, argv: list[str], **kwargs: Any) -> _Proc:
        self.calls.append(list(argv))
        if argv[0] == ORCA:
            if argv[1:3] == ["account", "list"]:
                self.list_count += 1
                if self.on_list is not None:
                    self.on_list(self, self.list_count)
                return _Proc(
                    0,
                    json.dumps(self.snapshot()),
                    stderr=self.orca_stderr,
                )
            if argv[1:3] == ["account", "select"]:
                if self.on_select is not None:
                    self.on_select(self)
                account = argv[argv.index("--account") + 1]
                self.selected = (
                    self.select_effect if self.select_effect is not None else account
                )
                return _Proc(self.select_rc, json.dumps({"ok": self.select_rc == 0}))
        if argv[0] == AGY and argv[1:] == ["login", "--status"]:
            if self.on_status is not None:
                self.on_status(self)
            text = (
                self.status_stdout
                if self.status_stdout is not None
                else "Signed in as "
                f"{self.status_email or aa.blob_email(aa._read_live())} (Google OAuth)."
            )
            return _Proc(self.status_rc, text, self.status_stderr)
        raise AssertionError(f"unexpected command: {argv}")

    def of(self, prefix: list[str]) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == prefix]


def _sync(env: Env, account: str, email: str):
    return sync_mod.sync(account, email, orca_path=ORCA, runner=env.run)


def _assert_no_backups(store: Any) -> None:
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert store.get_password(aa.STORE_SERVICE, aa.UNIFIED_BACKUP) is None
    assert not aa._restore_path().exists()


# ---------------------------------------------------------------- happy paths


def test_switch_writes_only_unified_and_leaves_legacy(block_real_keychain):
    store = block_real_keychain
    _seed(
        store,
        "a@example.com",
        ("a@example.com", "b@example.com", "c@example.com"),
    )
    legacy = _legacy("a@example.com")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, legacy)
    c_before = store.get_password(aa.STORE_SERVICE, "c@example.com")
    env = Env(
        store,
        [
            ("id-a", "a@example.com"),
            ("id-b", "b@example.com"),
            ("id-c", "c@example.com"),
        ],
        "id-a",
    )
    env.status_email = "b@example.com"

    result = _sync(env, "id-b", "B@Example.com")

    assert result.agy_switched is True
    assert result.orca_changed is True
    assert result.to_json()["account"] == {
        "id": "id-b",
        "email": "b@example.com",
    }
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "b@example.com"
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == legacy
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") is not None
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") is not None
    assert store.get_password(aa.STORE_SERVICE, "c@example.com") == c_before
    assert env.selected == "id-b"
    assert env.of([ORCA, "account", "select"]) == [
        [
            ORCA,
            "account",
            "select",
            "--agent",
            "antigravity",
            "--account",
            "id-b",
            "--json",
        ]
    ]
    assert env.of([AGY, "login", "--status"])
    _assert_no_backups(store)


def test_already_active_uses_live_and_repairs_orca_selection(block_real_keychain):
    store = block_real_keychain
    _seed(store, "b@example.com", ("b@example.com",), live_token="fresh")
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "stale")
    )
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"

    result = _sync(env, "id-b", "b@example.com")

    assert result.agy_switched is False
    assert result.orca_changed is True
    assert env.selected == "id-b"
    # The live item is never rewritten from the older saved copy.
    assert aa._payload(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    )["token"]["access_token"] == "fresh"
    assert aa._payload(
        store.get_password(aa.STORE_SERVICE, "b@example.com")
    )["token"]["access_token"] == "fresh"
    _assert_no_backups(store)


def test_already_selected_orca_still_switches_agy(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-b",
    )
    env.status_email = "b@example.com"

    result = _sync(env, "id-b", "b@example.com")

    assert result.agy_switched is True
    assert result.orca_changed is False
    assert env.of([ORCA, "account", "select"]) == []
    assert env.of([AGY, "login", "--status"])
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "b@example.com"


def test_already_selected_still_runs_agy_status(block_real_keychain):
    store = block_real_keychain
    _seed(store, "b@example.com", ("b@example.com",))
    env = Env(
        store,
        [("id-b", "b@example.com")],
        "id-b",
    )
    env.status_email = "b@example.com"

    result = _sync(env, "id-b", "b@example.com")

    assert result.orca_changed is False
    assert env.of([AGY, "login", "--status"])
    assert env.of([ORCA, "account", "select"]) == []


def test_token_refresh_after_status_is_saved_not_overwritten(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"

    def refresh(state: Env) -> None:
        state.store.set_password(
            aa.AGY_SERVICE,
            aa.UNIFIED_ACCOUNT,
            _blob("b@example.com", "refreshed"),
        )

    env.on_status = refresh

    result = _sync(env, "id-b", "b@example.com")

    assert result.agy_switched is True
    assert aa._payload(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    )["token"]["access_token"] == "refreshed"
    assert aa._payload(
        store.get_password(aa.STORE_SERVICE, "b@example.com")
    )["token"]["access_token"] == "refreshed"


# ---------------------------------------------------------------- validation


def test_duplicate_orca_email_is_rejected_before_select(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [
            ("id-a", "a@example.com"),
            ("id-b", "B@example.com"),
            ("id-c", "b@example.com"),
        ],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.ORCA_ACCOUNT_AMBIGUOUS
    assert env.of([ORCA, "account", "select"]) == []


def test_duplicate_orca_id_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-a", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert str(exc.value) == sync_mod.ORCA_INVALID
    assert env.of([ORCA, "account", "select"]) == []


def test_blank_orca_id_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    env = Env(store, [("", "a@example.com")], "id-a")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert str(exc.value) == sync_mod.ORCA_INVALID


def test_duplicate_saved_email_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    aa._save_accounts(
        [
            {"email": "a@example.com", "addedAt": "2024-01-01T00:00:00+00:00"},
            {"email": "A@example.com", "addedAt": "2024-01-01T00:00:00+00:00"},
        ]
    )
    env = Env(store, [("id-a", "a@example.com")], "id-a")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert str(exc.value) == sync_mod.REGISTRY_INCONSISTENT


def test_expected_id_mismatch_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    env = Env(store, [("id-a", "a@example.com")], "id-a")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-other", "a@example.com")

    assert str(exc.value) == sync_mod.ORCA_ID_MISMATCH


def test_no_live_login_aborts_with_add_hint(block_real_keychain):
    store = block_real_keychain
    _seed(store, None, ("a@example.com",))
    env = Env(store, [("id-a", "a@example.com")], "id-a")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert "add" in str(exc.value)
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) is None


# ---------------------------------------------------------------- legacy slot


def _seed_legacy(store: Any, stale: str | None = "b@example.com") -> Env:
    """Orca moved agy to a's legacy login and left a unified item behind."""
    _seed(store, None, ("a@example.com", "b@example.com"))
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, _legacy("a@example.com"))
    if stale is not None:
        store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, _blob(stale, "stale"))
    env = Env(store, [("id-a", "a@example.com"), ("id-b", "b@example.com")], "id-a")
    env.status_email = None
    return env


@pytest.mark.parametrize("stale", ["b@example.com", None])
def test_switch_from_the_legacy_slot_turns_the_unified_session_on(
    block_real_keychain, stale
):
    store = block_real_keychain
    env = _seed_legacy(store, stale)
    saved_a = store.get_password(aa.STORE_SERVICE, "a@example.com")

    result = _sync(env, "id-b", "b@example.com")

    assert result.agy_switched is True
    assert env.selected == "id-b"
    assert aa._session_flag().exists()
    assert aa.blob_email(aa._read_live()) == "b@example.com"
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == _legacy("a@example.com")
    # A legacy login must not replace the copy that can be switched back to.
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") == saved_a


def test_orca_may_finish_the_switch_in_the_legacy_slot(block_real_keychain):
    store = block_real_keychain
    _seed(store, "b@example.com", ("a@example.com", "b@example.com"))
    saved_a = store.get_password(aa.STORE_SERVICE, "a@example.com")
    env = Env(store, [("id-a", "a@example.com"), ("id-b", "b@example.com")], "id-b")
    env.status_email = None

    def select(state: Env) -> None:
        state.store.set_password(
            aa.AGY_SERVICE, aa.AGY_ACCOUNT, _legacy("a@example.com")
        )
        aa._session_flag().unlink()

    env.on_select = select

    assert _sync(env, "id-a", "a@example.com").agy_switched is True
    assert aa.blob_email(aa._read_live()) == "a@example.com"
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") == saved_a


@pytest.mark.parametrize("stale", ["b@example.com", None])
def test_failed_switch_returns_to_the_legacy_slot(block_real_keychain, stale):
    store = block_real_keychain
    env = _seed_legacy(store, stale)
    unified = store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    env.status_rc = 1

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.AGY_STATUS_FAILED
    assert not aa._session_flag().exists()
    assert aa._read_live() == _legacy("a@example.com")
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) == unified


def test_rollback_keeps_a_slot_change_made_by_orca(block_real_keychain):
    store = block_real_keychain
    _seed(store, "b@example.com", ("a@example.com", "b@example.com"))
    env = Env(store, [("id-a", "a@example.com"), ("id-b", "b@example.com")], "id-b")
    env.status_email = None
    env.select_rc = 1

    def select(state: Env) -> None:
        state.store.set_password(
            aa.AGY_SERVICE, aa.AGY_ACCOUNT, _legacy("a@example.com")
        )
        aa._session_flag().unlink()

    env.on_select = select

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert str(exc.value) == sync_mod.EXTERNAL_CHANGE
    assert not aa._session_flag().exists()
    assert aa.blob_email(aa._read_live()) == "a@example.com"


def test_resync_of_the_active_legacy_account_writes_nothing(block_real_keychain):
    store = block_real_keychain
    env = _seed_legacy(store)
    unified = store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)

    result = _sync(env, "id-a", "a@example.com")

    assert (result.agy_switched, result.orca_changed) == (False, False)
    assert not aa._session_flag().exists()
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) == unified


def test_unsaved_leftover_unified_login_is_not_overwritten(block_real_keychain):
    store = block_real_keychain
    env = _seed_legacy(store, "c@example.com")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.LEFTOVER_NOT_SAVED
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "c@example.com"


def test_current_account_not_saved_aborts(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("b@example.com",))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.CURRENT_NOT_SAVED
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"


def test_target_account_not_saved_aborts(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.TARGET_NOT_SAVED
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"


def test_legacy_target_login_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _legacy("b@example.com")
    )
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.TARGET_INVALID
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"


def test_target_without_access_token_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    payload = json.dumps(
        {"id_token_email": "b@example.com", "unified": True, "token": {}}
    )
    store.set_password(aa.STORE_SERVICE, "b@example.com", payload)
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.TARGET_INVALID


def test_current_saved_copy_with_wrong_email_is_rejected(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    store.set_password(
        aa.STORE_SERVICE, "a@example.com", _blob("x@example.com")
    )
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.CURRENT_COPY_MISMATCH


# ---------------------------------------------------------------- lock / marker


def test_pending_marker_is_rejected_before_any_command(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    aa._write_marker("restore")
    env = Env(store, [("id-a", "a@example.com")], "id-a")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-a", "a@example.com")

    assert str(exc.value) == sync_mod.PENDING
    assert env.calls == []
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) is not None


def test_lock_contention_is_reported(block_real_keychain, monkeypatch):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    monkeypatch.setattr(aa.FileLock, "acquire", lambda self, timeout=None: False)
    env = Env(store, [("id-a", "a@example.com")], "id-a")

    with pytest.raises(ClaudeSwitchError, match="Another Antigravity account"):
        _sync(env, "id-a", "a@example.com")

    assert env.calls == []


# ---------------------------------------------------------------- failures


def test_status_failure_restores_the_original_live(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    legacy = _legacy("a@example.com")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, legacy)
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"
    env.status_rc = 1

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.AGY_STATUS_FAILED
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == legacy
    _assert_no_backups(store)


def test_external_refresh_during_status_is_not_rolled_back(
    block_real_keychain,
):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"

    def refresh_then_fail(state: Env) -> None:
        state.store.set_password(
            aa.AGY_SERVICE,
            aa.UNIFIED_ACCOUNT,
            _blob("b@example.com", "refreshed"),
        )
        state.status_rc = 1

    env.on_status = refresh_then_fail

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.EXTERNAL_CHANGE
    assert aa._payload(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    )["token"]["access_token"] == "refreshed"
    assert aa._payload(
        store.get_password(aa.STORE_SERVICE, "b@example.com")
    )["token"]["access_token"] == "refreshed"
    _assert_no_backups(store)


def test_external_switch_to_another_account_is_preserved(
    block_real_keychain,
):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"

    def switch_elsewhere(state: Env) -> None:
        state.store.set_password(
            aa.AGY_SERVICE,
            aa.UNIFIED_ACCOUNT,
            _blob("c@example.com", "external"),
        )

    env.on_status = switch_elsewhere

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.EXTERNAL_CHANGE
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "c@example.com"
    _assert_no_backups(store)


def test_external_change_before_swap_is_preserved(block_real_keychain, monkeypatch):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    saved = store.get_password(aa.STORE_SERVICE, "a@example.com")
    read = sync_mod._read_live
    reads = 0

    def change_before_backup():
        nonlocal reads
        reads += 1
        if reads == 2:
            store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT,
                               _blob("c@example.com", "external"))
        return read()

    monkeypatch.setattr(sync_mod, "_read_live", change_before_backup)
    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert store.get_password(aa.STORE_SERVICE, "a@example.com") == saved
    assert str(exc.value) == sync_mod.EXTERNAL_CHANGE
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "c@example.com"
    _assert_no_backups(store)


def test_orca_confirmation_mismatch_restores_original(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [
            ("id-a", "a@example.com"),
            ("id-b", "b@example.com"),
            ("id-c", "c@example.com"),
        ],
        "id-a",
    )
    env.status_email = "b@example.com"
    env.select_effect = "id-c"

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.ORCA_UNCONFIRMED
    assert env.of([ORCA, "account", "select"])
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"
    _assert_no_backups(store)


def test_orca_select_failure_restores_original(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"
    env.select_rc = 1

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.ORCA_UNCONFIRMED
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"
    _assert_no_backups(store)


def test_changed_orca_selection_is_not_blindly_resubmitted(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [
            ("id-a", "a@example.com"),
            ("id-b", "b@example.com"),
            ("id-c", "c@example.com"),
        ],
        "id-a",
    )
    env.status_email = "b@example.com"

    def change_selection(state: Env, count: int) -> None:
        if count == 2:
            state.selected = "id-c"

    env.on_list = change_selection

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.ORCA_CHANGED
    assert env.of([ORCA, "account", "select"]) == []
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"


def test_large_target_login_is_refused_before_the_unified_write(
    block_real_keychain,
):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    huge = _blob("b@example.com", "x" * 4000)
    store.set_password(aa.STORE_SERVICE, "b@example.com", huge)
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert str(exc.value) == sync_mod.TOO_LARGE
    assert aa.blob_email(
        store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    ) == "a@example.com"
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == huge
    _assert_no_backups(store)


def test_large_legacy_login_is_untouched(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    huge_legacy = _legacy("a@example.com", "y" * 4000)
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, huge_legacy)
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )

    env.status_email = "b@example.com"
    assert _sync(env, "id-b", "b@example.com").agy_switched
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == huge_legacy
    _assert_no_backups(store)


def test_command_stderr_and_secrets_never_reach_the_error(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com", "b@example.com"))
    env = Env(
        store,
        [("id-a", "a@example.com"), ("id-b", "b@example.com")],
        "id-a",
    )
    env.status_email = "b@example.com"
    env.status_rc = 1
    env.status_stderr = "SECRET-TOKEN and raw stderr"

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", "b@example.com")

    assert "SECRET" not in str(exc.value)
    assert "raw stderr" not in str(exc.value)


def test_orca_stderr_is_not_exposed(block_real_keychain):
    store = block_real_keychain
    _seed(store, "a@example.com", ("a@example.com",))
    env = Env(store, [("id-a", "a@example.com")], "id-a")
    env.orca_stderr = "ORCA-SECRET"

    # A non-zero list exit is simulated by replacing the runner's response.
    def failing(argv: list[str], **kwargs: Any) -> _Proc:
        return _Proc(1, "", "ORCA-SECRET")

    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        sync_mod.sync("id-a", "a@example.com", orca_path=ORCA, runner=failing)

    assert str(exc.value) == sync_mod.ORCA_FAILED
    assert "SECRET" not in str(exc.value)


# ---------------------------------------------------------------- CLI


def test_cli_sync_json_success(monkeypatch, capsys):
    result = sync_mod.SyncResult(
        account_id="id-b",
        email="b@example.com",
        orca_changed=True,
        agy_switched=True,
    )
    monkeypatch.setattr(sync_mod, "sync", lambda *a, **k: result)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cswap",
            "antigravity",
            "sync",
            "--account",
            "id-b",
            "--email",
            "b@example.com",
            "--json",
        ],
    )

    cli_main()

    out = json.loads(capsys.readouterr().out)
    assert out["account"] == {"id": "id-b", "email": "b@example.com"}
    assert out["orca"] == {"selected": True, "changed": True}
    assert out["agy"]["switched"] is True


def test_cli_sync_json_error_is_a_safe_envelope(monkeypatch, capsys):
    def fail(*args: Any, **kwargs: Any) -> None:
        raise sync_mod.AntigravitySyncError(sync_mod.PENDING)

    monkeypatch.setattr(sync_mod, "sync", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cswap",
            "antigravity",
            "sync",
            "--account",
            "id",
            "--email",
            "e@example.com",
            "--json",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        cli_main()

    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"]["message"] == sync_mod.PENDING


@pytest.mark.parametrize("failure", ["backup", "live", "after_write", "rollback"])
def test_keychain_write_failure_preserves_saved_logins(
    block_real_keychain, monkeypatch, failure
):
    store = block_real_keychain
    a, b = "a@example.com", "b@example.com"
    _seed(store, a, (a, b))
    env = Env(store, [("id-a", a), ("id-b", b)], "id-a")
    env.status_email = b
    env.status_rc = int(failure == "rollback")
    original = store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)
    target = store.get_password(aa.STORE_SERVICE, b)
    write = aa.macos_keychain.set_password

    def fail_once(service, account, value):
        if service == aa.STORE_SERVICE and failure == "backup":
            raise aa.macos_keychain.KeychainError("private-detail")
        if service == aa.AGY_SERVICE:
            if failure == "after_write" and value == target:
                write(service, account, value)
                raise aa.macos_keychain.KeychainError("private-detail")
            if failure == "live" or (failure == "rollback" and value == original):
                raise aa.macos_keychain.KeychainError("private-detail")
        write(service, account, value)

    monkeypatch.setattr(aa.macos_keychain, "set_password", fail_once)
    with pytest.raises(sync_mod.AntigravitySyncError) as exc:
        _sync(env, "id-b", b)
    assert "private-detail" not in str(exc.value)
    if failure == "rollback":
        assert str(exc.value) == sync_mod.RESTORE_FAILED
        assert store.get_password(aa.STORE_SERVICE, a) == original
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) == (
        target if failure == "rollback" else original
    )
    assert store.get_password(aa.STORE_SERVICE, b) == target
    assert env.selected == "id-a"
