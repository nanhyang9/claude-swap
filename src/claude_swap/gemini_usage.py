"""Read Antigravity (and legacy Gemini CLI) plan quota.

Primary source — Antigravity CLI (``agy``)::

    agy usage --json

Google migrated individual Gemini Code Assist users to the Antigravity suite
(https://antigravity.google). ``agy usage --json`` queries the signed-in
Antigravity account and returns grouped 5-hour and weekly quota buckets
(e.g. ``Gemini Models``, ``Claude and GPT models``) with remaining fractions
and reset timestamps.

Legacy fallback — Gemini CLI (``@google/gemini-cli``):
When ``agy`` is not installed (or when an explicit ``--gemini-home`` directory
is passed), this module falls back to reading Gemini CLI's local Google OAuth
credentials (macOS Keychain ``gemini-cli-oauth`` or ``oauth_creds.json``) and
calling ``cloudcode-pa.googleapis.com/v1internal:{loadCodeAssist,retrieveUserQuota}``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from claude_swap import __version__, spawn
from claude_swap.exceptions import ClaudeSwitchError

DEFAULT_ENDPOINT = "https://cloudcode-pa.googleapis.com"
DEFAULT_API_VERSION = "v1internal"
KEYCHAIN_SERVICE = "gemini-cli-oauth"
KEYCHAIN_ACCOUNT = "main-account"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


class GeminiUsageError(ClaudeSwitchError):
    """Antigravity / Gemini usage could not be read (no CLI, no login, network…)."""


@dataclass(frozen=True)
class GeminiAuth:
    """The parts of legacy Gemini CLI's OAuth login needed for quota calls."""

    access_token: str
    email: str | None
    expires_at: float | None  # epoch seconds, when known
    source: str  # "keychain" or file path string

    def is_expired(self, now: float | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (time.time() if now is None else now) >= self.expires_at


@dataclass(frozen=True)
class QuotaBucket:
    """One quota bucket (an Antigravity window or legacy Gemini model)."""

    model_id: str
    label: str
    used_percent: float
    remaining_fraction: float
    reset_at: float | None  # epoch seconds
    token_type: str | None = None
    group: str | None = None
    window: str | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "modelId": self.model_id,
            "label": self.label,
            "usedPercent": self.used_percent,
            "remainingFraction": self.remaining_fraction,
            "resetsAt": _iso(self.reset_at),
            "tokenType": self.token_type,
        }
        if self.group is not None:
            out["group"] = self.group
        if self.window is not None:
            out["window"] = self.window
        return out


@dataclass(frozen=True)
class GeminiUsage:
    email: str | None
    plan: str | None
    project_id: str | None
    buckets: list[QuotaBucket]
    fetched_at: float
    provider: str = "gemini"  # "antigravity" or "gemini"

    def to_json(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "email": self.email,
            "plan": self.plan,
            "projectId": self.project_id,
            "buckets": [b.to_json() for b in self.buckets],
            "fetchedAt": _iso(self.fetched_at),
        }


# ---------------------------------------------------------------- Antigravity CLI


def find_agy(agy_path: str | Path | None = None) -> Path | None:
    """Locate the Antigravity CLI (``agy``) executable, or return ``None``."""
    candidates: list[str | Path] = []
    if agy_path:
        candidates.append(Path(agy_path).expanduser())
    env_path = os.environ.get("AGY_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())

    which = shutil.which("agy")
    if which:
        candidates.append(Path(which))

    home = Path.home()
    candidates.extend(
        [
            home / ".local" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ]
    )

    seen: set[str] = set()
    for cand in candidates:
        p = Path(cand)
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def _clean_error_text(text: str) -> str:
    cleaned = _ANSI_RE.sub("", text or "").strip()
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _extract_agy_error(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        return err.strip()
    if isinstance(err, dict):
        msg = err.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    for key in ("message", "response"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_error_text(val)
    return None


def fetch_antigravity_payload(
    *,
    agy_path: str | Path | None = None,
    timeout_s: float = 20.0,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run ``agy usage --json`` and return the decoded JSON dict."""
    exe = find_agy(agy_path)
    if exe is None:
        raise GeminiUsageError(
            "Antigravity CLI (`agy`) not found. Install Antigravity "
            "(https://antigravity.google) and sign in with `agy` first."
        )

    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    run_fn = runner or spawn.run
    try:
        proc = run_fn(
            [str(exe), "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=env,
        )
    except TimeoutError:
        raise GeminiUsageError(
            f"Antigravity (`agy usage`) timed out after {int(timeout_s)}s."
        ) from None
    except OSError as e:
        raise GeminiUsageError(f"Could not start Antigravity (`agy`): {e}") from None
    except Exception as e:
        if "TimeoutExpired" in type(e).__name__:
            raise GeminiUsageError(
                f"Antigravity (`agy usage`) timed out after {int(timeout_s)}s."
            ) from None
        raise GeminiUsageError(f"Could not run Antigravity (`agy`): {e}") from None

    stdout = (getattr(proc, "stdout", None) or "").strip()
    stderr = (getattr(proc, "stderr", None) or "").strip()
    returncode = getattr(proc, "returncode", 0)

    data: Any = None
    if stdout:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            # Tolerate leading non-JSON lines if any appeared before the JSON object.
            idx = stdout.find("{")
            if idx >= 0:
                try:
                    data = json.loads(stdout[idx:])
                except json.JSONDecodeError:
                    data = None

    if returncode != 0:
        detail = _extract_agy_error(data) or _clean_error_text(stderr) or _clean_error_text(stdout)
        if detail:
            raise GeminiUsageError(f"Antigravity usage failed: {detail}")
        raise GeminiUsageError(
            f"Antigravity (`agy usage`) exited with status {returncode}. "
            "Sign in with `agy` and retry."
        )

    if not isinstance(data, dict):
        raise GeminiUsageError("Antigravity (`agy usage --json`) did not return valid JSON.")

    status = data.get("status")
    if isinstance(status, str) and status.upper() not in ("SUCCESS", "OK"):
        detail = _extract_agy_error(data) or f"status {status}"
        raise GeminiUsageError(f"Antigravity usage failed: {detail}")

    return data


def _format_antigravity_window_label(window: str | None, name: str | None, bucket_id: str) -> str:
    low = (window or "").strip().lower()
    if low in ("5h", "5hr", "five_hour", "5_hour"):
        return "5h"
    if low in ("weekly", "7d", "week", "seven_day"):
        return "7d"
    if low in ("daily", "24h", "1d", "day"):
        return "24h"
    if low:
        return window.strip() if window else low
    if name:
        cleaned = name.strip()
        for suffix in (" Limit Remaining", " Remaining", " Limit"):
            if cleaned.lower().endswith(suffix.lower()):
                cleaned = cleaned[: -len(suffix)].strip()
        if cleaned.lower() in ("five hour", "5 hour", "5-hour"):
            return "5h"
        if cleaned.lower() in ("weekly", "week", "7 day", "7-day"):
            return "7d"
        if cleaned:
            return cleaned
    return bucket_id


def _antigravity_window_order(window: str | None, label: str) -> int:
    low = (window or label).strip().lower()
    if low in ("5h", "5hr", "five_hour", "5_hour"):
        return 0
    if low in ("daily", "24h", "1d", "day"):
        return 1
    if low in ("weekly", "7d", "week", "seven_day"):
        return 2
    return 3


def parse_antigravity_usage(
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> GeminiUsage:
    """Turn the ``agy usage --json`` response into :class:`GeminiUsage`."""
    now = time.time() if now is None else now

    command_obj = payload.get("command")
    data = command_obj.get("data") if isinstance(command_obj, dict) else None
    if not isinstance(data, dict):
        data = payload

    email: str | None = None
    for container in (data, payload):
        raw_email = container.get("email") if isinstance(container, dict) else None
        if isinstance(raw_email, str) and raw_email.strip():
            email = raw_email.strip()
            break

    plan: str | None = None
    for container in (data, payload):
        if not isinstance(container, dict):
            continue
        for key in ("plan", "tier"):
            raw_plan = container.get(key)
            if isinstance(raw_plan, str) and raw_plan.strip():
                plan = raw_plan.strip()
                break
        if plan:
            break

    buckets: list[QuotaBucket] = []
    for raw_group in data.get("groups") or []:
        if not isinstance(raw_group, dict):
            continue
        raw_group_name = raw_group.get("name")
        group_name = (
            raw_group_name.strip()
            if isinstance(raw_group_name, str) and raw_group_name.strip()
            else None
        )
        group_buckets: list[QuotaBucket] = []
        for idx, raw_bucket in enumerate(raw_group.get("buckets") or []):
            if not isinstance(raw_bucket, dict):
                continue
            rem = raw_bucket.get("remaining_fraction")
            if rem is None:
                rem = raw_bucket.get("remainingFraction")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)):
                continue
            raw_window = raw_bucket.get("window")
            window = (
                raw_window.strip()
                if isinstance(raw_window, str) and raw_window.strip()
                else None
            )
            raw_name = raw_bucket.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
            raw_id = raw_bucket.get("id")
            bucket_id = (
                raw_id.strip()
                if isinstance(raw_id, str) and raw_id.strip()
                else f"{group_name or 'group'}-{window or idx}"
            )
            frac = max(0.0, min(1.0, float(rem)))
            used_pct = round((1.0 - frac) * 100.0, 1)
            reset_raw = raw_bucket.get("reset_time")
            if reset_raw is None:
                reset_raw = raw_bucket.get("resetTime")
            reset_at = _parse_iso_ts(reset_raw)
            # Antigravity emits Unix epoch 0 (1970-01-01T00:00:00Z) for untouched buckets.
            if reset_at is not None and reset_at <= 0:
                reset_at = None
            label = _format_antigravity_window_label(window, name, bucket_id)
            group_buckets.append(
                QuotaBucket(
                    model_id=bucket_id,
                    label=label,
                    used_percent=used_pct,
                    remaining_fraction=frac,
                    reset_at=reset_at,
                    token_type=None,
                    group=group_name,
                    window=window,
                )
            )
        # Put 5h before 7d within each group to match Claude and ChatGPT.
        group_buckets.sort(key=lambda b: _antigravity_window_order(b.window, b.label))
        buckets.extend(group_buckets)

    return GeminiUsage(
        email=email,
        plan=plan,
        project_id=None,
        buckets=buckets,
        fetched_at=now,
        provider="antigravity",
    )


def get_antigravity_usage(
    *,
    agy_path: str | Path | None = None,
    timeout_s: float = 20.0,
    runner: Callable[..., Any] | None = None,
) -> GeminiUsage:
    """Fetch and parse quota from Antigravity CLI (``agy usage --json``)."""
    payload = fetch_antigravity_payload(
        agy_path=agy_path, timeout_s=timeout_s, runner=runner
    )
    return parse_antigravity_usage(payload)


# ---------------------------------------------------------------- legacy Gemini CLI credentials


def gemini_home() -> Path:
    """``$GEMINI_CLI_HOME/.gemini`` when set, else ``~/.gemini``."""
    env = os.environ.get("GEMINI_CLI_HOME", "").strip()
    base = Path(env).expanduser() if env else Path.home()
    return base / ".gemini"


def _code_assist_base_url() -> str:
    endpoint = os.environ.get("CODE_ASSIST_ENDPOINT", "").strip() or DEFAULT_ENDPOINT
    version = os.environ.get("CODE_ASSIST_API_VERSION", "").strip() or DEFAULT_API_VERSION
    return f"{endpoint.rstrip('/')}/{version.strip('/')}"


def _jwt_claims(token: str | None) -> dict[str, Any]:
    """Decode a JWT payload without verifying it (display metadata only)."""
    if not token or token.count(".") < 2:
        return {}
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_epoch(value: Any) -> float | None:
    """Convert epoch seconds or milliseconds to epoch seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ts = float(value)
    if ts <= 0:
        return None
    # Google OAuth JS libraries store expiry_date / expiresAt in milliseconds.
    return ts / 1000.0 if ts > 1e11 else ts


def _read_google_account_email(base: Path) -> str | None:
    """Read the active Google account email from ``google_accounts.json``."""
    path = base / "google_accounts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        active = data.get("active")
        if isinstance(active, str) and active.strip():
            return active.strip()
    return None


def _read_macos_keychain() -> str | None:
    """Read Gemini CLI's OAuth JSON from the macOS Keychain, or None."""
    if sys.platform != "darwin":
        return None
    try:
        proc = spawn.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, ValueError, Exception):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    return raw or None


def _parse_token_blob(
    data: Any, *, email_hint: str | None, source: str
) -> GeminiAuth | None:
    """Extract :class:`GeminiAuth` from either Keychain or ``oauth_creds.json`` JSON."""
    if not isinstance(data, dict):
        return None
    # Keychain HybridTokenStorage nests under {"token": {"accessToken": ..., "expiresAt": ...}}.
    token_obj = data.get("token") if isinstance(data.get("token"), dict) else data
    access = token_obj.get("accessToken") or token_obj.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    expires_raw = (
        token_obj.get("expiresAt")
        if token_obj.get("expiresAt") is not None
        else token_obj.get("expiry_date")
    )
    if expires_raw is None:
        expires_raw = token_obj.get("expires_at")
    id_token = token_obj.get("idToken") or token_obj.get("id_token")
    id_email = _jwt_claims(id_token).get("email") if isinstance(id_token, str) else None
    email = email_hint or (id_email if isinstance(id_email, str) and id_email else None)
    return GeminiAuth(
        access_token=access.strip(),
        email=email,
        expires_at=_normalize_epoch(expires_raw),
        source=source,
    )


def load_gemini_auth(
    home: Path | None = None,
    *,
    keychain_reader: Callable[[], str | None] | None = None,
) -> GeminiAuth:
    """Load the legacy Gemini CLI OAuth login (Keychain on macOS, or ``oauth_creds.json``).

    When an explicit ``home`` directory is given without ``keychain_reader``,
    the OS Keychain is skipped so callers (and tests) inspect only that
    directory.
    """
    base = home or gemini_home()
    email_hint = _read_google_account_email(base)

    # 1. Keychain (macOS default for Gemini CLI's HybridTokenStorage).
    reader = keychain_reader if keychain_reader is not None else (
        _read_macos_keychain if home is None else None
    )
    if reader is not None:
        raw_kc = reader()
        if raw_kc:
            try:
                kc_data = json.loads(raw_kc)
            except ValueError:
                kc_data = None
            auth = _parse_token_blob(kc_data, email_hint=email_hint, source="keychain")
            if auth is not None:
                return auth

    # 2. Plain file store (~/.gemini/oauth_creds.json).
    oauth_path = base / "oauth_creds.json"
    if oauth_path.exists():
        try:
            raw = oauth_path.read_text(encoding="utf-8")
        except OSError as e:
            raise GeminiUsageError(f"Could not read {oauth_path}: {e}") from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise GeminiUsageError(f"{oauth_path} is not valid JSON") from None
        auth = _parse_token_blob(data, email_hint=email_hint, source=str(oauth_path))
        if auth is not None:
            return auth
        raise GeminiUsageError(
            f"{oauth_path} holds no Gemini access token. Sign in with `agy` first."
        )

    # 3. Encrypted file fallback notice.
    enc_path = base / "gemini-credentials.json"
    if enc_path.exists():
        raise GeminiUsageError(
            f"Gemini CLI stored encrypted credentials at {enc_path} instead of the "
            "macOS Keychain or oauth_creds.json, which cswap cannot decrypt."
        )

    raise GeminiUsageError(
        f"No Gemini CLI login found in {base}. Install Antigravity "
        "(https://antigravity.google) and sign in with `agy` first."
    )


# ---------------------------------------------------------------- legacy API calls


def _post_code_assist(
    method: str,
    body_obj: dict[str, Any],
    auth: GeminiAuth,
    *,
    timeout_s: float = 10.0,
    urlopen: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    url = f"{_code_assist_base_url()}:{method}"
    payload = json.dumps(body_obj).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {auth.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"claude-swap/{__version__}",
        },
    )
    opener = urlopen or urllib.request.urlopen
    try:
        with opener(req, timeout=timeout_s) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            hint = (
                "the access token has expired"
                if auth.is_expired()
                else "the access token was rejected"
            )
            raise GeminiUsageError(
                f"Gemini usage request failed (HTTP {e.code}): {hint}. "
                "Run `gemini` once so it refreshes its login, then retry."
            ) from None
        if e.code == 429:
            raise GeminiUsageError(
                "Gemini usage request was rate limited (HTTP 429); try again later."
            ) from None
        raise GeminiUsageError(f"Gemini usage request failed (HTTP {e.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise GeminiUsageError(
            f"Could not reach cloudcode-pa.googleapis.com: {reason}"
        ) from None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise GeminiUsageError("Gemini usage response was not JSON.") from None
    if not isinstance(data, dict):
        raise GeminiUsageError("Gemini usage response had an unexpected shape.")
    return data


def _extract_plan(load_resp: dict[str, Any]) -> str | None:
    """Pick a human-readable tier/plan name from ``loadCodeAssist``."""
    for key in ("paidTier", "currentTier"):
        tier = load_resp.get(key)
        if not isinstance(tier, dict):
            continue
        name = tier.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
        tid = tier.get("id")
        if isinstance(tid, str) and tid.strip():
            cleaned = tid.strip()
            if cleaned.endswith("-tier"):
                cleaned = cleaned[:-5]
            return cleaned
    return None


def fetch_code_assist_info(
    auth: GeminiAuth,
    *,
    project_id: str | None = None,
    timeout_s: float = 10.0,
    urlopen: Callable[..., Any] | None = None,
) -> tuple[str | None, str | None]:
    """Call ``loadCodeAssist`` and return ``(project_id, plan)``."""
    env_project = (
        project_id
        or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        or os.environ.get("GOOGLE_CLOUD_PROJECT_ID", "").strip()
        or None
    )
    metadata: dict[str, Any] = {
        "ideType": "IDE_UNSPECIFIED",
        "platform": "PLATFORM_UNSPECIFIED",
        "pluginType": "GEMINI",
    }
    req_body: dict[str, Any] = {"metadata": metadata}
    if env_project:
        req_body["cloudaicompanionProject"] = env_project
        metadata["duetProject"] = env_project

    resp = _post_code_assist(
        "loadCodeAssist", req_body, auth, timeout_s=timeout_s, urlopen=urlopen
    )
    resolved_project = resp.get("cloudaicompanionProject")
    if isinstance(resolved_project, dict):
        resolved_project = resolved_project.get("id")
    if not isinstance(resolved_project, str) or not resolved_project.strip():
        resolved_project = env_project
    else:
        resolved_project = resolved_project.strip()
    return resolved_project, _extract_plan(resp)


def fetch_quota_payload(
    auth: GeminiAuth,
    project_id: str | None,
    *,
    timeout_s: float = 10.0,
    urlopen: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Call ``retrieveUserQuota`` for ``project_id``."""
    req_body: dict[str, Any] = {"project": project_id} if project_id else {}
    return _post_code_assist(
        "retrieveUserQuota", req_body, auth, timeout_s=timeout_s, urlopen=urlopen
    )


# ---------------------------------------------------------------- parsing


_VERSION_RE = re.compile(r"(\d+(?:\.\d+)?)")


def format_model_label(model_id: str) -> str:
    """Turn ``"gemini-2.5-pro"`` into ``"2.5 Pro"``, ``"gemini-3-flash-preview"`` into ``"3 Flash"``."""
    name = model_id.strip()
    if name.startswith("models/"):
        name = name[len("models/") :]
    if name.lower().startswith("gemini-"):
        name = name[len("gemini-") :]
    parts = [p for p in name.split("-") if p]
    # Drop trailing preview/experimental/date tags when other parts remain.
    while len(parts) > 1 and parts[-1].lower() in ("preview", "exp", "experimental", "latest"):
        parts.pop()
    # Collapse "flash" + "lite" into "Lite" for compact labels.
    lowered = [p.lower() for p in parts]
    if len(parts) >= 2 and lowered[-2:] == ["flash", "lite"]:
        parts = parts[:-2] + ["Lite"]
    formatted = [
        p if _VERSION_RE.fullmatch(p) else p.capitalize()
        for p in parts
    ]
    return " ".join(formatted) if formatted else model_id


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _bucket_sort_key(bucket: QuotaBucket) -> tuple[int, tuple[int, ...], str]:
    """Order Pro before Flash before Lite before others; newer versions first."""
    low = bucket.model_id.lower()
    if "lite" in low:
        tier = 2
    elif "flash" in low:
        tier = 1
    elif "pro" in low:
        tier = 0
    else:
        tier = 3
    m = _VERSION_RE.search(low)
    if m:
        ver = tuple(-int(x) for x in m.group(1).split("."))
    else:
        ver = (0,)
    return (tier, ver, low)


def parse_quota(
    payload: dict[str, Any],
    auth: GeminiAuth | None = None,
    *,
    plan: str | None = None,
    project_id: str | None = None,
    now: float | None = None,
) -> GeminiUsage:
    """Turn the legacy ``retrieveUserQuota`` response into :class:`GeminiUsage`."""
    now = time.time() if now is None else now
    by_model: dict[str, QuotaBucket] = {}

    for raw in payload.get("buckets") or []:
        if not isinstance(raw, dict):
            continue
        model_id = raw.get("modelId")
        rem = raw.get("remainingFraction")
        if (
            not isinstance(model_id, str)
            or not model_id.strip()
            or isinstance(rem, bool)
            or not isinstance(rem, (int, float))
        ):
            continue
        clean_id = model_id.strip()
        if clean_id.startswith("models/"):
            clean_id = clean_id[len("models/") :]
        frac = max(0.0, min(1.0, float(rem)))
        used_pct = round((1.0 - frac) * 100.0, 1)
        reset_at = _parse_iso_ts(raw.get("resetTime"))
        if reset_at is not None and reset_at <= 0:
            reset_at = None
        token_type = raw.get("tokenType")
        bucket = QuotaBucket(
            model_id=clean_id,
            label=format_model_label(clean_id),
            used_percent=used_pct,
            remaining_fraction=frac,
            reset_at=reset_at,
            token_type=token_type if isinstance(token_type, str) and token_type else None,
        )
        prev = by_model.get(clean_id)
        if prev is None or bucket.used_percent > prev.used_percent:
            by_model[clean_id] = bucket

    buckets = sorted(by_model.values(), key=_bucket_sort_key)
    return GeminiUsage(
        email=auth.email if auth else None,
        plan=plan,
        project_id=project_id,
        buckets=buckets,
        fetched_at=now,
        provider="gemini",
    )


def get_gemini_usage(
    home: Path | None = None,
    *,
    agy_path: str | Path | None = None,
    timeout_s: float = 20.0,
    urlopen: Callable[..., Any] | None = None,
    keychain_reader: Callable[[], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> GeminiUsage:
    """Fetch Antigravity quota (default) or legacy Gemini CLI quota.

    Uses Antigravity CLI (``agy usage --json``) whenever no explicit legacy
    ``home`` directory is given and ``agy`` is available (or ``agy_path`` /
    ``runner`` is explicitly passed). Falls back to legacy Gemini CLI OAuth
    credentials only when ``home`` is specified or ``agy`` is absent and legacy
    credentials exist.
    """
    use_antigravity = (
        agy_path is not None
        or runner is not None
        or (home is None and keychain_reader is None and urlopen is None and find_agy() is not None)
    )
    if use_antigravity:
        return get_antigravity_usage(
            agy_path=agy_path, timeout_s=timeout_s, runner=runner
        )

    # Legacy Gemini CLI fallback (explicit --gemini-home, tests, or machines without agy).
    if home is None and keychain_reader is None and urlopen is None:
        base = gemini_home()
        has_legacy = (
            (base / "oauth_creds.json").exists()
            or (base / "gemini-credentials.json").exists()
            or _read_macos_keychain() is not None
        )
        if not has_legacy:
            raise GeminiUsageError(
                "Antigravity CLI (`agy`) not found. Install Antigravity "
                "(https://antigravity.google) and sign in with `agy` first."
            )

    auth = load_gemini_auth(home, keychain_reader=keychain_reader)
    project_id, plan = fetch_code_assist_info(
        auth, timeout_s=min(timeout_s, 10.0), urlopen=urlopen
    )
    payload = fetch_quota_payload(
        auth, project_id, timeout_s=min(timeout_s, 10.0), urlopen=urlopen
    )
    return parse_quota(payload, auth, plan=plan, project_id=project_id)


# ---------------------------------------------------------------- rendering


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def grouped_buckets(usage: GeminiUsage) -> list[tuple[str, list[QuotaBucket]]]:
    """Group buckets by ``bucket.group`` in first-seen order, or ``[]`` if ungrouped."""
    if not any(b.group for b in usage.buckets):
        return []
    groups: list[tuple[str, list[QuotaBucket]]] = []
    index: dict[str, int] = {}
    for bucket in usage.buckets:
        name = bucket.group or "Quota"
        pos = index.get(name)
        if pos is None:
            index[name] = len(groups)
            groups.append((name, [bucket]))
        else:
            groups[pos][1].append(bucket)
    return groups


def primary_window_percents(usage: GeminiUsage) -> list[float]:
    """Primary group's window percentages (e.g. ``[5h, 7d]``) or ``[tightest]``."""
    groups = grouped_buckets(usage)
    if groups:
        chosen = next(
            (bs for name, bs in groups if "gemini" in name.lower()),
            groups[0][1],
        )
        return [b.used_percent for b in chosen[:2]]
    pct = tightest_percent(usage)
    return [pct] if pct is not None else []


def format_bucket_line(bucket: QuotaBucket, width: int = 10) -> str:
    """``"2.5 Pro:   18%   resets 12:00         in 4h 12m"``."""
    from claude_swap import oauth

    label = f"{bucket.label}:"
    body = f"{bucket.used_percent:>3.0f}%"
    if bucket.reset_at is not None:
        countdown, clock = oauth.format_reset(_iso(bucket.reset_at))
        body += f"   resets {clock:<12}  in {countdown}"
    return f"{label:<{width + 1}} {body}"


def format_usage_lines(usage: GeminiUsage) -> list[str]:
    """Plain-text lines (no colour) for the CLI and the menu bar."""
    if not usage.buckets:
        return ["no quota buckets reported for this account"]
    groups = grouped_buckets(usage)
    if groups:
        lines: list[str] = []
        width = max((len(b.label) for b in usage.buckets), default=2)
        for group_name, buckets in groups:
            if len(groups) > 1:
                lines.append(group_name)
                indent = "  "
            else:
                indent = ""
            for bucket in buckets:
                lines.append(f"{indent}{format_bucket_line(bucket, width)}")
        return lines
    width = max((len(b.label) for b in usage.buckets), default=6)
    return [format_bucket_line(b, width) for b in usage.buckets]


def tightest_percent(usage: GeminiUsage) -> float | None:
    """Highest used percentage across every bucket (for compact titles)."""
    pcts = [b.used_percent for b in usage.buckets]
    return max(pcts) if pcts else None
