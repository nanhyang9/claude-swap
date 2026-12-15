# antigravity_isolation의 임시 HOME/Keychain 격리와 토큰 갱신 보호를 검증한다.
"""Mocked tests for `claude_swap.antigravity_isolation`."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from claude_swap import antigravity_accounts as aa
from claude_swap import antigravity_isolation as iso
from claude_swap import gemini_usage, macos_keychain, spawn

EMAIL = "a@example.com"
OTHER = "b@example.com"
AGY = "/fake/agy"
SECURITY = "/usr/bin/security"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Antigravity accounts use the macOS Keychain"
)


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _usage(email: str | None = EMAIL) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "SUCCESS",
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"id": "g5", "window": "5h", "remaining_fraction": 0.5}
                ],
            }
        ],
    }
    if email is not None:
        payload["email"] = email
    return payload


def _blob(
    email: str = EMAIL,
    *,
    token: str = "tok",
    expires_in: float = 3600,
    refresh: str | None = "r",
) -> str:
    expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    token_obj: dict[str, Any] = {
        "access_token": token,
        "expiry": expiry.isoformat(),
    }
    if refresh is not None:
        token_obj["refresh_token"] = refresh
    payload = {"id_token_email": email, "unified": True, "token": token_obj}
    return aa.BLOB_PREFIX + base64.b64encode(json.dumps(payload).encode()).decode()


class Exec:
    """spawn.run 대역: security와 agy만 격리 HOME 안에서 흉내 낸다."""

    def __init__(self) -> None:
        self.secrets: dict[tuple[str, str], str] = {}
        self.calls: list[list[str]] = []
        self.stdin: list[str] = []
        self.homes: list[Path] = []
        self.bad_env: list[list[str]] = []
        self.reported: str | None = None
        self.payload: dict[str, Any] = _usage()
        self.logged: list[str] = []
        self.failure: BaseException | None = None
        self.on_agy: Callable[[Path], None] | None = None
        self.store: Any = None

    def run(self, argv: list[str], **kwargs: Any) -> _Proc:
        home = Path(kwargs["cwd"])
        self.calls.append(list(argv))
        self.homes.append(home)
        if Path(kwargs["env"]["HOME"]) != home:
            self.bad_env.append(list(argv))
        if argv[0] == SECURITY:
            return self._security(argv[1:], kwargs.get("input"), home)
        assert argv[0] == AGY, argv
        return self._agy(home)

    def _security(self, args: list[str], command: str | None, home: Path) -> _Proc:
        key = home / "Library/Keychains/login.keychain-db"
        if command is not None:
            self.stdin.append(command)
            parts = shlex.split(command)
            assert parts[-1] == str(key), parts
            if parts[0] == "create-keychain":
                key.touch()
            else:
                assert parts[0] == "add-generic-password", parts
                index = parts.index("-X")
                account = parts[parts.index("-a") + 1]
                service = parts[parts.index("-s") + 1]
                self.secrets[(service, account)] = bytes.fromhex(
                    parts[index + 1]
                ).decode()
            return _Proc(0)
        if args[0] in ("list-keychains", "default-keychain"):
            return _Proc(0, f"{self.reported or macos_keychain._quote(str(key))}\n")
        if args[0] == "find-generic-password":
            secret = self.secrets.get((args[2], args[4]))
            return _Proc(0 if secret is not None else 44, f"{secret or ''}\n")
        if args[0] == "delete-keychain":
            Path(args[1]).unlink(missing_ok=True)
            return _Proc(0)
        raise AssertionError(args)

    def _agy(self, home: Path) -> _Proc:
        if self.on_agy is not None:
            self.on_agy(home)
        if self.failure is not None:
            raise self.failure
        if self.logged:
            log = home / ".gemini/antigravity-cli/log"
            log.mkdir(parents=True)
            (log / "cli-test.log").write_text(
                "".join(
                    f"server_oauth.go:9] authenticated successfully as {x}\n"
                    for x in self.logged
                )
            )
        return _Proc(0, json.dumps(self.payload))


@pytest.fixture
def execs(monkeypatch, block_real_keychain):
    fake = Exec()
    fake.store = block_real_keychain
    monkeypatch.setattr(spawn, "run", fake.run)
    monkeypatch.setattr(gemini_usage, "find_agy", lambda *a, **k: Path(AGY))
    return fake


def test_success_runs_in_a_private_home(execs):
    blob = _blob()

    usage = iso.fetch(EMAIL, blob, agy_path=AGY, timeout_s=5)

    assert usage.email == EMAIL
    assert usage.provider == "antigravity"
    assert usage.buckets[0].remaining_fraction == 0.5
    assert execs.bad_env == []
    assert len(set(execs.homes)) == 1
    (home,) = set(execs.homes)
    assert str(home) != os.environ["HOME"]
    assert not home.exists()
    seed = execs.secrets[(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)]
    assert seed != blob
    assert "refresh_token" not in aa._payload(seed)["token"]
    assert execs.store.data == {}


def test_keychain_path_mismatch_is_refused(execs):
    execs.reported = macos_keychain._quote(
        "/Users/someone/Library/Keychains/login.keychain-db"
    )

    with pytest.raises(gemini_usage.GeminiUsageError) as exc:
        iso.fetch(EMAIL, _blob(), agy_path=AGY, timeout_s=5)

    assert str(exc.value) == iso.UNAVAILABLE
    assert not any(call[0] == AGY for call in execs.calls)
    assert any(call[1] == "delete-keychain" for call in execs.calls)
    assert not any(
        (home / "Library/Keychains/login.keychain-db").exists()
        for home in execs.homes
    )


def test_argv_and_error_do_not_expose_the_token(execs):
    token = "DO-NOT-LEAK-ACCESS-TOKEN"
    execs.failure = RuntimeError("SECRET-STDERR")

    with pytest.raises(gemini_usage.GeminiUsageError) as exc:
        iso.fetch(EMAIL, _blob(token=token), agy_path=AGY, timeout_s=5)

    assert str(exc.value) == iso.UNAVAILABLE
    assert "SECRET" not in str(exc.value)
    assert token not in str(exc.value)
    assert all(token not in " ".join(call) for call in execs.calls)
    assert all(token not in command for command in execs.stdin)


def test_far_future_token_is_not_refreshed(execs):
    original = _blob(token="old", expires_in=3600)
    replacement = _blob(token="new", expires_in=7200)
    seen: dict[str, str] = {}

    def rewrite(home: Path) -> None:
        seen["seed"] = execs.secrets[(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)]
        execs.secrets[(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)] = replacement

    execs.on_agy = rewrite

    with pytest.raises(gemini_usage.GeminiUsageError) as exc:
        iso.fetch(EMAIL, original, agy_path=AGY, timeout_s=5)

    assert str(exc.value) == iso.UNAVAILABLE
    assert "refresh_token" not in aa._payload(seen["seed"])["token"]
    assert execs.store.data == {}


def test_expired_token_is_refreshed_even_when_the_query_fails(execs):
    original = _blob(token="old", expires_in=-60)
    refreshed = _blob(token="new", expires_in=3600, refresh="r2")
    execs.store.set_password(aa.STORE_SERVICE, EMAIL, original)

    def refresh(home: Path) -> None:
        execs.secrets[(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)] = refreshed

    execs.on_agy = refresh
    execs.failure = RuntimeError("agy died after refreshing")

    with pytest.raises(gemini_usage.GeminiUsageError):
        iso.fetch(EMAIL, original, agy_path=AGY, timeout_s=5)

    assert execs.store.get_password(aa.STORE_SERVICE, EMAIL) == refreshed


@pytest.mark.parametrize("tamper", ["other-account", "external-original"])
def test_refresh_refuses_another_account_or_a_changed_original(execs, tamper):
    original = _blob(token="old", expires_in=-60)
    external = _blob(token="external", expires_in=3600)
    updated = _blob(
        OTHER if tamper == "other-account" else EMAIL,
        token="new",
        expires_in=3600,
        refresh="r2",
    )
    execs.store.set_password(aa.STORE_SERVICE, EMAIL, original)

    def mutate(home: Path) -> None:
        execs.secrets[(aa.AGY_SERVICE, aa.UNIFIED_ACCOUNT)] = updated
        if tamper == "external-original":
            execs.store.set_password(aa.STORE_SERVICE, EMAIL, external)

    execs.on_agy = mutate
    execs.failure = RuntimeError("query failed")

    with pytest.raises(gemini_usage.GeminiUsageError):
        iso.fetch(EMAIL, original, agy_path=AGY, timeout_s=5)

    expected = original if tamper == "other-account" else external
    assert execs.store.get_password(aa.STORE_SERVICE, EMAIL) == expected


def test_timeout_leaves_no_temporary_files(execs):
    execs.failure = subprocess.TimeoutExpired([AGY], 1)

    with pytest.raises(gemini_usage.GeminiUsageError) as exc:
        iso.fetch(EMAIL, _blob(expires_in=3600), agy_path=AGY, timeout_s=5)

    assert str(exc.value) == iso.UNAVAILABLE
    assert [call[0] for call in execs.calls].count(AGY) == 1
    assert any(call[1] == "delete-keychain" for call in execs.calls)
    assert all(not home.exists() for home in execs.homes)


def test_missing_email_trusts_only_this_runs_log(execs):
    execs.payload = _usage(None)
    execs.logged = [EMAIL]

    usage = iso.fetch(EMAIL, _blob(expires_in=3600), agy_path=AGY, timeout_s=5)

    assert usage.email is None
    assert usage.buckets[0].remaining_fraction == 0.5
    assert execs.store.data == {}


def test_missing_email_rejects_another_accounts_log(execs):
    execs.payload = _usage(None)
    execs.logged = [OTHER]

    with pytest.raises(gemini_usage.GeminiUsageError) as exc:
        iso.fetch(EMAIL, _blob(expires_in=3600), agy_path=AGY, timeout_s=5)

    assert str(exc.value) == iso.UNAVAILABLE
