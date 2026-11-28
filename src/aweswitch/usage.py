"""Quota readers for aweswitch's official accounts.

Codex: the ChatGPT usage backend, read with the account's own OAuth token.
agy (Antigravity CLI): the CLI itself reports the quota (`agy -p /usage`).
This module never calls Google's endpoints with agy's token, which Google
has warned can get an account flagged.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import signal
import socket
import subprocess
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional


class UsageError(Exception):
    """Raised when quota retrieval or credential loading fails.

    Messages are user-actionable and never include credentials.
    """


def load_codex_credentials(
    runtime_path: pathlib.Path,
    fallback_blob: object,
) -> dict:
    """Load Codex credentials from a runtime ``auth.json`` or a fallback mapping.

    Preference order:
    1. ``runtime_path`` when it exists as a regular file.
    2. ``fallback_blob`` (opaque account credential mapping).

    Validates that ``tokens.access_token`` is a non-empty string.
    Returns a minimal safe mapping containing only the access token and an
    optional ``account_id``. Never writes files.
    """
    if runtime_path.exists() and runtime_path.is_file():
        try:
            raw: Any = json.loads(runtime_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise UsageError("Failed to read credentials file.") from exc
    else:
        raw = fallback_blob

    if not isinstance(raw, dict):
        raise UsageError("Credentials must be a JSON object.")

    tokens = raw.get("tokens")
    if not isinstance(tokens, dict):
        raise UsageError("Missing 'tokens' in credentials.")

    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise UsageError("Missing or empty 'tokens.access_token' in credentials.")

    result: Dict[str, str] = {"access_token": access_token.strip()}

    account_id = (
        tokens.get("account_id")
        or raw.get("account_id")
        or raw.get("ChatGPT-Account-Id")
    )
    if account_id and isinstance(account_id, str) and account_id.strip():
        result["account_id"] = account_id.strip()

    return result


_TOKEN_PROFILE_FIELDS = (
    "total_tokens",
    "lifetime_tokens",
    "peak_daily_tokens",
    "longest_running_turn_sec",
    "current_streak_days",
    "longest_streak_days",
    "daily_usage_buckets",
)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_window(data: Any) -> dict:
    if not isinstance(data, dict):
        return {}
    result = {}
    used = data.get("used_percent", data.get("used_percentage"))
    if _is_number(used):
        result["used_percentage"] = used
    reset_at = data.get(
        "reset_at", data.get("resets_at", data.get("reset_unix_timestamp")))
    if _is_number(reset_at):
        result["reset_unix_timestamp"] = int(reset_at)
    window_seconds = data.get("limit_window_seconds")
    if _is_number(window_seconds):
        result["window_minutes"] = int(window_seconds / 60)
    elif _is_number(data.get("window_minutes")):
        result["window_minutes"] = int(data["window_minutes"])
    return result


def _normalize_credits(data: Any):
    if _is_number(data):
        return data
    if not isinstance(data, dict):
        return None
    result = {}
    for key in ("has_credits", "unlimited", "balance"):
        value = data.get(key)
        if isinstance(value, bool) or _is_number(value):
            result[key] = value
    return result or None


def _normalize_token_profile(data: Any) -> dict:
    if not isinstance(data, dict):
        return {}
    result = {}
    for key in _TOKEN_PROFILE_FIELDS:
        value = data.get(key)
        if key == "daily_usage_buckets" and isinstance(value, list):
            buckets = []
            for bucket in value:
                if not isinstance(bucket, dict):
                    continue
                normalized = {
                    field: bucket[field]
                    for field in ("start_date", "tokens")
                    if field in bucket and isinstance(bucket[field], (str, int, float))
                }
                if normalized:
                    buckets.append(normalized)
            if buckets:
                result[key] = buckets
        elif _is_number(value):
            result[key] = value
    return result


def _normalize_usage_response(data: Any) -> dict:
    """Produce a stable normalized mapping from the raw usage payload.

    Raw upstream JSON is never returned directly. Fields are treated as
    optional and unknown keys are silently discarded.
    """
    if not isinstance(data, dict):
        return {}

    result: Dict[str, Any] = {}

    plan = data.get("plan_type", data.get("plan"))
    if isinstance(plan, str):
        result["plan"] = plan

    windows = {}
    rate_limit = data.get("rate_limit")
    if isinstance(rate_limit, dict):
        for label, field in (("primary", "primary_window"), ("secondary", "secondary_window")):
            window = _normalize_window(rate_limit.get(field))
            if window:
                windows[label] = window
    # Kept for compatibility with early backend responses and fixtures.
    quota_windows = data.get("quota_windows")
    if isinstance(quota_windows, dict):
        for label in ("primary", "secondary", "additional"):
            window = _normalize_window(quota_windows.get(label))
            if window:
                windows.setdefault(label, window)
    additional = data.get("additional_rate_limits")
    if isinstance(additional, list):
        for index, item in enumerate(additional, 1):
            if not isinstance(item, dict):
                continue
            label = item.get("limit_id") or item.get("name") or str(index)
            if not isinstance(label, str):
                label = str(index)
            nested = item.get("rate_limit") if isinstance(item.get("rate_limit"), dict) else item
            window = _normalize_window(nested.get("primary_window", nested))
            if window:
                windows[f"additional:{label}"] = window
    if windows:
        result["windows"] = windows

    credits = _normalize_credits(data.get("credits"))
    if credits is not None:
        result["credits"] = credits

    token_profile = _normalize_token_profile(data.get("token_profile"))
    if token_profile:
        result["token_profile"] = token_profile

    return result


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _request_usage_endpoint(
    url: str,
    headers: Dict[str, str],
    timeout: int = 10,
) -> dict:
    """Issue a GET request and return the parsed JSON body.

    Raises ``UsageError`` on any HTTP, network, timeout, or JSON error.
    The error message never contains credentials.
    """
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        raise UsageError(
            "HTTP error {} fetching quota data.".format(exc.code)
        ) from exc
    except (socket.timeout, TimeoutError):
        raise UsageError("Request timed out fetching quota data.") from None
    except (urllib.error.URLError, OSError):
        raise UsageError("Network error fetching quota data.") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise UsageError("Invalid JSON response from quota endpoint.") from None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_codex_usage(
    credentials: dict,
    get_json: Optional[Callable[[str, dict], dict]] = None,
) -> dict:
    """Fetch Codex quota usage from the official backend.

    Calls ``/backend-api/wham/usage`` and, best-effort,
    ``/backend-api/wham/profiles/me``.
    The profile call must not make a successful quota result fail.
    HTTP, network, timeout, and invalid-JSON errors become ``UsageError``
    without token leaks.

    Returns a normalized stable mapping with optional keys:
    ``plan``, ``windows``, ``credits``, ``token_profile``.
    """
    if not credentials.get("access_token"):
        raise UsageError("Missing 'access_token' in credentials.")

    headers = {
        "Authorization": "Bearer {}".format(credentials["access_token"]),
        "User-Agent": "codex-cli",
    }
    account_id = credentials.get("account_id")
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    usage_url = "https://chatgpt.com/backend-api/wham/usage"
    profile_url = "https://chatgpt.com/backend-api/wham/profiles/me"

    def _request(url: str) -> dict:
        if get_json is None:
            return _request_usage_endpoint(url, headers, timeout=10)
        return get_json(url, headers)

    # Primary usage endpoint — propagates errors so callers see them.
    usage_raw = _request(usage_url)
    if not isinstance(usage_raw, dict):
        usage_raw = {}
    result = _normalize_usage_response(usage_raw)

    # Best-effort profile fetch; failure must not undo a successful result.
    try:
        profile_raw = _request(profile_url)
    except Exception:
        pass
    else:
        if isinstance(profile_raw, dict) and "token_profile" not in result:
            token_profile = _normalize_token_profile(profile_raw.get("stats"))
            if token_profile:
                result["token_profile"] = token_profile

    return result


# ---------------------------------------------------------------------------
# agy (Antigravity CLI)
# ---------------------------------------------------------------------------
#
# agy reports its own quota: `agy --output-format json -p /usage` prints one
# JSON object whose command.data.groups[].buckets[] carry a remaining
# fraction and a reset time per model group (Gemini; Claude and GPT). The
# request to Google is agy's own; nothing here reads the token to call
# Google directly.

AGY_USAGE_ARGV = ["agy", "--output-format", "json", "-p", "/usage"]
AGY_USAGE_TIMEOUT_S = 45
# agy asks Google about a dozen times for one report (5-10 s, longer on a
# first start or behind a proxy); the plugin ships the same 45 s.
AGY_WINDOW_MINUTES = {"weekly": 10080, "5h": 300}
# Below this a reset time is not a real one: a group never used reports
# 1970-01-01T00:00:00Z.
AGY_EPOCH_RESET_S = 1_000_000_000
# An access token this close to its end is not renewed by a usage read: a
# renewal that fails there opens a Google sign-in in the browser, with
# nothing on screen to say why.
AGY_RENEW_GRACE_S = 120
# Where agy keeps a home's sign-in (the same file a launch reads).
AGY_TOKEN_RELATIVE = pathlib.Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_agy_time(value):
    """ISO-8601 time as an aware UTC datetime, or None when it does not parse."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def agy_signin_state(blob):
    """Whether agy may be run for a sign-in blob: one of
    ``ready``, ``renewable``, ``expiring``, ``dead`` or ``missing``.

    agy renews an expired access token itself when it has a refresh token.
    It is not run when the sign-in cannot work (agy would open a 60 s
    OAuth prompt) or when a renewal is due within the grace window (a
    failed renewal opens a browser sign-in).
    """
    if not isinstance(blob, dict) or not isinstance(blob.get("token"), dict):
        return "missing"
    token = blob["token"]
    access = token.get("access_token")
    refresh = token.get("refresh_token")
    if not isinstance(access, str) or not access.strip():
        return "dead"
    expiry = _parse_agy_time(token.get("expiry"))
    if expiry is None:
        return "dead"
    has_refresh = isinstance(refresh, str) and bool(refresh.strip())
    left = (expiry - _utcnow()).total_seconds()
    if left > AGY_RENEW_GRACE_S:
        return "ready"
    if not has_refresh:
        return "dead"
    return "renewable" if left <= 0 else "expiring"


def _agy_bucket_window(bucket):
    """Normalize one bucket into the shared window shape.

    agy gives a remaining fraction; the shared shape is used percentage.
    """
    if not isinstance(bucket, dict):
        return {}
    remaining = bucket.get("remaining_fraction")
    if not _is_number(remaining):
        return {}
    result = {"used_percentage": round((1.0 - float(remaining)) * 100.0, 2)}
    reset = _parse_agy_time(bucket.get("reset_time"))
    if reset is not None and reset.timestamp() > AGY_EPOCH_RESET_S:
        result["reset_unix_timestamp"] = int(reset.timestamp())
    minutes = AGY_WINDOW_MINUTES.get(bucket.get("window"))
    if minutes is not None:
        result["window_minutes"] = minutes
    return result


def _agy_model_list(description):
    """The model names in a group description, or None."""
    prefix = "Models within this group:"
    if not isinstance(description, str) or not description.startswith(prefix):
        return None
    return description[len(prefix):].strip() or None


def parse_agy_usage(payload):
    """Normalize agy's JSON usage report.

    Returns ``{"groups": [{"name", "models", "windows": {label: window}}]}``.
    Raises ``UsageError`` when agy reported an error or no usage data.
    """
    if not isinstance(payload, dict):
        raise UsageError("agy returned no usage data.")
    if payload.get("status") == "ERROR" or payload.get("error"):
        error = payload.get("error")
        raise UsageError(_agy_error_text(error if isinstance(error, str) else ""))
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise UsageError("agy returned no usage data.")
    result = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        windows = {}
        for bucket in group["buckets"]:
            window = _agy_bucket_window(bucket)
            label = bucket.get("window") if isinstance(bucket, dict) else None
            if window and isinstance(label, str) and label:
                windows[label] = window
        if windows:
            result.append({
                "name": group.get("name") if isinstance(group.get("name"), str) else "Models",
                "models": _agy_model_list(group.get("description")),
                "windows": windows,
            })
    if not result:
        raise UsageError("agy returned no usage data.")
    return {"groups": result}


def _agy_error_text(error):
    """Turn agy's error into what the user can act on."""
    text = error.strip()
    lowered = text.lower()
    if "authentication" in lowered or "sign in" in lowered or "login" in lowered:
        return "agy sign-in expired. Sign in again: aweswitch account login agy <name>"
    if "not currently available in your location" in lowered:
        return "agy reports the usage quota is not available in this region."
    return text or "agy failed to report usage."


def _run_agy_usage(home, run):
    """Run agy's usage report under HOME and return its parsed JSON.

    ``run`` is ``subprocess.Popen``. agy starts in a session of its own so
    that, if it has to be killed on a timeout, the updater it forks in the
    background goes with it.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    if os.name == "nt":
        env["USERPROFILE"] = str(home)
    # Several agy instances run side by side and each would update the one
    # binary under the others; the user's own value wins.
    env.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
    try:
        proc = run(
            AGY_USAGE_ARGV,
            env=env,
            cwd=str(home),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise UsageError("agy not found. Install it, or put it on PATH.") from None
    except OSError as exc:
        raise UsageError(f"failed to run agy: {exc}") from None
    try:
        stdout, stderr = proc.communicate(timeout=AGY_USAGE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        raise UsageError(
            f"agy did not answer in {AGY_USAGE_TIMEOUT_S}s (slow network or proxy?)."
        ) from None
    except OSError as exc:
        _kill_process_group(proc)
        raise UsageError(f"failed to run agy: {exc}") from None
    return _decode_agy_output(proc.returncode, stdout, stderr)


def _kill_process_group(proc):
    """Kill agy and what it forked, best effort.

    agy forks a background updater that outlives it. Both are in the
    session agy started with, so the whole group is what goes.
    """
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.communicate(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _decode_agy_output(returncode, stdout, stderr):
    """agy's JSON object from its stdout, or a UsageError saying what went wrong."""
    stdout = (stdout or "").strip()
    stderr = (stderr or "").strip()
    payload = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
    if isinstance(payload, dict):
        if payload.get("status") == "ERROR" or payload.get("error"):
            raise UsageError(_agy_error_text(str(payload.get("error") or "")))
        return payload
    if returncode != 0:
        first = next((line.strip() for line in stderr.splitlines() if line.strip()), "")
        if not first:
            first = next((line.strip() for line in stdout.splitlines() if line.strip()), "")
        raise UsageError(_agy_error_text(first or f"agy exited with code {returncode}."))
    raise UsageError("agy returned no usage data.")


def fetch_agy_usage(account_home, token=None, run=None):
    """Fetch an agy account's quota by running agy's own usage report.

    ``account_home`` is the account's private HOME, the same one a launch
    sets. ``token`` is the sign-in blob agy keeps there; when None it is
    read from the account's token file. agy is not run when the sign-in
    cannot work or is about to be renewed (see ``agy_signin_state``).
    """
    if run is None:
        run = subprocess.Popen
    if token is None:
        token = _read_agy_token_file(account_home)
    state = agy_signin_state(token)
    if state == "missing":
        raise UsageError(
            "no agy sign-in for this account. Sign in: aweswitch account login agy <name>"
        )
    if state == "dead":
        raise UsageError(
            "agy sign-in expired and cannot be renewed. Sign in again: aweswitch account login agy <name>"
        )
    if state == "expiring":
        raise UsageError(
            "agy sign-in is due to be renewed; agy renews it on the account's next chat. "
            "Run usage again after that."
        )
    return parse_agy_usage(_run_agy_usage(account_home, run))


def _read_agy_token_file(home):
    try:
        data = json.loads((pathlib.Path(home) / AGY_TOKEN_RELATIVE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
