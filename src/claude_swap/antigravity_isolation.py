# 비활성 계정의 공식 agy 조회와 토큰 갱신을 일회용 HOME에 격리한다.
from __future__ import annotations

import base64
import json
import os
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from claude_swap import antigravity_accounts as aa
from claude_swap import gemini_usage, macos_keychain, spawn

UNAVAILABLE = "Could not verify isolated Antigravity usage. Refresh or sign in again."


def _require(condition: bool) -> None:
    if not condition:
        raise gemini_usage.GeminiUsageError(UNAVAILABLE)


def _token(blob: str, email: str) -> tuple[dict, datetime]:
    data = aa._payload(blob)
    _require(data.get("unified") is True and aa._same_email(aa.blob_email(blob), email))
    token = data["token"]
    _require(isinstance(token.get("access_token"), str) and bool(token["access_token"]))
    expiry = datetime.fromisoformat(token["expiry"])
    _require(expiry.tzinfo is not None)
    return data, expiry


def _save_refresh(email: str, original: str, updated: str) -> None:
    before, expiry = _token(original, email)
    after, new_expiry = _token(updated, email)
    old, new = before["token"], after["token"]
    _require(new_expiry > expiry and new_expiry > datetime.now(timezone.utc))
    _require(new["access_token"] != old["access_token"])
    _require(isinstance(new.get("refresh_token"), str) and bool(new["refresh_token"]))
    _require(len(updated.encode()) * 2 + len(email.encode()) + 160
             < macos_keychain.SECURITY_STDIN_LINE_LIMIT)
    _require(not aa._same_email(aa.blob_email(aa._read_live()), email))
    _require(macos_keychain.get_password(aa.STORE_SERVICE, email) == original)
    macos_keychain.set_password(aa.STORE_SERVICE, email, updated)
    _require(macos_keychain.get_password(aa.STORE_SERVICE, email) == updated)


def _query(home: Path, email: str, blob: str, agy_path: str | Path | None,
           timeout_s: float) -> gemini_usage.GeminiUsage:
    deadline = time.monotonic() + timeout_s
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "NO_COLOR": "1"}
    key = home / "Library/Keychains/login.keychain-db"
    key.parent.mkdir(mode=0o700, parents=True)
    (home / "Library/Preferences").mkdir()
    (home / ".gemini").mkdir(mode=0o700)
    (home / ".gemini/antigravity-unified-session").touch(mode=0o600)

    def security(*args: str, command: str | None = None) -> str:
        if command:
            _require(len(command.encode()) < macos_keychain.SECURITY_STDIN_LINE_LIMIT)
        result = spawn.run(
            ["/usr/bin/security", *args], env=env, cwd=home, input=command,
            text=True, capture_output=True, timeout=4,
        )
        _require(result.returncode == 0 and not result.stderr)
        return result.stdout.strip()

    item = ["-s", aa.AGY_SERVICE, "-a", aa.UNIFIED_ACCOUNT]

    def read() -> str:
        return security("find-generic-password", *item, "-w", str(key))

    def run_agy(argv, **kwargs):
        kwargs.update(env=env, cwd=home)
        return spawn.run(argv, **kwargs)

    data, expiry = _token(blob, email)
    # Only a near-expiry session needs a refresh credential in the temporary store.
    refreshing = (expiry - datetime.now(timezone.utc)).total_seconds() <= 120
    if refreshing:
        _require(bool(data["token"].get("refresh_token")))
        seed = blob
    else:
        data["token"].pop("refresh_token", None)
        seed = aa.BLOB_PREFIX + base64.b64encode(json.dumps(data).encode()).decode()
    _require("\n" not in str(key) and "\r" not in str(key))
    quoted = macos_keychain._quote(str(key))
    try:
        security("-i", command=f"create-keychain -p {secrets.token_hex(32)} {quoted}\n")
        for option in ("list-keychains", "default-keychain"):
            _require(security(option, "-d", "user") == quoted)
        security("-i", command=f"add-generic-password {' '.join(item)} "
                 f"-X {seed.encode().hex()} {quoted}\n")
        _require(read() == seed)
        remaining = deadline - time.monotonic()
        _require(remaining > 0)
        try:
            usage = gemini_usage.get_antigravity_usage(
                agy_path=agy_path, timeout_s=remaining, runner=run_agy
            )
        finally:
            # agy can refresh before its quota request fails.
            current = read()
            if current != seed:
                _require(refreshing)
                _save_refresh(email, blob, current)
        _require(not aa._usage_mismatch(usage, email))
        if not usage.email:
            # Some versions omit identity from the response. Only trust this run.
            identities = []
            for log in (home / ".gemini/antigravity-cli/log").glob("cli-*.log"):
                with log.open(errors="replace") as lines:
                    for line in lines:
                        if "server_oauth.go:" in line and "authenticated successfully as " in line:
                            identities.append(line.split("authenticated successfully as ", 1)[1].split()[0])
            _require(bool(identities) and all(aa._same_email(x, email) for x in identities))
        return usage
    finally:
        if key.exists():
            security("delete-keychain", str(key))


def fetch(email: str, blob: str, *, agy_path: str | Path | None,
          timeout_s: float) -> gemini_usage.GeminiUsage:
    """Caller holds the account lock. Never surface helper output or login data."""
    try:
        with tempfile.TemporaryDirectory(prefix="cswap-agy-") as directory:
            return _query(Path(directory).resolve(), email, blob, agy_path, timeout_s)
    except Exception:
        raise gemini_usage.GeminiUsageError(UNAVAILABLE) from None
