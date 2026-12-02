"""CARSI service window guard and schedule dispatcher for PaperPipe-V2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import CarsiWindowConfig


@dataclass(frozen=True)
class WindowStatus:
    allowed: bool
    current_local_time: str
    window_label: str
    timezone_name: str
    next_open_at: str = ""
    reason: str = ""


class CarsiWindowGuard:
    """Enforces institutional CARSI operating hours (default 07:00-23:00 Asia/Shanghai).

    Outside the window, OA / preprint / RSS / metadata / LLM screening jobs proceed normally,
    while CARSI paywall jobs are cleanly deferred instead of wasting retries or locking sessions.
    """

    def __init__(self, cfg: CarsiWindowConfig | None = None) -> None:
        self.cfg = cfg or CarsiWindowConfig()

    def _get_tz(self) -> timezone | ZoneInfo:
        try:
            return ZoneInfo(self.cfg.timezone_name)
        except Exception:
            if self.cfg.timezone_name in ("Asia/Shanghai", "PRC", "CST"):
                return timezone(timedelta(hours=8))
            return timezone.utc

    def evaluate(self, now: datetime | None = None) -> WindowStatus:
        tz = self._get_tz()
        if now is None:
            local_now = datetime.now(tz)
        elif now.tzinfo is None:
            local_now = now.replace(tzinfo=tz)
        else:
            local_now = now.astimezone(tz)

        window_label = (
            f"{self.cfg.start_hour:02d}:{self.cfg.start_minute:02d}-"
            f"{self.cfg.end_hour:02d}:{self.cfg.end_minute:02d}"
        )
        if not self.cfg.enabled:
            return WindowStatus(
                allowed=True,
                current_local_time=local_now.isoformat(),
                window_label=window_label,
                timezone_name=self.cfg.timezone_name,
                reason="window_guard_disabled",
            )

        start_mins = self.cfg.start_hour * 60 + self.cfg.start_minute
        end_mins = self.cfg.end_hour * 60 + self.cfg.end_minute
        cur_mins = local_now.hour * 60 + local_now.minute

        if start_mins <= end_mins:
            in_window = start_mins <= cur_mins < end_mins
        else:
            # Overnight wrap window support
            in_window = cur_mins >= start_mins or cur_mins < end_mins

        if in_window:
            return WindowStatus(
                allowed=True,
                current_local_time=local_now.isoformat(),
                window_label=window_label,
                timezone_name=self.cfg.timezone_name,
                reason="within_carsi_window",
            )

        # Compute next opening timestamp
        candidate_open = local_now.replace(
            hour=self.cfg.start_hour,
            minute=self.cfg.start_minute,
            second=0,
            microsecond=0,
        )
        if candidate_open <= local_now:
            candidate_open = candidate_open + timedelta(days=1)

        return WindowStatus(
            allowed=False,
            current_local_time=local_now.isoformat(),
            window_label=window_label,
            timezone_name=self.cfg.timezone_name,
            next_open_at=candidate_open.isoformat(),
            reason=(
                f"CARSI service window is {window_label} ({self.cfg.timezone_name}); "
                f"deferred until {candidate_open.isoformat()}"
            ),
        )

    def can_run_task(self, task_kind: str, now: datetime | None = None) -> WindowStatus:
        """OA, preprint, RSS, metadata discovery, and LLM screening are always allowed 24/7."""
        always_open_kinds = {
            "oa",
            "preprint",
            "rss",
            "discovery",
            "screening",
            "parsing",
            "sync",
            "webvpn",
            "cnki_roaming",
        }
        if task_kind.lower() in always_open_kinds:
            st = self.evaluate(now)
            return WindowStatus(
                allowed=True,
                current_local_time=st.current_local_time,
                window_label=st.window_label,
                timezone_name=st.timezone_name,
                reason=f"task_kind_{task_kind}_exempt_from_carsi_window",
            )
        return self.evaluate(now)
