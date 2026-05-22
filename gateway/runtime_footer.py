"""Gateway runtime-metadata footer.

Renders a compact footer showing runtime state (model, context %, cwd) and
appends it to the FINAL message of an agent turn when enabled.  Off by default
to keep replies minimal.

Config (``~/.hermes/config.yaml``)::

    display:
      runtime_footer:
        enabled: true                       # off by default
        fields: [model, context_pct, cwd]   # order shown; drop any to hide

Per-platform overrides live under ``display.platforms.<platform>.runtime_footer``.
Users can toggle the global setting with ``/footer on|off`` from both the CLI
and any gateway platform.

The footer is appended to the final response text in ``gateway/run.py`` right
before returning the response to the adapter send path — so it only lands on
the final message a user sees, not on tool-progress updates or streaming
partials.  When streaming is on and the final text has already been delivered
piecemeal, the footer is sent as a separate trailing message via
``send_trailing_footer()``.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

_DEFAULT_FIELDS: tuple[str, ...] = ("model", "context_pct", "cwd")
_SEP = " · "
_ACCOUNT_USAGE_CACHE_TTL_SECONDS = 300.0
_ACCOUNT_USAGE_CACHE: dict[tuple[str, str, str], tuple[float, Any]] = {}


def _home_relative_cwd(cwd: str) -> str:
    """Return *cwd* with ``$HOME`` collapsed to ``~``.  Empty string if unset."""
    if not cwd:
        return ""
    try:
        home = os.path.expanduser("~")
        p = os.path.abspath(cwd)
        if home and (p == home or p.startswith(home + os.sep)):
            return "~" + p[len(home):]
        return p
    except Exception:
        return cwd


def _model_short(model: Optional[str]) -> str:
    """Drop ``vendor/`` prefix for readability (``openai/gpt-5.4`` → ``gpt-5.4``)."""
    if not model:
        return ""
    return model.rsplit("/", 1)[-1]


def _configured_model_value(user_config: dict[str, Any] | None, key: str) -> str:
    model_cfg = (user_config or {}).get("model") or {}
    value = model_cfg.get(key)
    return str(value or "").strip()


def _fetch_account_usage_cached(
    *,
    provider: str,
    base_url: str = "",
    api_key: str = "",
) -> Any:
    """Fetch account-usage data with a short cache so footers stay cheap."""
    normalized_provider = provider.strip().lower()
    if not normalized_provider:
        return None
    cache_key = (normalized_provider, base_url.strip(), api_key.strip())
    now = time.monotonic()
    cached = _ACCOUNT_USAGE_CACHE.get(cache_key)
    if cached and now - cached[0] < _ACCOUNT_USAGE_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        from agent.account_usage import fetch_account_usage

        snapshot = fetch_account_usage(
            normalized_provider,
            base_url=base_url or None,
            api_key=api_key or None,
        )
    except Exception:
        snapshot = None
    _ACCOUNT_USAGE_CACHE[cache_key] = (now, snapshot)
    return snapshot


def _format_reset_remaining(reset_at: Any) -> str:
    """Return a compact relative reset fragment for footer quota windows."""
    if not isinstance(reset_at, datetime):
        return ""
    dt = reset_at if reset_at.tzinfo else reset_at.replace(tzinfo=timezone.utc)
    seconds = int((dt - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return "곧 리셋"
    minutes = max(1, seconds // 60)
    hours, mins = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days > 0:
        if hours > 0:
            return f"{days}d {hours}h 후 리셋"
        return f"{days}d 후 리셋"
    if hours > 0:
        return f"{hours}h {mins}m 후 리셋"
    return f"{mins}m 후 리셋"


def _account_remaining_footer_value(
    field: str,
    *,
    user_config: dict[str, Any] | None,
) -> str:
    """Render compact account-limit fields for runtime_footer.

    Supported fields are intentionally explicit so typos keep failing closed:
    ``account_session_remaining`` and ``account_weekly_remaining``.
    """
    if field not in {"account_session_remaining", "account_weekly_remaining"}:
        return ""
    provider = _configured_model_value(user_config, "provider")
    if not provider:
        return ""
    snapshot = _fetch_account_usage_cached(
        provider=provider,
        base_url=_configured_model_value(user_config, "base_url"),
        api_key=_configured_model_value(user_config, "api_key"),
    )
    if not snapshot:
        return ""
    wanted = "week" if field == "account_weekly_remaining" else "session"
    for window in getattr(snapshot, "windows", ()) or ():
        label = str(getattr(window, "label", "") or "").strip()
        if wanted not in label.lower():
            continue
        used = getattr(window, "used_percent", None)
        if used is None:
            continue
        try:
            remaining = max(0, min(100, round(100 - float(used))))
        except (TypeError, ValueError):
            continue
        display_label = "주간" if wanted == "week" else "세션"
        rendered = f"{display_label} {remaining}% 남음"
        reset_remaining = _format_reset_remaining(getattr(window, "reset_at", None))
        if reset_remaining:
            rendered = f"{rendered} · {reset_remaining}"
        return rendered
    return ""


def resolve_footer_config(
    user_config: dict[str, Any] | None,
    platform_key: str | None = None,
) -> dict[str, Any]:
    """Resolve effective runtime-footer config for *platform_key*.

    Merge order (later wins):
        1. Built-in defaults (enabled=False)
        2. ``display.runtime_footer``
        3. ``display.platforms.<platform_key>.runtime_footer``
    """
    resolved = {"enabled": False, "fields": list(_DEFAULT_FIELDS)}
    cfg = (user_config or {}).get("display") or {}

    global_cfg = cfg.get("runtime_footer")
    if isinstance(global_cfg, dict):
        if "enabled" in global_cfg:
            resolved["enabled"] = bool(global_cfg.get("enabled"))
        if isinstance(global_cfg.get("fields"), list) and global_cfg["fields"]:
            resolved["fields"] = [str(f) for f in global_cfg["fields"]]

    if platform_key:
        platforms = cfg.get("platforms") or {}
        plat_cfg = platforms.get(platform_key)
        if isinstance(plat_cfg, dict):
            plat_footer = plat_cfg.get("runtime_footer")
            if isinstance(plat_footer, dict):
                if "enabled" in plat_footer:
                    resolved["enabled"] = bool(plat_footer.get("enabled"))
                if isinstance(plat_footer.get("fields"), list) and plat_footer["fields"]:
                    resolved["fields"] = [str(f) for f in plat_footer["fields"]]

    return resolved


def format_runtime_footer(
    *,
    model: Optional[str],
    context_tokens: int,
    context_length: Optional[int],
    cwd: Optional[str] = None,
    fields: Iterable[str] = _DEFAULT_FIELDS,
    user_config: dict[str, Any] | None = None,
) -> str:
    """Render the footer line, or return "" if no fields have data.

    Fields are skipped silently when their underlying data is missing — a
    partially-populated footer is better than a line with ``?%`` or empty slots.
    """
    parts: list[str] = []
    for field in fields:
        if field == "model":
            m = _model_short(model)
            if m:
                parts.append(m)
        elif field == "context_pct":
            if context_length and context_length > 0 and context_tokens >= 0:
                pct = max(0, min(100, round((context_tokens / context_length) * 100)))
                parts.append(f"{pct}%")
        elif field == "cwd":
            rel = _home_relative_cwd(cwd or os.environ.get("TERMINAL_CWD", ""))
            if rel:
                parts.append(rel)
        elif field in {"account_session_remaining", "account_weekly_remaining"}:
            account_value = _account_remaining_footer_value(field, user_config=user_config)
            if account_value:
                parts.append(account_value)
        # Unknown field names are silently ignored.

    if not parts:
        return ""
    return _SEP.join(parts)


def build_footer_line(
    *,
    user_config: dict[str, Any] | None,
    platform_key: str | None,
    model: Optional[str],
    context_tokens: int,
    context_length: Optional[int],
    cwd: Optional[str] = None,
) -> str:
    """Top-level entry point used by gateway/run.py.

    Returns the footer text (empty string when disabled or no data).  Callers
    append this to the final response themselves, preserving a single blank
    line of separation.
    """
    cfg = resolve_footer_config(user_config, platform_key)
    if not cfg.get("enabled"):
        return ""
    return format_runtime_footer(
        model=model,
        context_tokens=context_tokens,
        context_length=context_length,
        cwd=cwd,
        fields=cfg.get("fields") or _DEFAULT_FIELDS,
        user_config=user_config,
    )
