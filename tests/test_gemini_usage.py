"""Tests for Gemini CLI quota reading (`claude_swap.gemini_usage` and `cswap gemini`)."""

from __future__ import annotations

import base64
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from claude_swap import gemini_usage as gu
from claude_swap.cli import main as cli_main


def _jwt(claims: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode("ascii").rstrip("=")
    return f"{header}.{body}.sig"


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _write_oauth(home: Path, payload: dict[str, Any]) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "oauth_creds.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ---------------------------------------------------------------- auth loading


def test_load_gemini_auth_from_oauth_creds_and_google_accounts(tmp_path: Path):
    _write_oauth(
        tmp_path,
        {
            "access_token": "ya29.test-token",
            "expiry_date": 1_900_000_000_000,  # ms
        },
    )
    (tmp_path / "google_accounts.json").write_text(
        json.dumps({"active": "alice@gmail.com", "old": ["old@gmail.com"]}),
        encoding="utf-8",
    )

    auth = gu.load_gemini_auth(tmp_path)
    assert auth.access_token == "ya29.test-token"
    assert auth.email == "alice@gmail.com"
    assert auth.expires_at == pytest.approx(1_900_000_000.0)
    assert not auth.is_expired(now=1_800_000_000.0)
    assert auth.is_expired(now=1_900_000_001.0)


def test_load_gemini_auth_falls_back_to_id_token_email(tmp_path: Path):
    _write_oauth(
        tmp_path,
        {
            "access_token": "ya29.tok",
            "id_token": _jwt({"email": "idtoken@gmail.com"}),
            "expiry_date": 1_900_000_000,  # seconds
        },
    )
    auth = gu.load_gemini_auth(tmp_path)
    assert auth.email == "idtoken@gmail.com"
    assert auth.expires_at == pytest.approx(1_900_000_000.0)


def test_load_gemini_auth_from_keychain_hybrid_shape(tmp_path: Path):
    (tmp_path / "google_accounts.json").write_text(
        json.dumps({"active": "kc@gmail.com"}), encoding="utf-8"
    )
    kc_blob = json.dumps(
        {
            "serverName": "main-account",
            "token": {
                "accessToken": "ya29.keychain-token",
                "refreshToken": "1//refresh",
                "expiresAt": 1_950_000_000_000,
                "tokenType": "Bearer",
            },
        }
    )

    auth = gu.load_gemini_auth(tmp_path, keychain_reader=lambda: kc_blob)
    assert auth.access_token == "ya29.keychain-token"
    assert auth.email == "kc@gmail.com"
    assert auth.source == "keychain"
    assert auth.expires_at == pytest.approx(1_950_000_000.0)


def test_load_gemini_auth_missing_login(tmp_path: Path):
    with pytest.raises(gu.GeminiUsageError, match="No Gemini CLI login"):
        gu.load_gemini_auth(tmp_path)


def test_load_gemini_auth_encrypted_fallback_notice(tmp_path: Path):
    (tmp_path / "gemini-credentials.json").write_text("iv:tag:ct", encoding="utf-8")
    with pytest.raises(gu.GeminiUsageError, match="encrypted credentials"):
        gu.load_gemini_auth(tmp_path)


def test_load_gemini_auth_invalid_json(tmp_path: Path):
    (tmp_path / "oauth_creds.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(gu.GeminiUsageError, match="not valid JSON"):
        gu.load_gemini_auth(tmp_path)


# ---------------------------------------------------------------- model labels & parsing


@pytest.mark.parametrize(
    "model_id,expected",
    [
        ("gemini-2.5-pro", "2.5 Pro"),
        ("gemini-2.5-flash", "2.5 Flash"),
        ("gemini-2.5-flash-lite", "2.5 Lite"),
        ("gemini-3-pro-preview", "3 Pro"),
        ("gemini-3.1-pro-preview", "3.1 Pro"),
        ("models/gemini-2.0-flash", "2.0 Flash"),
    ],
)
def test_format_model_label(model_id: str, expected: str):
    assert gu.format_model_label(model_id) == expected


def test_parse_quota_converts_remaining_to_used_dedups_and_sorts():
    payload = {
        "buckets": [
            {
                "modelId": "gemini-2.5-flash",
                "remainingFraction": 0.9,
                "resetTime": "2026-12-08T12:00:00Z",
                "tokenType": "REQUESTS",
            },
            {
                "modelId": "models/gemini-2.5-pro",
                "remainingFraction": 0.82,
                "resetTime": "2026-12-08T12:00:00Z",
                "tokenType": "REQUESTS",
            },
            # Tighter duplicate for same model wins:
            {
                "modelId": "gemini-2.5-pro",
                "remainingFraction": 0.65,
                "resetTime": "2026-12-08T11:00:00Z",
                "tokenType": "INPUT_TOKENS",
            },
            {
                "modelId": "gemini-2.5-flash-lite",
                "remainingFraction": 1.0,
                "resetTime": "2026-12-08T12:00:00Z",
            },
            {
                "modelId": "gemini-3-pro-preview",
                "remainingFraction": 0.5,
                "resetTime": "2026-12-08T12:00:00Z",
            },
            # Malformed entries skipped:
            {"modelId": "gemini-bad", "remainingFraction": None},
            {"modelId": "gemini-bool", "remainingFraction": True},
            {"remainingFraction": 0.5},
        ]
    }
    auth = gu.GeminiAuth("tok", "alice@gmail.com", None, "keychain")
    usage = gu.parse_quota(
        payload, auth, plan="Google AI Pro", project_id="proj-1", now=1_750_000_000.0
    )

    assert usage.email == "alice@gmail.com"
    assert usage.plan == "Google AI Pro"
    assert usage.project_id == "proj-1"
    # Pro (newer version first) -> Flash -> Lite
    assert [b.model_id for b in usage.buckets] == [
        "gemini-3-pro-preview",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    assert [b.label for b in usage.buckets] == [
        "3 Pro",
        "2.5 Pro",
        "2.5 Flash",
        "2.5 Lite",
    ]
    assert usage.buckets[0].used_percent == 50.0
    assert usage.buckets[1].used_percent == 35.0  # tighter 0.65 remaining won over 0.82
    assert usage.buckets[2].used_percent == 10.0
    assert usage.buckets[3].used_percent == 0.0
    assert gu.tightest_percent(usage) == 50.0

    as_json = usage.to_json()
    assert as_json["provider"] == "gemini"
    assert as_json["buckets"][0]["resetsAt"] == "2026-12-08T12:00:00+00:00"


# ---------------------------------------------------------------- API & CLI


def test_get_gemini_usage_end_to_end(tmp_path: Path):
    _write_oauth(tmp_path, {"access_token": "ya29.e2e"})
    (tmp_path / "google_accounts.json").write_text(
        json.dumps({"active": "dev@gmail.com"}), encoding="utf-8"
    )
    calls: list[tuple[str, dict[str, Any], str]] = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, body, req.headers.get("Authorization")))
        if req.full_url.endswith(":loadCodeAssist"):
            return _FakeResponse(
                json.dumps(
                    {
                        "cloudaicompanionProject": "managed-proj-42",
                        "currentTier": {"id": "free-tier", "name": "Gemini Code Assist"},
                    }
                ).encode()
            )
        if req.full_url.endswith(":retrieveUserQuota"):
            return _FakeResponse(
                json.dumps(
                    {
                        "buckets": [
                            {
                                "modelId": "gemini-2.5-pro",
                                "remainingFraction": 0.75,
                                "resetTime": "2026-12-08T12:00:00Z",
                            }
                        ]
                    }
                ).encode()
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    usage = gu.get_gemini_usage(tmp_path, urlopen=fake_urlopen)
    assert len(calls) == 2
    assert calls[0][0].endswith(":loadCodeAssist")
    assert calls[0][2] == "Bearer ya29.e2e"
    assert calls[1][0].endswith(":retrieveUserQuota")
    assert calls[1][1] == {"project": "managed-proj-42"}
    assert usage.email == "dev@gmail.com"
    assert usage.plan == "Gemini Code Assist"
    assert usage.project_id == "managed-proj-42"
    assert len(usage.buckets) == 1
    assert usage.buckets[0].used_percent == 25.0


def test_http_401_reports_expired_hint(tmp_path: Path):
    auth = gu.GeminiAuth("ya29.old", "u@gmail.com", expires_at=1.0, source="test")

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"")
        )

    with pytest.raises(gu.GeminiUsageError, match="expired.*Run `gemini`"):
        gu.fetch_code_assist_info(auth, urlopen=boom)


def test_http_429_reports_rate_limit():
    auth = gu.GeminiAuth("ya29.ok", "u@gmail.com", expires_at=None, source="test")

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"")
        )

    with pytest.raises(gu.GeminiUsageError, match="rate limited"):
        gu.fetch_quota_payload(auth, "p", urlopen=boom)


def test_parse_antigravity_usage_groups_orders_windows_and_drops_epoch_zero():
    payload = {
        "conversation_id": "",
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.724,
                                "reset_time": "2026-12-14T14:30:46Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.018,
                                "reset_time": "2026-12-08T03:12:31Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                ]
            },
        },
    }
    usage = gu.parse_antigravity_usage(payload, now=1_750_000_000.0)
    assert usage.provider == "antigravity"
    assert [b.model_id for b in usage.buckets] == [
        "gemini-5h",
        "gemini-weekly",
        "3p-5h",
        "3p-weekly",
    ]
    assert [b.label for b in usage.buckets] == ["5h", "7d", "5h", "7d"]
    assert [b.group for b in usage.buckets] == [
        "Gemini Models",
        "Gemini Models",
        "Claude and GPT models",
        "Claude and GPT models",
    ]
    assert usage.buckets[0].used_percent == 98.2
    assert usage.buckets[1].used_percent == 27.6
    assert usage.buckets[2].used_percent == 0.0
    assert usage.buckets[2].reset_at is None  # epoch 0 suppressed
    assert usage.buckets[3].reset_at is None
    assert gu.primary_window_percents(usage) == [98.2, 27.6]

    as_json = usage.to_json()
    assert as_json["provider"] == "antigravity"
    assert as_json["buckets"][0]["group"] == "Gemini Models"
    assert as_json["buckets"][0]["window"] == "5h"
    assert as_json["buckets"][2]["resetsAt"] is None

    lines = gu.format_usage_lines(usage)
    assert lines[0] == "Gemini Models"
    assert any("5h:" in line and "98%" in line for line in lines)
    assert "Claude and GPT models" in lines


def test_get_antigravity_usage_runner_and_errors(tmp_path: Path):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    class _Proc:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    sample_json = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.6,
                                    "reset_time": "2026-12-08T03:00:00Z",
                                }
                            ],
                        }
                    ]
                },
            },
        }
    )

    seen_cmd: list[str] = []

    def ok_runner(cmd, **_kwargs):
        seen_cmd[:] = cmd
        return _Proc(0, stdout=sample_json)

    usage = gu.get_gemini_usage(agy_path=fake_agy, runner=ok_runner)
    assert seen_cmd == [str(fake_agy), "usage", "--json"]
    assert usage.provider == "antigravity"
    assert usage.buckets[0].used_percent == 40.0

    # Non-zero exit surfaces CLI message.
    with pytest.raises(gu.GeminiUsageError, match="not logged in"):
        gu.get_gemini_usage(
            agy_path=fake_agy,
            runner=lambda *_a, **_kw: _Proc(1, stderr="Error: not logged in\n"),
        )

    # Error status in JSON envelope.
    with pytest.raises(gu.GeminiUsageError, match="quota unavailable"):
        gu.get_gemini_usage(
            agy_path=fake_agy,
            runner=lambda *_a, **_kw: _Proc(
                0, stdout=json.dumps({"status": "ERROR", "error": "quota unavailable"})
            ),
        )


def test_cli_antigravity_alias_and_human_output(monkeypatch, capsys):
    sample = gu.GeminiUsage(
        email=None,
        plan=None,
        project_id=None,
        buckets=[
            gu.QuotaBucket(
                model_id="gemini-5h",
                label="5h",
                used_percent=98.0,
                remaining_fraction=0.02,
                reset_at=None,
                group="Gemini Models",
                window="5h",
            ),
            gu.QuotaBucket(
                model_id="gemini-weekly",
                label="7d",
                used_percent=28.0,
                remaining_fraction=0.72,
                reset_at=None,
                group="Gemini Models",
                window="weekly",
            ),
        ],
        fetched_at=1_750_000_000.0,
        provider="antigravity",
    )
    monkeypatch.setattr(gu, "get_gemini_usage", lambda home=None, **_kw: sample)

    monkeypatch.setattr(sys, "argv", ["cswap", "antigravity", "--json"])
    cli_main()
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == "antigravity"
    assert out["buckets"][0]["label"] == "5h"

    monkeypatch.setattr(sys, "argv", ["cswap", "agy"])
    cli_main()
    text = capsys.readouterr().out
    assert "Antigravity" in text
    assert "98%" in text
    assert "28%" in text


def test_cli_gemini_json_and_error(tmp_path: Path, monkeypatch, capsys):
    # Error envelope when no login exists
    monkeypatch.setattr(
        sys, "argv", ["cswap", "gemini", "--json", "--gemini-home", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 1
    err = json.loads(capsys.readouterr().out)
    assert "error" in err
    assert "No Gemini CLI login" in err["error"]["message"]

    # Success JSON output
    sample = gu.GeminiUsage(
        email="alice@gmail.com",
        plan="free",
        project_id="proj-1",
        buckets=[
            gu.QuotaBucket(
                model_id="gemini-2.5-pro",
                label="2.5 Pro",
                used_percent=20.0,
                remaining_fraction=0.8,
                reset_at=1_900_000_000.0,
                token_type="REQUESTS",
            )
        ],
        fetched_at=1_750_000_000.0,
    )
    monkeypatch.setattr(gu, "get_gemini_usage", lambda home=None: sample)
    monkeypatch.setattr(
        sys, "argv", ["cswap", "gemini", "--json", "--gemini-home", str(tmp_path)]
    )
    cli_main()
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == "gemini"
    assert out["email"] == "alice@gmail.com"
    assert out["buckets"][0]["label"] == "2.5 Pro"
    assert out["buckets"][0]["usedPercent"] == 20.0

    # Human output
    monkeypatch.setattr(
        sys, "argv", ["cswap", "gemini", "--gemini-home", str(tmp_path)]
    )
    cli_main()
    text = capsys.readouterr().out
    assert "Gemini" in text
    assert "alice@gmail.com" in text
    assert "2.5 Pro" in text
    assert "20%" in text
