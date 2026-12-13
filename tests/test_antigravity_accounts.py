# Antigravity 여러 계정 보관·사용량 읽기 시험
"""Tests for `claude_swap.antigravity_accounts` and `cswap antigravity ...`."""

from __future__ import annotations

import base64
import json
import sys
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
    return gu.parse_antigravity_usage(_agy_payload(email, frac), now=1_750_000_000.0)


def _seed_accounts(*emails: str) -> None:
    aa._save_accounts(
        [{"email": email, "addedAt": "2024-01-01T00:00:00+00:00"} for email in emails]
    )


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

    assert aa.remove("a@example.com") == "a@example.com"
    assert aa.load_accounts() == []
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") is None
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

    assert runner.calls.count("b@example.com") == 1
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_list_usage_saves_refreshed_token_for_inactive_account(block_real_keychain):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    refreshed_b = _blob("b@example.com", "b-new")

    def on_call(email: str | None, st: Any) -> None:
        if email == "b@example.com":
            st.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, refreshed_b)

    rows = aa.list_usage(runner=FakeAgy(store, on_call=on_call))

    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == refreshed_b
    assert rows[1].error is None
    assert rows[1].usage is not None
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert not aa._restore_path().exists()


def test_list_usage_flags_row_when_agy_switches_back_to_live_account(
    block_real_keychain,
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(
        aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b-old")
    )
    _seed_accounts("a@example.com", "b@example.com")
    refreshed_a = _blob("a@example.com", "a-new")

    def on_call(email: str | None, st: Any) -> None:
        if email == "b@example.com":
            st.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, refreshed_a)

    rows = aa.list_usage(runner=FakeAgy(store, on_call=on_call))

    b_row = rows[1]
    assert b_row.usage is None
    assert (
        b_row.error
        == "Antigravity changed its login while this account was being read. "
        "Refresh to try again."
    )
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == refreshed_a
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None
    assert not aa._restore_path().exists()


def test_list_usage_restores_live_after_unexpected_exception(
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
        email = aa.blob_email(store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT))
        if email == "b@example.com":
            raise RuntimeError("boom")
        return _usage_for(email, _FRACTIONS["a@example.com"])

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

    rows = aa.list_usage(runner=FakeAgy(store))

    assert [row.email for row in rows] == ["c@example.com", "a@example.com"]
    assert rows[0].active is True and rows[0].saved is False
    assert rows[0].usage is not None and rows[0].usage.email == "c@example.com"
    assert rows[1].active is False and rows[1].saved is True
    assert rows[1].usage is not None and rows[1].usage.email == "a@example.com"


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


def test_unified_login_saves_second_account_and_restores_classic(block_real_keychain):
    store = block_real_keychain
    old = _blob("a@example.com")
    new = _unified("b@example.com")
    aa._write_live(old)

    def sign_in(argv):
        store.set_password(aa.AGY_SERVICE, "antigravity-unified", new)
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
    assert aa.add_current() == ("b@example.com", True)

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

    def sign_in(argv):
        assert aa._read_live() is None
        store.set_password(aa.AGY_SERVICE, "antigravity-unified", second)
        return 0

    assert aa.login(interactive=sign_in, out=lambda _: None) == ("b@example.com", True)
    assert aa._read_live() == first

    def run(argv, **kwargs):
        return _Proc(stdout=json.dumps(_agy_payload(aa.blob_email(aa._read_live()))))

    rows = aa.list_usage(runner=run)
    assert [r.active for r in rows] == [True, False]
    assert all(r.usage and r.usage.email == r.email for r in rows)
    assert aa._read_live() == first
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) is None
    assert not aa._restore_path().exists()
