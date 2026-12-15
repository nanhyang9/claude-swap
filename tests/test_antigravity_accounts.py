# Antigravity 여러 계정 보관·사용량 읽기 시험
"""Tests for `claude_swap.antigravity_accounts` and `cswap antigravity ...`."""

from __future__ import annotations

import base64
import json
import sys
import time
import types
from pathlib import Path
from typing import Any, Callable

import pytest

from claude_swap import antigravity_accounts as aa
from claude_swap import gemini_usage as gu
from claude_swap.cli import main as cli_main

_FRACTIONS = {
    "a@example.com": 0.75,
    "b@example.com": 0.5,
    "c@example.com": 0.25,
}

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Antigravity accounts use the macOS Keychain"
)


@pytest.fixture(autouse=True)
def _mac_antigravity(monkeypatch):
    """Every test pretends to be macOS with an `agy` at a harmless fake path."""
    monkeypatch.setattr(aa, "supported", lambda: True)
    monkeypatch.setattr(gu, "find_agy", lambda *a, **k: Path("/fake/agy"))


def _blob(email: str, token: str = "t") -> str:
    payload = {
        "token": {"refresh_token": token},
        "auth_method": "consumer",
        "id_token_email": email,
    }
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return aa.BLOB_PREFIX + encoded


def _agy_payload(email: str | None, frac: float = 0.75) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "email": email,
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": frac,
                                "reset_time": "2026-12-08T03:00:00Z",
                            }
                        ],
                    }
                ],
            },
        },
    }


def _usage_for(email: str | None, frac: float = 0.75) -> gu.GeminiUsage:
    return gu.parse_antigravity_usage(_agy_payload(email, frac))


def _seed_accounts(*emails: str) -> None:
    aa._save_accounts(
        [{"email": email, "addedAt": "2024-01-01T00:00:00+00:00"} for email in emails]
    )


def _isolation_blob(email: str, token: str = "t", *, access: str = "access") -> str:
    payload = {
        "token": {"refresh_token": token, "access_token": access},
        "auth_method": "consumer",
        "id_token_email": email,
        "unified": True,
    }
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return aa.BLOB_PREFIX + encoded


def _install_isolation(monkeypatch, handler):
    """Replace the isolation module so no real Keychain/HOME/process is used."""
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("claude_swap.antigravity_isolation")

    def fetch(
        email: str, blob: str, *, agy_path: Any = None, timeout_s: float = 20.0
    ):
        calls.append(
            {
                "email": email,
                "blob": blob,
                "agy_path": agy_path,
                "timeout_s": timeout_s,
            }
        )
        return handler(email, blob, timeout_s)

    module.fetch = fetch
    monkeypatch.setitem(sys.modules, "claude_swap.antigravity_isolation", module)
    return calls


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeAgy:
    """A runner that answers from the live Keychain value at call time."""

    def __init__(
        self,
        store: Any,
        *,
        on_call: Callable[[str | None, Any], None] | None = None,
    ) -> None:
        self.store = store
        self.on_call = on_call
        self.calls: list[str | None] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> _Proc:
        live = self.store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT)
        email = aa.blob_email(live)
        self.calls.append(email)
        if self.on_call is not None:
            self.on_call(email, self.store)
        frac = _FRACTIONS.get(email or "", 1.0)
        return _Proc(stdout=json.dumps(_agy_payload(email, frac)))


# ---------------------------------------------------------------- blob_email


def test_blob_email_prefixed_plain_and_broken_values():
    assert aa.blob_email(_blob("a@example.com")) == "a@example.com"
    assert aa.blob_email(json.dumps({"id_token_email": "b@example.com"})) == "b@example.com"
    assert (
        aa.blob_email(json.dumps({"id_token_email": "  c@example.com  "}))
        == "c@example.com"
    )
    assert aa.blob_email(None) is None
    assert aa.blob_email("") is None
    assert aa.blob_email("not json") is None
    assert aa.blob_email(aa.BLOB_PREFIX + "!!!not base64!!!") is None
    assert aa.blob_email(json.dumps({"id_token_email": "   "})) is None
    assert aa.blob_email(json.dumps(["not", "a", "dict"])) is None


# ---------------------------------------------------------------- add / remove


def test_add_current_saves_live_login_and_registry(block_real_keychain):
    store = block_real_keychain
    live = _blob("a@example.com", "tok-a")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, live)

    email, created = aa.add_current()

    assert (email, created) == ("a@example.com", True)
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") == live
    assert aa.load_accounts() == ["a@example.com"]

    email, created = aa.add_current()
    assert (email, created) == ("a@example.com", False)
    assert aa.load_accounts() == ["a@example.com"]

    store.delete_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT)
    with pytest.raises(aa.AntigravityAccountsError, match="not signed in"):
        aa.add_current()


def test_remove_forgets_saved_login_but_leaves_live(block_real_keychain):
    store = block_real_keychain
    live = _blob("a@example.com", "live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, live)
    store.set_password(aa.STORE_SERVICE, "a@example.com", live)
    _seed_accounts("a@example.com")
    aa._write_cached_usage("a@example.com", _usage_for("a@example.com"))

    assert aa.remove("a@example.com") == "a@example.com"
    assert aa.load_accounts() == []
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") is None
    assert aa._cached_usage("a@example.com") is None
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == live

    with pytest.raises(aa.AntigravityAccountsError, match="No saved Antigravity account"):
        aa.remove("missing@example.com")


# ---------------------------------------------------------------- list_usage


def test_list_usage_reads_active_and_saved_accounts(block_real_keychain):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage(
        "b@example.com", _usage_for("b@example.com", _FRACTIONS["b@example.com"])
    )
    runner = FakeAgy(store)

    rows = aa.list_usage(runner=runner)

    assert [row.email for row in rows] == ["a@example.com", "b@example.com"]
    assert rows[0].active is True and rows[0].saved is True
    assert rows[1].active is False and rows[1].saved is True
    assert rows[0].usage is not None
    assert rows[0].usage.email == "a@example.com"
    assert rows[1].usage is not None
    assert rows[1].usage.email == "b@example.com"
    assert rows[0].usage.buckets[0].remaining_fraction == _FRACTIONS["a@example.com"]
    assert rows[1].usage.buckets[0].remaining_fraction == _FRACTIONS["b@example.com"]

    # Only the active account was queried; the inactive row came from cache.
    assert runner.calls == ["a@example.com"]
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_list_usage_serves_inactive_from_cache_without_touching_saved_login(
    block_real_keychain,
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    saved_b = _blob("b@example.com", "b-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", saved_b)
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com", 0.5))

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[1].error is None
    assert rows[1].usage is not None
    assert rows[1].usage.buckets[0].remaining_fraction == 0.5
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == saved_b
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert not aa._restore_path().exists()


def test_list_usage_invalidates_active_marker_when_live_login_changes(
    block_real_keychain,
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    switched_b = _blob("b@example.com", "b-live")

    def on_call(email: str | None, st: Any) -> None:
        if email == "a@example.com":
            st.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, switched_b)

    rows = aa.list_usage(runner=FakeAgy(store, on_call=on_call))

    a_row, b_row = rows
    assert a_row.email == "a@example.com"
    assert a_row.active is False
    assert b_row.email == "b@example.com"
    assert b_row.active is True
    assert b_row.usage is None
    assert b_row.error == aa.LOGIN_CHANGED
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == switched_b
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_list_usage_propagates_unexpected_error_without_keychain_writes(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")

    def fake_usage(*, agy_path=None, timeout_s=20.0, runner=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(gu, "get_antigravity_usage", fake_usage)

    with pytest.raises(RuntimeError, match="boom"):
        aa.list_usage(runner=lambda *args, **kwargs: None)

    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_list_usage_prepends_live_account_not_in_registry(block_real_keychain):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("c@example.com", "c-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "a@example.com", _blob("a@example.com", "a-old")
    )
    _seed_accounts("a@example.com")
    aa._write_cached_usage("a@example.com", _usage_for("a@example.com", 0.75))

    rows = aa.list_usage(runner=FakeAgy(store))

    assert [row.email for row in rows] == ["c@example.com", "a@example.com"]
    assert rows[0].active is True and rows[0].saved is False
    assert rows[0].usage is not None and rows[0].usage.email == "c@example.com"
    assert rows[1].active is False and rows[1].saved is True
    assert rows[1].usage is not None and rows[1].usage.email == "a@example.com"


def test_inactive_account_without_cache_reports_fixed_error(block_real_keychain):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[1].usage is None
    assert rows[1].error == aa.INACTIVE_USAGE_UNAVAILABLE


def test_inactive_cache_older_than_max_age_is_not_served(block_real_keychain):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")

    stale = gu.parse_antigravity_usage(
        _agy_payload("b@example.com", 0.5),
        now=time.time() - aa.USAGE_CACHE_MAX_AGE_S - 1.0,
    )
    aa._write_cached_usage("b@example.com", stale)

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[1].usage is None
    assert rows[1].error == aa.INACTIVE_USAGE_UNAVAILABLE


def test_inactive_cache_for_another_account_is_not_served(block_real_keychain):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    aa._save_usage_cache(
        {
            "b@example.com": {
                "email": "c@example.com",
                "usage": _usage_for("c@example.com", 0.25).to_json(),
            }
        }
    )

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[1].usage is None
    assert rows[1].error == aa.INACTIVE_USAGE_UNAVAILABLE


@pytest.mark.parametrize("raw", ["{not json", '{"accounts":{"b@example.com":{"email":1}}}'])
def test_corrupt_cache_is_harmless(block_real_keychain, raw):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    aa.state_dir().mkdir(parents=True, exist_ok=True)
    aa._usage_cache_path().write_text(raw, encoding="utf-8")

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[0].usage is not None
    assert rows[1].usage is None
    assert rows[1].error == aa.INACTIVE_USAGE_UNAVAILABLE


def test_cache_write_failure_does_not_break_the_active_read(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    _seed_accounts("a@example.com")

    def deny(_entries):
        raise OSError("denied")

    monkeypatch.setattr(aa, "_save_usage_cache", deny)

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[0].usage is not None
    assert rows[0].error is None
    assert not aa._usage_cache_path().exists()


def test_three_accounts_keep_their_own_cached_rows(block_real_keychain):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    for email in ("b@example.com", "c@example.com"):
        store.set_password(aa.STORE_SERVICE, email, _blob(email, f"{email}-old"))
    _seed_accounts("a@example.com", "b@example.com", "c@example.com")
    runner = FakeAgy(store)

    first = aa.list_usage(runner=runner)
    assert [
        row.usage.buckets[0].remaining_fraction if row.usage else None
        for row in first
    ] == [_FRACTIONS["a@example.com"], None, None]

    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("b@example.com", "b-live")
    )
    second = aa.list_usage(runner=runner)

    assert [row.email for row in second] == [
        "a@example.com",
        "b@example.com",
        "c@example.com",
    ]
    assert [row.active for row in second] == [False, True, False]
    assert [
        row.usage.buckets[0].remaining_fraction if row.usage else None
        for row in second
    ] == [_FRACTIONS["a@example.com"], _FRACTIONS["b@example.com"], None]
    assert runner.calls == ["a@example.com", "b@example.com"]
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == _blob(
        "b@example.com", "b-live"
    )


def test_usage_cache_is_private_and_has_no_login_secrets(block_real_keychain):
    store = block_real_keychain
    _seed_accounts("a@example.com")
    live = _blob("a@example.com", "super-secret-refresh-token")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, live)

    rows = aa.list_usage(runner=FakeAgy(store))

    assert rows[0].usage is not None
    path = aa._usage_cache_path()
    text = path.read_text(encoding="utf-8")
    assert "super-secret-refresh-token" not in text
    assert "refresh_token" not in text
    assert aa.BLOB_PREFIX not in text
    assert live not in text
    assert path.stat().st_mode & 0o777 == 0o600


def test_repeated_active_refreshes_never_write_the_shared_login(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-0")
    )
    _seed_accounts("a@example.com")
    writes: list[tuple[str, str]] = []
    real_set_password = aa.macos_keychain.set_password

    def record(service: str, account: str, password: str) -> None:
        writes.append((service, account))
        real_set_password(service, account, password)

    monkeypatch.setattr(aa.macos_keychain, "set_password", record)
    calls = [0]

    def refresh(email: str | None, st: Any) -> None:
        calls[0] += 1
        st.set_password(
            aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", f"a-{calls[0]}")
        )

    runner = FakeAgy(store, on_call=refresh)
    for _ in range(120):
        rows = aa.list_usage(runner=runner)

    assert rows[0].usage is not None
    assert writes == [(aa.STORE_SERVICE, "a@example.com")] * 120
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == _blob(
        "a@example.com", "a-120"
    )
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


# ---------------------------------------------------------------- inactive isolation fetch


def test_inactive_isolation_fetch_returns_fresh_usage_and_updates_cache(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-live")
    saved_b = _isolation_blob("b@example.com", "b-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", saved_b)
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com", 0.1))

    fresh = _usage_for("b@example.com", 0.6)
    calls = _install_isolation(monkeypatch, lambda email, blob, timeout_s: fresh)

    rows = aa.list_usage(runner=FakeAgy(store))

    b_row = rows[1]
    assert b_row.email == "b@example.com"
    assert b_row.active is False
    assert b_row.cached is False
    assert b_row.error is None
    assert b_row.usage is not None
    assert b_row.usage.buckets[0].remaining_fraction == 0.6
    assert b_row.to_json()["cached"] is False
    assert rows[0].cached is False
    assert len(calls) == 1
    assert calls[0]["email"] == "b@example.com"
    assert calls[0]["blob"] == saved_b
    assert calls[0]["agy_path"] is None
    cached = aa._cached_usage("b@example.com")
    assert cached is not None
    assert cached.buckets[0].remaining_fraction == 0.6
    # The isolated read never rewrites the saved or shared login.
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == saved_b
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert not aa._restore_path().exists()


def test_inactive_isolation_failure_falls_back_to_six_hour_cache(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    saved_b = _isolation_blob("b@example.com")
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(aa.STORE_SERVICE, "b@example.com", saved_b)
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com", 0.4))
    secret = "raw stderr: token=abc"

    def fail(email, blob, timeout_s):
        raise gu.GeminiUsageError(secret)

    _install_isolation(monkeypatch, fail)

    rows = aa.list_usage(runner=FakeAgy(store))

    b_row = rows[1]
    assert b_row.cached is True
    assert b_row.to_json()["cached"] is True
    assert b_row.usage is not None
    assert b_row.usage.buckets[0].remaining_fraction == 0.4
    assert b_row.error == aa.USAGE_UNREADABLE
    assert secret not in json.dumps(b_row.to_json())
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == saved_b


def test_inactive_isolation_failure_without_cache_reports_safe_error(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _isolation_blob("b@example.com")
    )
    _seed_accounts("a@example.com", "b@example.com")
    secret = "timed out after 20s: token=abc"

    def fail(email, blob, timeout_s):
        raise gu.GeminiUsageError(secret)

    _install_isolation(monkeypatch, fail)

    rows = aa.list_usage(runner=FakeAgy(store))

    b_row = rows[1]
    assert b_row.cached is False
    assert b_row.usage is None
    assert b_row.error == aa.USAGE_TIMED_OUT
    assert secret not in json.dumps(b_row.to_json())


def test_inactive_isolation_rejects_usage_for_a_different_account(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _isolation_blob("b@example.com")
    )
    _seed_accounts("a@example.com", "b@example.com")
    _install_isolation(
        monkeypatch, lambda email, blob, timeout_s: _usage_for("c@example.com", 0.9)
    )

    rows = aa.list_usage(runner=FakeAgy(store))

    b_row = rows[1]
    assert b_row.cached is False
    assert b_row.usage is None
    assert b_row.error == aa.USAGE_MISMATCH


def test_inactive_login_without_access_token_skips_isolation_fetch(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    store.set_password(
        aa.STORE_SERVICE,
        "b@example.com",
        json.dumps({"id_token_email": "b@example.com", "unified": True}),
    )
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com", 0.5))
    calls = _install_isolation(
        monkeypatch,
        lambda email, blob, timeout_s: (_ for _ in ()).throw(AssertionError("called")),
    )

    rows = aa.list_usage(runner=FakeAgy(store))

    assert calls == []
    b_row = rows[1]
    assert b_row.cached is True
    assert b_row.error is None
    assert b_row.usage is not None
    assert b_row.usage.buckets[0].remaining_fraction == 0.5


# ---------------------------------------------------------------- crash recovery


def test_recover_pending_swap_restore_and_delete(block_real_keychain):
    store = block_real_keychain
    restored = _blob("a@example.com", "restored")
    store.set_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT, restored)
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("b@example.com", "live")
    )
    aa._write_marker("restore")

    email, created = aa.add_current()

    assert (email, created) == ("a@example.com", True)
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == restored
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()

    # mode=delete means there was no live login to put back.
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("c@example.com", "live")
    )
    aa._write_marker("delete")

    with pytest.raises(aa.AntigravityAccountsError, match="not signed in"):
        aa.add_current()

    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) is None
    assert not aa._restore_path().exists()


# ---------------------------------------------------------------- login


def test_login_saves_new_account_and_keeps_original_live(block_real_keychain):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    new_c = _blob("c@example.com", "c-new")
    seen: list[tuple[list[str], str | None]] = []

    def interactive(argv: list[str]) -> int:
        seen.append((argv, store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT)))
        store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, new_c)
        return 0

    email, created = aa.login(interactive=interactive, out=lambda _line: None)

    assert (email, created) == ("c@example.com", True)
    assert store.get_password(aa.STORE_SERVICE, "c@example.com") == new_c
    assert set(aa.load_accounts()) == {"a@example.com", "c@example.com"}
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert seen[0][0][1] == "login"
    assert seen[0][1] is None  # live item was cleared while signing in
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_login_failure_restores_original_and_adds_nothing(block_real_keychain):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)

    def interactive(argv: list[str]) -> int:
        return 1

    with pytest.raises(aa.AntigravityAccountsError, match="did not finish"):
        aa.login(interactive=interactive, out=lambda _line: None)

    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert "c@example.com" not in aa.load_accounts()
    assert not aa._restore_path().exists()


def test_login_with_no_previous_login_leaves_new_account_live(block_real_keychain):
    store = block_real_keychain
    new_c = _blob("c@example.com", "c-new")

    def interactive(argv: list[str]) -> int:
        store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, new_c)
        return 0

    email, created = aa.login(interactive=interactive, out=lambda _line: None)

    assert (email, created) == ("c@example.com", True)
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == new_c
    assert aa.load_accounts() == ["c@example.com"]
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


# ---------------------------------------------------------------- CLI


def test_cli_antigravity_list_json_and_remove_error(
    block_real_keychain, monkeypatch, capsys
):
    store = block_real_keychain
    store.set_password(
        aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a-live")
    )
    _seed_accounts("a@example.com")

    def fake_usage(*, agy_path=None, timeout_s=20.0, runner=None):
        email = aa.blob_email(store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT))
        return _usage_for(email, _FRACTIONS["a@example.com"])

    monkeypatch.setattr(gu, "get_antigravity_usage", fake_usage)

    monkeypatch.setattr(sys, "argv", ["cswap", "antigravity", "list", "--json"])
    cli_main()
    out = json.loads(capsys.readouterr().out)
    assert len(out["accounts"]) == 1
    row = out["accounts"][0]
    assert row["email"] == "a@example.com"
    assert row["active"] is True
    assert row["saved"] is True
    assert row["usage"]["buckets"][0]["remainingFraction"] == _FRACTIONS["a@example.com"]

    monkeypatch.setattr(
        sys, "argv", ["cswap", "antigravity", "remove", "x@y", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 1
    envelope = json.loads(capsys.readouterr().out)
    assert "error" in envelope
    assert "No saved Antigravity account" in envelope["error"]["message"]


def _unified(email):
    return json.dumps({"id_token_email": email, "unified": True})


def _use_unified_slot():
    """What agy and Orca do when the unified login becomes the one in use."""
    aa._session_flag().parent.mkdir(exist_ok=True)
    aa._session_flag().touch()


def test_usage_follows_the_slot_agy_reads(block_real_keychain, monkeypatch):
    """Orca moved agy to the legacy login; the old unified item is left behind."""
    store = block_real_keychain
    legacy = _blob("b@example.com", "legacy")
    stale = _isolation_blob("a@example.com")
    saved_b = _isolation_blob("b@example.com")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, legacy)
    store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, stale)
    store.set_password(aa.STORE_SERVICE, "a@example.com", stale)
    store.set_password(aa.STORE_SERVICE, "b@example.com", saved_b)
    _seed_accounts("a@example.com", "b@example.com")
    calls = _install_isolation(
        monkeypatch, lambda email, blob, timeout: _usage_for(None, 0.97)
    )

    def run(argv, **kwargs):  # agy omits the email, so only the slot identifies it
        return _Proc(stdout=json.dumps(_agy_payload(None, 0.1)))

    a, b = aa.list_usage(runner=run)

    assert (a.email, a.active, a.usage.buckets[0].remaining_fraction) == (
        "a@example.com", False, 0.97,
    )
    assert (b.email, b.active, b.usage.buckets[0].remaining_fraction) == (
        "b@example.com", True, 0.1,
    )
    assert [call["email"] for call in calls] == ["a@example.com"]
    # The legacy login cannot be read in isolation, so the unified copy stays.
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == saved_b

    _use_unified_slot()
    assert aa._read_live() == stale
    monkeypatch.setenv("AGY_UNIFIED_LOGIN", "0")
    assert aa._read_live() == legacy


def test_login_restores_the_legacy_slot_next_to_a_stale_unified_item(
    block_real_keychain,
):
    store = block_real_keychain
    legacy = _blob("b@example.com", "legacy")
    stale = _unified("a@example.com")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, legacy)
    store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, stale)

    def sign_in(argv):
        store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, _unified("c@example.com"))
        _use_unified_slot()
        return 0

    assert aa.login(interactive=sign_in, out=lambda _: None) == ("c@example.com", True)
    assert aa._read_live() == legacy
    assert store.get_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT) == stale
    assert not aa._session_flag().exists()


def test_recovery_restores_the_unified_session_flag(block_real_keychain):
    store = block_real_keychain
    live = _unified("a@example.com")
    store.set_password(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT, live)
    _use_unified_slot()
    aa._begin_swap(live)
    aa._delete_live()
    aa._session_flag().unlink()

    assert aa.recover_pending_swap()
    assert aa._read_live() == live


def test_unified_login_saves_second_account_and_restores_classic(block_real_keychain):
    store = block_real_keychain
    old = _blob("a@example.com")
    new = _unified("b@example.com")
    aa._write_live(old)

    def sign_in(argv):
        store.set_password(aa.AGY_SERVICE, "antigravity-unified", new)
        _use_unified_slot()
        return 0

    assert aa.login(interactive=sign_in, out=lambda _: None) == ("b@example.com", True)
    assert aa._read_live() == old
    assert store.get_password(aa.AGY_SERVICE, "antigravity-unified") is None
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == new


def test_unified_and_classic_coexist_and_recover(block_real_keychain):
    store = block_real_keychain
    old = _blob("a@example.com")
    new = _unified("b@example.com")
    aa._write_live(old)
    aa.add_current()
    store.set_password(aa.AGY_SERVICE, "antigravity-unified", new)
    _use_unified_slot()
    assert aa.add_current() == ("b@example.com", True)

    aa._write_cached_usage("a@example.com", _usage_for("a@example.com", 0.75))

    def run(argv, **kwargs):
        return _Proc(stdout=json.dumps(_agy_payload(aa.blob_email(aa._read_live()))))

    rows = aa.list_usage(runner=run)
    assert [r.active for r in rows] == [False, True]
    assert all(r.usage and r.usage.email == r.email for r in rows)
    assert aa._read_live() == new
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == old
    aa._begin_swap(new)
    aa._delete_live()
    assert aa.recover_pending_swap()
    assert aa._read_live() == new
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == old


def test_refresh_unified_login_preserves_the_other_slot(block_real_keychain):
    store = block_real_keychain
    old = _blob("a@example.com")
    aa._write_live(old)
    store.set_password(aa.AGY_SERVICE, "antigravity-unified", _unified("b@example.com"))
    _use_unified_slot()

    def sign_in(argv):
        store.set_password(aa.AGY_SERVICE, "antigravity-unified", _unified("b@example.com"))
        return 0

    aa.login(interactive=sign_in, out=lambda _: None)
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == old


def test_second_unified_login_and_usage_restore_first(block_real_keychain):
    store = block_real_keychain
    first = _unified("a@example.com")
    second = _unified("b@example.com")
    store.set_password(aa.AGY_SERVICE, "antigravity-unified", first)
    _use_unified_slot()

    def sign_in(argv):
        assert aa._read_live() is None
        store.set_password(aa.AGY_SERVICE, "antigravity-unified", second)
        return 0

    assert aa.login(interactive=sign_in, out=lambda _: None) == ("b@example.com", True)
    assert aa._read_live() == first
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com", 0.5))

    def run(argv, **kwargs):
        return _Proc(stdout=json.dumps(_agy_payload(aa.blob_email(aa._read_live()))))

    rows = aa.list_usage(runner=run)
    assert [r.active for r in rows] == [True, False]
    assert all(r.usage and r.usage.email == r.email for r in rows)
    assert aa._read_live() == first
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) is None
    assert not aa._restore_path().exists()
