"""Failure classification and bounded retry-delay helpers.

Pure-Python MIT module adapted from MIT ``instsci-v0.2.0/instsci/retry_policy.py``.
Separates transient network/rate-limit errors from human-action (2FA/CAPTCHA) and
access-denied (no institutional entitlement) verdicts so retries never spam portals.
"""

from __future__ import annotations

from email.utils import parsedate_to_datetime
from time import time
from typing import Literal

FailureCategory = Literal["transient", "human_action", "access_denied", "attention_required"]

HTTP_RETRY_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
BROWSER_RETRY_COOLDOWN_SEC = 30
BROWSER_RETRY_INTERVAL_SEC = 5

TRANSIENT_REASONS: frozenset[str] = frozenset(
    {
        "pdf_not_captured",
        "navigation_error",
        "network_error",
        "timeout",
        "rate_limited",
        "publisher_temporarily_unavailable",
        "http_408",
        "http_429",
        "http_500",
        "http_502",
        "http_503",
        "http_504",
        "request_error",
    }
)

HUMAN_ACTION_REASONS: frozenset[str] = frozenset(
    {
        "sso_required",
        "auth_required",
        "reauth_required",
        "sso_redirect_stalled",
        "captcha_required",
        "challenge_or_viewer_timeout",
        "needs_human_auth",
        "cloudflare_or_bot_challenge",
        "idp_login_or_2fa_required",
        "wayf_institution_selection_required",
        "wayf_chooser_loop",
    }
)

ACCESS_DENIED_REASONS: frozenset[str] = frozenset(
    {
        "institution_pdf_entitlement_missing",
        "not_entitled",
        "access_denied",
        "no_entitlement",
        "browser_no_entitlement",
        "gxu_discontinued_2026",
    }
)


def is_retryable_status(status_code: int) -> bool:
    """Return True when an HTTP status code is safe for bounded transient retry."""
    return int(status_code or 0) in HTTP_RETRY_STATUSES


def classify_failure(reason: str, status: str = "") -> FailureCategory:
    """Classify a download failure so access/auth blocks stay out of automatic retries."""
    norm_reason = str(reason or "").strip().lower()
    norm_status = str(status or "").strip().lower()

    if norm_reason in HUMAN_ACTION_REASONS or norm_status in HUMAN_ACTION_REASONS:
        return "human_action"
    if norm_reason in ACCESS_DENIED_REASONS or norm_status in ACCESS_DENIED_REASONS:
        return "access_denied"
    if norm_reason.startswith("gxu_discontinued"):
        return "access_denied"
    if norm_reason in TRANSIENT_REASONS or norm_status in TRANSIENT_REASONS:
        return "transient"
    head = norm_reason.split(":", 1)[0]
    if head in {"timeouterror", "connecttimeout", "readtimeout", "connectionerror", "browser_nav_error"}:
        return "transient"
    return "attention_required"


def parse_retry_after_seconds(
    value: str | None,
    *,
    max_delay: float = 60.0,
    now_epoch: float | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date) clamped to ``max_delay``."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs >= 0:
            return min(max_delay, secs)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        now = time() if now_epoch is None else now_epoch
        delay = max(0.0, dt.timestamp() - now)
        return min(max_delay, delay)
    except Exception:
        return None


__all__ = [
    "ACCESS_DENIED_REASONS",
    "BROWSER_RETRY_COOLDOWN_SEC",
    "BROWSER_RETRY_INTERVAL_SEC",
    "FailureCategory",
    "HTTP_RETRY_STATUSES",
    "HUMAN_ACTION_REASONS",
    "TRANSIENT_REASONS",
    "classify_failure",
    "is_retryable_status",
    "parse_retry_after_seconds",
]
