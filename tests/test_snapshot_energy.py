# 통합 스냅샷과 Antigravity 계정 안전성·예산 회귀 시험
"""Regression tests for the E snapshot contract, B3 schedule metadata and A
Antigravity account-safety hardening.

Everything runs against temporary homes and the in-memory Keychain fake from
conftest; no real account, Keychain, network or ``agy`` process is touched.
"""

from __future__ import annotations

import base64
import json
import sys
import types
from pathlib import Path
from typing import Any, Callable

import pytest

from claude_swap import antigravity_accounts as aa
from claude_swap import gemini_usage as gu
from claude_swap import snapshot as snap
from claude_swap.cli import main as cli_main
from claude_swap.switcher import ClaudeAccountSwitcher, claude_schedule
from claude_swap.usage_store import UsageEntry

_FRACTIONS = {
    "a@example.com": 0.75,
    "b@example.com": 0.5,
    "c@example.com": 0.25,
}


@pytest.fixture(autouse=True)
def _mac_antigravity(monkeypatch):
    monkeypatch.setattr(aa, "supported", lambda: True)
    monkeypatch.setattr(gu, "find_agy", lambda *a, **k: Path("/fake/agy"))


# ---------------------------------------------------------------- helpers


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
    """Install a fake isolation module so no real HOME/Keychain/process runs."""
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
    """Answer from the live Keychain value, with optional clock/server hooks."""

    def __init__(
        self,
        store: Any,
        *,
        on_call: Callable[[str | None, Any], None] | None = None,
        clock: list[float] | None = None,
        advance: float = 0.0,
        response_email: Callable[[str | None], str | None] | None = None,
    ) -> None:
        self.store = store
        self.on_call = on_call
        self.clock = clock
        self.advance = advance
        self.response_email = response_email
        self.calls: list[str | None] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> _Proc:
        email = aa.blob_email(
            self.store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT)
        )
        self.calls.append(email)
        if self.on_call is not None:
            self.on_call(email, self.store)
        if self.clock is not None:
            self.clock[0] += self.advance
        answer = self.response_email(email) if self.response_email else email
        return _Proc(stdout=json.dumps(_agy_payload(answer, _FRACTIONS.get(answer or "", 1.0))))


# ---------------------------------------------------------------- E envelope


def test_snapshot_requested_only_in_order_without_duplicates(monkeypatch):
    monkeypatch.setattr(snap, "_claude", lambda: {"ok": True, "data": {"who": "c"}})
    monkeypatch.setattr(snap, "_chatgpt", lambda: {"ok": True, "data": {"who": "g"}})
    monkeypatch.setattr(snap, "_antigravity", lambda: {"ok": True, "data": {}})

    envelope = snap.snapshot(["chatgpt", "claude", "chatgpt"])

    assert envelope["version"] == 1
    assert list(envelope["results"]) == ["chatgpt", "claude"]
    assert envelope["results"]["claude"]["data"] == {"who": "c"}


@pytest.mark.parametrize(
    "providers",
    [
        ["claude"],
        ["chatgpt"],
        ["antigravity"],
        ["claude", "chatgpt"],
        ["claude", "antigravity"],
        ["chatgpt", "antigravity"],
        ["claude", "chatgpt", "antigravity"],
    ],
)
def test_snapshot_supports_every_non_empty_combination(monkeypatch, providers):
    monkeypatch.setattr(snap, "_claude", lambda: {"ok": True, "data": {}})
    monkeypatch.setattr(snap, "_chatgpt", lambda: {"ok": True, "data": {}})
    monkeypatch.setattr(snap, "_antigravity", lambda: {"ok": True, "data": {"accounts": []}})

    envelope = snap.snapshot(providers)

    assert list(envelope["results"]) == providers
    assert all(item["ok"] is True for item in envelope["results"].values())


def test_snapshot_claude_broken_data_fails_only_that_item(monkeypatch):
    class BrokenSwitcher:
        def list_accounts(self, *, json_output: bool = False):
            return None

    monkeypatch.setattr(snap, "ClaudeAccountSwitcher", BrokenSwitcher)
    monkeypatch.setattr(snap, "_chatgpt", lambda: {"ok": True, "data": {"plan": "x"}})

    envelope = snap.snapshot(["claude", "chatgpt"])

    assert envelope["results"]["claude"] == {
        "ok": False,
        "error": {"code": "unavailable", "message": "Usage unavailable"},
    }
    assert envelope["results"]["chatgpt"]["ok"] is True


@pytest.mark.parametrize("providers", [[], [""], ["nope"], ["claude", "bogus"]])
def test_snapshot_rejects_bad_provider_requests(providers):
    with pytest.raises(snap.SnapshotError):
        snap.snapshot(providers)


def test_snapshot_isolates_failures_and_hides_provider_text(monkeypatch):
    secret = "sk-ant-secret-token /private/stderr from agy"

    def boom():
        raise RuntimeError(f"AGY failed: {secret}")

    monkeypatch.setattr(snap, "_claude", boom)
    monkeypatch.setattr(snap, "_chatgpt", lambda: {"ok": True, "data": {"plan": "x"}})

    envelope = snap.snapshot(["claude", "chatgpt"])
    rendered = json.dumps(envelope)

    assert envelope["results"]["chatgpt"] == {"ok": True, "data": {"plan": "x"}}
    failure = envelope["results"]["claude"]
    assert failure == {
        "ok": False,
        "error": {"code": "unavailable", "message": "Usage unavailable"},
    }
    assert secret not in rendered
    assert "agy" not in rendered


def test_snapshot_timeout_code_is_fixed(monkeypatch):
    def boom():
        raise TimeoutError("secret details")

    monkeypatch.setattr(snap, "_chatgpt", boom)

    failure = snap.snapshot(["chatgpt"])["results"]["chatgpt"]

    assert failure == {
        "ok": False,
        "error": {"code": "timeout", "message": "Timed out"},
    }


def test_snapshot_claude_schedule_sits_beside_data(monkeypatch):
    class FakeSwitcher:
        def list_accounts(self, *, json_output: bool = False) -> dict:
            assert json_output is True
            return {
                "schemaVersion": 1,
                "activeAccountNumber": 1,
                "accounts": [{"number": 1}],
                "schedule": {"urgent": True},
            }

    monkeypatch.setattr(snap, "ClaudeAccountSwitcher", FakeSwitcher)

    item = snap.snapshot(["claude"])["results"]["claude"]

    assert item["ok"] is True
    assert "schedule" not in item["data"]
    assert item["schedule"] == {"urgent": True}
    assert item["data"]["accounts"] == [{"number": 1}]


def test_snapshot_antigravity_passes_budget_and_margin(monkeypatch):
    seen: dict[str, Any] = {}

    def fake_list_usage(**kwargs: Any):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(aa, "list_usage", fake_list_usage)

    item = snap.snapshot(["antigravity"])["results"]["antigravity"]

    assert item == {"ok": True, "data": {"accounts": []}}
    assert seen["budget_s"] == snap.ANTIGRAVITY_BUDGET_S == 120.0
    assert seen["recovery_margin_s"] == snap.ANTIGRAVITY_RECOVERY_MARGIN_S == 15.0


# ---------------------------------------------------------------- CLI sharing


def test_snapshot_function_is_importable_from_cli():
    from claude_swap.cli import snapshot as cli_snapshot

    assert cli_snapshot is snap.snapshot


def test_cli_snapshot_prints_envelope(monkeypatch, capsys):
    monkeypatch.setattr(
        snap, "_chatgpt", lambda: {"ok": True, "data": {"provider": "chatgpt"}}
    )
    monkeypatch.setattr(
        sys, "argv", ["cswap", "snapshot", "--json", "--providers", "chatgpt"]
    )

    cli_main()
    payload = json.loads(capsys.readouterr().out)

    assert payload["version"] == 1
    assert payload["results"]["chatgpt"] == {
        "ok": True,
        "data": {"provider": "chatgpt"},
    }


def test_cli_snapshot_partial_failure_still_exits_zero(monkeypatch, capsys):
    def boom():
        raise TimeoutError("secret")

    monkeypatch.setattr(snap, "_chatgpt", boom)
    monkeypatch.setattr(snap, "_antigravity", lambda: {"ok": True, "data": {"accounts": []}})
    monkeypatch.setattr(
        sys,
        "argv",
        ["cswap", "snapshot", "--providers", "chatgpt,antigravity"],
    )

    cli_main()  # no SystemExit: the envelope itself is the result
    payload = json.loads(capsys.readouterr().out)

    assert payload["results"]["chatgpt"] == {
        "ok": False,
        "error": {"code": "timeout", "message": "Timed out"},
    }
    assert payload["results"]["antigravity"]["ok"] is True


def test_cli_snapshot_rejects_unknown_provider_safely(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["cswap", "snapshot", "--providers", "secret-provider"]
    )

    with pytest.raises(SystemExit) as exc:
        cli_main()

    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["type"] == "SnapshotError"
    assert payload["error"]["message"] == (
        "Unknown provider. Use claude, chatgpt, or antigravity."
    )
    assert "secret-provider" not in json.dumps(payload)


# ---------------------------------------------------------------- B3 schedule


def _entry(**kwargs: Any) -> UsageEntry:
    return UsageEntry(**kwargs)


def test_claude_schedule_reads_urgent_plan_not_jittered_next_poll():
    now = 1_000.0
    urgent = _entry(
        poll_interval_s=60.0,
        next_poll_at=now + 9_999.0,
        fetched_at=now,
    )
    normal = _entry(
        poll_interval_s=180.0,
        next_poll_at=now - 5.0,
        fetched_at=now,
    )

    assert claude_schedule(urgent, now) == {"urgent": True}
    assert claude_schedule(normal, now) == {"urgent": False}


def test_claude_schedule_uses_backoff_and_recent_429_not_next_poll():
    now = 10_000.0
    backed_off = _entry(
        poll_interval_s=180.0,
        next_poll_at=now + 1.0,
        backoff_until=now + 100.0,
        fetched_at=now,
    )
    assert claude_schedule(backed_off, now) == {
        "urgent": False,
        "retryNotBefore": now + 100.0,
    }

    recent = _entry(
        poll_interval_s=60.0,
        next_poll_at=now + 1.0,
        last_429_at=now - 10.0,
        last_error="http-429",
        backoff_until=now + 50.0,
        fetched_at=now,
    )
    schedule = claude_schedule(recent, now)
    assert schedule["urgent"] is False
    # The recent-429 window suppresses urgency, not all requests.
    assert schedule["retryNotBefore"] == now + 50.0
    paced = _entry(last_429_at=now - 100, next_poll_at=now + 360,
                   poll_interval_s=360, fetched_at=now)
    assert claude_schedule(paced, now) == {
        "urgent": False, "retryNotBefore": now + 360
    }


def test_list_payload_adds_schedule_from_active_entry(temp_home):
    switcher = ClaudeAccountSwitcher()
    now = switcher._usage_store.clock()
    entries = {
        "1": _entry(
            poll_interval_s=60.0,
            next_poll_at=now + 500.0,
            fetched_at=now,
            last_good={"five_hour": {"pct": 10.0}},
        ),
        "2": _entry(
            poll_interval_s=180.0,
            next_poll_at=now + 500.0,
            fetched_at=now,
            last_good={"five_hour": {"pct": 20.0}},
        ),
    }
    accounts_info = [
        (1, "a@example.com", "", "", True, "", ""),
        (2, "b@example.com", "", "", False, "", ""),
    ]

    payload = switcher._build_list_payload(accounts_info, entries)

    assert payload["schedule"] == {"urgent": True}
    assert all("schedule" not in row for row in payload["accounts"])


# ---------------------------------------------------------------- A safety


def test_list_usage_rejects_stored_blob_for_another_account(block_real_keychain):
    store = block_real_keychain
    live_a = _blob("a@example.com", "a-live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, live_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("c@example.com", "c"))
    _seed_accounts("a@example.com", "b@example.com")
    runner = FakeAgy(store)

    rows = aa.list_usage(runner=runner)

    assert rows[1].usage is None
    assert rows[1].error == aa.SAVED_LOGIN_MISMATCH
    assert runner.calls == ["a@example.com"]  # b's swap was never started
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == live_a
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == _blob(
        "c@example.com", "c"
    )
    assert not aa._restore_path().exists()


def test_list_usage_rejects_returned_usage_for_another_account(block_real_keychain):
    store = block_real_keychain
    live_a = _blob("a@example.com", "a-live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, live_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b"))
    _seed_accounts("a@example.com", "b@example.com")

    def wrong_usage(_email: str | None) -> str | None:
        return "c@example.com"

    rows = aa.list_usage(runner=FakeAgy(store, response_email=wrong_usage))

    assert rows[0].usage is None
    assert rows[0].error == aa.USAGE_MISMATCH
    assert rows[1].usage is None
    assert rows[1].error == aa.INACTIVE_USAGE_UNAVAILABLE
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == live_a
    assert store.get_password(aa.STORE_SERVICE, "b@example.com") == _blob(
        "b@example.com", "b"
    )


def test_list_usage_uses_refreshed_active_live_for_restore_backup(
    block_real_keychain,
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    refreshed_a = _blob("a@example.com", "a-new")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b"))
    _seed_accounts("a@example.com", "b@example.com")

    def refresh_active(email: str | None, st: Any) -> None:
        if email == "a@example.com":
            st.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, refreshed_a)

    rows = aa.list_usage(runner=FakeAgy(store, on_call=refresh_active))

    assert rows[0].usage is not None
    # Both the saved blob and the final live value use the refreshed token.
    assert store.get_password(aa.STORE_SERVICE, "a@example.com") == refreshed_a
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == refreshed_a
    assert not aa._restore_path().exists()


@pytest.mark.parametrize("budget", [30.0, 54.0])
def test_list_usage_budget_limits_only_the_active_query(block_real_keychain, budget):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b"))
    store.set_password(aa.STORE_SERVICE, "c@example.com", _blob("c@example.com", "c"))
    _seed_accounts("a@example.com", "b@example.com", "c@example.com")
    aa._write_cached_usage(
        "b@example.com", _usage_for("b@example.com", _FRACTIONS["b@example.com"])
    )
    aa._write_cached_usage(
        "c@example.com", _usage_for("c@example.com", _FRACTIONS["c@example.com"])
    )
    clock = [0.0]
    runner = FakeAgy(store, clock=clock, advance=20.0)

    rows = aa.list_usage(
        runner=runner,
        budget_s=budget,
        recovery_margin_s=15.0,
        clock=lambda: clock[0],
    )

    assert runner.calls == ["a@example.com"]  # only the active account is queried
    assert rows[1].usage.buckets[0].remaining_fraction == _FRACTIONS["b@example.com"]
    assert rows[2].usage.buckets[0].remaining_fraction == _FRACTIONS["c@example.com"]
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert not aa._restore_path().exists()


def test_list_usage_budget_too_small_stops_before_any_read(block_real_keychain):
    store = block_real_keychain
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com"))
    _seed_accounts("a@example.com")
    clock = [0.0]
    runner = FakeAgy(store)

    with pytest.raises(aa.AntigravityAccountsError, match=aa.BUDGET_EXHAUSTED):
        aa.list_usage(
            runner=runner,
            budget_s=10.0,
            recovery_margin_s=15.0,
            clock=lambda: clock[0],
        )

    assert runner.calls == []


def test_list_usage_inactive_fetch_respects_remaining_budget_after_margin(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    for email in ("b@example.com", "c@example.com"):
        store.set_password(
            aa.STORE_SERVICE, email, _isolation_blob(email, f"{email}-token")
        )
    _seed_accounts("a@example.com", "b@example.com", "c@example.com")
    aa._write_cached_usage("c@example.com", _usage_for("c@example.com", 0.3))

    clock = [0.0]

    def fetch(email, blob, timeout_s):
        clock[0] += 20.0
        return _usage_for(email, 0.6)

    calls = _install_isolation(monkeypatch, fetch)

    rows = aa.list_usage(
        runner=FakeAgy(store, clock=clock, advance=20.0),
        budget_s=50.0,
        recovery_margin_s=15.0,
        clock=lambda: clock[0],
    )

    # The active read used 20s, leaving 30s. b got 15s (30 minus the 15s
    # recovery margin); after b's 20s only 10s were left, below the margin,
    # so c was never fetched.
    assert [call["email"] for call in calls] == ["b@example.com"]
    assert calls[0]["timeout_s"] == 15.0
    assert calls[0]["agy_path"] is None
    assert rows[1].cached is False
    assert rows[1].error is None
    assert rows[1].usage.buckets[0].remaining_fraction == 0.6
    assert rows[2].cached is True
    assert rows[2].usage.buckets[0].remaining_fraction == 0.3
    assert rows[2].error == aa.BUDGET_EXHAUSTED
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == original_a
    assert not aa._restore_path().exists()


def test_list_usage_inactive_fetch_stops_after_shared_login_change(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    for email in ("b@example.com", "c@example.com"):
        store.set_password(aa.STORE_SERVICE, email, _isolation_blob(email))
    _seed_accounts("a@example.com", "b@example.com", "c@example.com")
    aa._write_cached_usage("c@example.com", _usage_for("c@example.com", 0.3))
    switched = _blob("c@example.com", "c-live")

    def fetch(email, blob, timeout_s):
        if email == "b@example.com":
            store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, switched)
        return _usage_for(email, 0.5)

    calls = _install_isolation(monkeypatch, fetch)

    rows = aa.list_usage(runner=FakeAgy(store))

    assert [call["email"] for call in calls] == ["b@example.com"]
    assert not rows[0].active and rows[0].error == aa.LOGIN_CHANGED
    assert rows[1].usage.buckets[0].remaining_fraction == 0.5
    assert rows[2].cached is True
    assert rows[2].usage.buckets[0].remaining_fraction == 0.3
    assert rows[2].error == aa.LOGIN_CHANGED
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == switched
    assert not aa._restore_path().exists()


def test_list_usage_external_change_invalidates_active_marker(block_real_keychain):
    store = block_real_keychain
    original_a = _blob("a@example.com", "a-old")
    switched_b = _blob("b@example.com", "b-live")
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, original_a)
    store.set_password(aa.STORE_SERVICE, "a@example.com", original_a)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("b@example.com", "b"))
    store.set_password(aa.STORE_SERVICE, "c@example.com", _blob("c@example.com", "c"))
    _seed_accounts("a@example.com", "b@example.com", "c@example.com")
    aa._write_cached_usage(
        "c@example.com", _usage_for("c@example.com", _FRACTIONS["c@example.com"])
    )

    def switch_to_b(email: str | None, st: Any) -> None:
        if email == "a@example.com":
            st.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, switched_b)

    runner = FakeAgy(store, on_call=switch_to_b)
    rows = aa.list_usage(runner=runner)

    assert runner.calls == ["a@example.com"]  # no inactive account was swapped in
    assert rows[0].email == "a@example.com" and rows[0].active is False
    assert rows[0].usage is None
    assert rows[0].error == aa.INACTIVE_USAGE_UNAVAILABLE
    assert rows[1].email == "b@example.com" and rows[1].active is True
    assert rows[1].usage is None and rows[1].error == aa.LOGIN_CHANGED
    assert rows[2].usage.buckets[0].remaining_fraction == _FRACTIONS["c@example.com"]
    assert store.get_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT) == switched_b
    assert not aa._restore_path().exists()


def test_list_usage_account_error_hides_provider_stderr(
    block_real_keychain, monkeypatch
):
    store = block_real_keychain
    store.set_password(aa.AGY_SERVICE, aa.AGY_ACCOUNT, _blob("a@example.com", "a"))
    _seed_accounts("a@example.com")
    secret = "raw stderr: /private/path token=abc"

    def boom(**_kwargs):
        raise gu.GeminiUsageError(f"Antigravity usage failed: {secret}")

    monkeypatch.setattr(gu, "get_antigravity_usage", boom)

    rows = aa.list_usage(runner=lambda *a, **k: None)

    assert rows[0].usage is None
    assert rows[0].error == aa.USAGE_UNREADABLE
    assert secret not in json.dumps(rows[0].to_json())


def test_list_usage_top_level_error_hides_provider_stderr(
    block_real_keychain, monkeypatch
):
    secret = "raw stderr: token=abc"

    def boom(**_kwargs):
        raise gu.GeminiUsageError(f"Antigravity usage failed: {secret}")

    monkeypatch.setattr(gu, "get_antigravity_usage", boom)

    with pytest.raises(aa.AntigravityAccountsError) as exc:
        aa.list_usage(runner=lambda *a, **k: None)

    assert str(exc.value) == aa.USAGE_UNREADABLE
    assert secret not in str(exc.value)


def test_recover_pending_swap_preserves_marker_when_restore_impossible(
    block_real_keychain,
):
    store = block_real_keychain
    aa._write_marker("restore")

    with pytest.raises(aa.AntigravityAccountsError, match="could not be completed"):
        aa.recover_pending_swap()

    assert aa._restore_path().exists()
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) is None


def test_recover_pending_swap_preserves_corrupt_marker(block_real_keychain):
    store = block_real_keychain
    backup = _blob("a@example.com", "backup")
    store.set_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT, backup)
    aa.state_dir().mkdir(parents=True, exist_ok=True)
    aa._restore_path().write_text("{not json", encoding="utf-8")

    with pytest.raises(aa.AntigravityAccountsError, match="could not be completed"):
        aa.recover_pending_swap()

    assert aa._restore_path().exists()
    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) == backup


def test_end_swap_failure_keeps_backup_and_marker(block_real_keychain, monkeypatch):
    store = block_real_keychain
    live = _blob("a@example.com", "a-live")
    aa._begin_swap(live)

    def boom(_blob_value: str) -> None:
        raise aa.macos_keychain.KeychainError("denied")

    monkeypatch.setattr(aa, "_write_live", boom)

    with pytest.raises(aa.AntigravityAccountsError, match="could not be completed"):
        aa._end_swap(live)

    assert store.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) == live
    assert aa._restore_path().exists()


def test_no_active_plan_uses_normal_snapshot_interval(monkeypatch):
    class EmptySwitcher:
        def list_accounts(self, *, json_output):
            return {"accounts": []}

    monkeypatch.setattr(snap, "ClaudeAccountSwitcher", EmptySwitcher)
    assert snap.snapshot(["claude"])["results"]["claude"]["schedule"] == {"urgent": False}


def test_pending_restore_blocks_list_without_writing_and_recovers_manually(
    block_real_keychain,
):
    original = _blob("a@example.com")
    switched = _blob("b@example.com")
    runner = FakeAgy(block_real_keychain)
    with aa._lock(1):
        aa._begin_swap(original)
        aa._write_live(switched)
        with pytest.raises(aa.AntigravityAccountsError, match="in progress"):
            aa.list_usage(runner=runner, lock_timeout=0.01)
        assert runner.calls == []
        assert aa._restore_path().exists()
    # A read must not clear the marker or touch the shared login.
    with pytest.raises(aa.AntigravityAccountsError, match="could not be completed"):
        aa.list_usage(runner=runner)
    assert runner.calls == []
    assert aa._read_live() == switched
    assert aa._restore_path().exists()
    # An explicit account operation still performs the recovery.
    assert aa.add_current() == ("a@example.com", True)
    assert aa._read_live() == original
    assert not aa._restore_path().exists()


def test_failed_login_restore_waits_for_next_locked_recovery(block_real_keychain, monkeypatch):
    original = _blob("a@example.com")
    aa._write_live(original)
    attempts = []

    def denied(value):
        attempts.append(value)
        raise aa.macos_keychain.KeychainError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(aa, "_write_live", denied)
        with pytest.raises(aa.AntigravityAccountsError, match="could not be completed"):
            aa.login(interactive=lambda _: 1, out=lambda _: None)
    assert len(attempts) == 1
    assert aa._restore_path().exists()
    assert block_real_keychain.get_password(aa.STORE_SERVICE, aa.RESTORE_ACCOUNT) == original
    aa.add_current()
    assert aa._read_live() == original
    assert not aa._restore_path().exists()


@pytest.mark.parametrize("reported", [None, "other@example.com"])
def test_usage_optional_email_with_verified_keychain(block_real_keychain, reported):
    store = block_real_keychain
    original = _blob("a@example.com")
    aa._write_live(original)
    store.set_password(aa.STORE_SERVICE, "b@example.com", _blob("b@example.com"))
    _seed_accounts("a@example.com", "b@example.com")
    aa._write_cached_usage("b@example.com", _usage_for("b@example.com"))
    rows = aa.list_usage(runner=FakeAgy(store, response_email=lambda _: reported))
    assert [row.active for row in rows] == [True, False]
    for row in rows:
        if not row.active:
            assert row.error is None and row.usage is not None and row.usage.buckets
        elif reported is None:
            assert row.error is None and row.usage is not None and row.usage.buckets
        else:
            assert row.error == aa.USAGE_MISMATCH and row.usage is None
    assert aa._read_live() == original
    assert not aa._restore_path().exists()
