"""Operations health monitoring (publisher success rates, 2FA/auth backlog) & alert dispatchers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import smtplib
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import utc_now_iso


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class PublisherSuccessStats(BaseModel):
    publisher_id: str
    name: str
    category: str
    channel: str
    attempts: int
    successes: int
    no_entitlements: int
    auth_required: int
    failures: int
    success_rate: float
    last_status: str
    last_checked_at: str = ""
    healthy: bool = True


class HealthAlert(BaseModel):
    code: str
    severity: Literal["info", "warning", "critical"]
    title: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class HealthReport(BaseModel):
    generated_at: str
    overall_status: Literal["healthy", "degraded", "critical"]
    total_attempts: int = 0
    total_successes: int = 0
    overall_success_rate: float = 1.0
    pending_auth_count: int = 0
    pending_auth_by_channel: dict[str, int] = Field(default_factory=dict)
    stale_auth_count: int = 0
    publishers: list[PublisherSuccessStats] = Field(default_factory=list)
    unhealthy_publishers: list[str] = Field(default_factory=list)
    alerts: list[HealthAlert] = Field(default_factory=list)
    should_alert: bool = False


class AlertDispatchOutcome(BaseModel):
    channel: str
    ok: bool
    status_code: int | None = None
    detail: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


class OpsHealthMonitor:
    """Analyze publisher success rates, 2FA/session expiry backlog, and run health."""

    def __init__(
        self,
        db: PaperPipeDB,
        *,
        min_success_rate: float = 0.7,
        min_attempts_for_rate_alert: int = 3,
        max_pending_auth: int = 1,
        stale_auth_minutes: int = 60,
    ) -> None:
        self.db = db
        self.min_success_rate = min_success_rate
        self.min_attempts_for_rate_alert = min_attempts_for_rate_alert
        self.max_pending_auth = max_pending_auth
        self.stale_auth_minutes = stale_auth_minutes

    def evaluate(self, *, now: datetime | None = None) -> HealthReport:
        now_utc = (
            datetime.now(UTC)
            if now is None
            else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
        )

        pub_rows = self.db.list_publisher_health()
        pub_stats: list[PublisherSuccessStats] = []
        unhealthy_pubs: list[str] = []
        total_attempts = 0
        total_successes = 0

        for row in pub_rows:
            total_attempts += row.attempts
            total_successes += row.successes
            rate = round(row.successes / row.attempts, 4) if row.attempts > 0 else 1.0
            is_healthy = True
            if (
                row.attempts >= self.min_attempts_for_rate_alert
                and rate < self.min_success_rate
            ) or row.last_status in ("failed", "error", "needs_human_auth"):
                is_healthy = False
                unhealthy_pubs.append(row.publisher_id)

            pub_stats.append(
                PublisherSuccessStats(
                    publisher_id=row.publisher_id,
                    name=row.name,
                    category=row.category,
                    channel=row.channel,
                    attempts=row.attempts,
                    successes=row.successes,
                    no_entitlements=row.no_entitlements,
                    auth_required=row.auth_required,
                    failures=row.failures,
                    success_rate=rate,
                    last_status=row.last_status,
                    last_checked_at=row.last_checked_at,
                    healthy=is_healthy,
                )
            )

        overall_rate = round(total_successes / total_attempts, 4) if total_attempts > 0 else 1.0

        pending_tasks = self.db.list_auth_tasks(status="pending")
        in_progress_tasks = self.db.list_auth_tasks(status="in_progress")
        active_auth_tasks = [*pending_tasks, *in_progress_tasks]

        by_channel: dict[str, int] = {}
        stale_auth_count = 0
        for task in active_auth_tasks:
            by_channel[task.channel] = by_channel.get(task.channel, 0) + 1
            created = _parse_iso_utc(task.created_at)
            if created is not None:
                age_mins = (now_utc - created).total_seconds() / 60.0
                if age_mins >= self.stale_auth_minutes:
                    stale_auth_count += 1

        alerts: list[HealthAlert] = []

        if len(active_auth_tasks) >= self.max_pending_auth and active_auth_tasks:
            channels_str = ", ".join(f"{k}={v}" for k, v in sorted(by_channel.items()))
            severity: Literal["info", "warning", "critical"] = (
                "critical" if stale_auth_count > 0 or len(active_auth_tasks) >= 3 else "warning"
            )
            alerts.append(
                HealthAlert(
                    code="auth_backlog",
                    severity=severity,
                    title=f"Pending 2FA/Auth Takeover Tasks ({len(active_auth_tasks)})",
                    message=(
                        f"{len(active_auth_tasks)} institutional session/2FA task(s) awaiting human "
                        f"takeover ({channels_str}); stale={stale_auth_count}"
                    ),
                    details={
                        "pending_count": len(active_auth_tasks),
                        "by_channel": by_channel,
                        "stale_count": stale_auth_count,
                        "task_ids": [t.task_id for t in active_auth_tasks[:10]],
                    },
                )
            )

        if unhealthy_pubs:
            alerts.append(
                HealthAlert(
                    code="low_publisher_success_rate",
                    severity="critical" if overall_rate < 0.5 and total_attempts >= 3 else "warning",
                    title=f"Degraded Publisher Channels ({len(unhealthy_pubs)})",
                    message=(
                        f"Publisher(s) degraded: {', '.join(unhealthy_pubs)}; "
                        f"overall_success_rate={overall_rate:.1%}"
                    ),
                    details={
                        "unhealthy_publishers": unhealthy_pubs,
                        "overall_success_rate": overall_rate,
                    },
                )
            )

        failed_runs = [r for r in self.db.list_runs(limit=10) if r.status == "failed"]
        if failed_runs:
            alerts.append(
                HealthAlert(
                    code="recent_run_failures",
                    severity="warning",
                    title=f"Recent Failed Pipeline Runs ({len(failed_runs)})",
                    message=f"{len(failed_runs)} of last 10 runs failed",
                    details={"run_ids": [r.run_id for r in failed_runs]},
                )
            )

        overall_status: Literal["healthy", "degraded", "critical"] = "healthy"
        if any(a.severity == "critical" for a in alerts):
            overall_status = "critical"
        elif alerts:
            overall_status = "degraded"

        return HealthReport(
            generated_at=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            overall_status=overall_status,
            total_attempts=total_attempts,
            total_successes=total_successes,
            overall_success_rate=overall_rate,
            pending_auth_count=len(active_auth_tasks),
            pending_auth_by_channel=by_channel,
            stale_auth_count=stale_auth_count,
            publishers=pub_stats,
            unhealthy_publishers=unhealthy_pubs,
            alerts=alerts,
            should_alert=len(alerts) > 0,
        )

    def summarize(self, *, now: datetime | None = None) -> HealthReport:
        return self.evaluate(now=now)


class AlertDispatcher:
    """Format and dispatch operational alerts across Webhook, Feishu, WeCom, and Email."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        timeout_sec: float = 15.0,
    ) -> None:
        self._client = client
        self.timeout_sec = timeout_sec

    @staticmethod
    def _normalize_report_text(
        report: HealthReport | HealthAlert | str, *, title: str = ""
    ) -> tuple[str, str, str, dict[str, Any]]:
        if isinstance(report, HealthReport):
            eff_title = title or f"PaperPipe Ops Health [{report.overall_status.upper()}]"
            lines = [
                f"**Overall Status**: `{report.overall_status}`",
                f"**Publisher Success Rate**: {report.overall_success_rate:.1%} ({report.total_successes}/{report.total_attempts})",
                f"**Pending 2FA / Auth Backlog**: {report.pending_auth_count} (stale={report.stale_auth_count})",
            ]
            if report.unhealthy_publishers:
                lines.append(f"**Degraded Publishers**: {', '.join(report.unhealthy_publishers)}")
            for a in report.alerts:
                lines.append(f"- [{a.severity.upper()}] **{a.title}**: {a.message}")
            severity = report.overall_status
            meta = report.model_dump()
            return eff_title, "\n".join(lines), severity, meta

        if isinstance(report, HealthAlert):
            eff_title = title or f"PaperPipe Alert [{report.severity.upper()}]: {report.title}"
            body = f"**Code**: `{report.code}`\n**Severity**: `{report.severity}`\n**Detail**: {report.message}"
            return eff_title, body, report.severity, report.model_dump()

        eff_title = title or "PaperPipe Ops Alert"
        return eff_title, str(report), "warning", {"message": str(report)}

    def format_webhook_payload(
        self, report: HealthReport | HealthAlert | str, *, title: str = ""
    ) -> dict[str, Any]:
        eff_title, text, severity, meta = self._normalize_report_text(report, title=title)
        return {
            "event": "paperpipe.ops.alert",
            "title": eff_title,
            "severity": severity,
            "summary": text,
            "timestamp": utc_now_iso(),
            "data": meta,
        }

    def format_feishu_payload(
        self,
        report: HealthReport | HealthAlert | str,
        *,
        title: str = "",
        secret: str = "",
        timestamp_sec: int | None = None,
    ) -> dict[str, Any]:
        """Build a Feishu (Lark) custom bot interactive card payload."""
        eff_title, md_text, severity, _ = self._normalize_report_text(report, title=title)
        template = "red" if severity in ("critical", "error") else ("orange" if severity in ("degraded", "warning") else "blue")
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": template,
                    "title": {"tag": "plain_text", "content": eff_title},
                },
                "elements": [
                    {"tag": "markdown", "content": md_text},
                ],
            },
        }
        if secret.strip():
            ts = str(timestamp_sec if timestamp_sec is not None else int(time.time()))
            string_to_sign = f"{ts}\n{secret.strip()}"
            hmac_code = hmac.new(
                string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
            ).digest()
            payload["timestamp"] = ts
            payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
        return payload

    def format_wecom_payload(
        self, report: HealthReport | HealthAlert | str, *, title: str = ""
    ) -> dict[str, Any]:
        """Build a WeCom (Enterprise WeChat) group bot markdown payload."""
        eff_title, md_text, _, _ = self._normalize_report_text(report, title=title)
        return {
            "msgtype": "markdown",
            "markdown": {
                "content": f"### {eff_title}\n{md_text}",
            },
        }

    def format_email_message(
        self,
        report: HealthReport | HealthAlert | str,
        *,
        sender: str,
        recipients: Sequence[str],
        subject: str = "",
    ) -> EmailMessage:
        eff_title, md_text, _, _ = self._normalize_report_text(report, title=subject)
        msg = EmailMessage()
        msg["Subject"] = subject or eff_title
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)
        msg.set_content(f"{eff_title}\n\n{md_text}\n", charset="utf-8")
        return msg

    def _post_json(
        self,
        channel: str,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        client: httpx.Client | None = None,
    ) -> AlertDispatchOutcome:
        clean_url = url.strip()
        if not clean_url:
            return AlertDispatchOutcome(
                channel=channel,
                ok=False,
                detail=f"{channel} webhook URL is empty",
                payload=payload,
            )

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        req_headers = {"Content-Type": "application/json", **(headers or {})}
        try:
            resp = active_client.post(clean_url, headers=req_headers, json=payload)
            resp.raise_for_status()
            return AlertDispatchOutcome(
                channel=channel,
                ok=True,
                status_code=resp.status_code,
                detail=f"HTTP {resp.status_code}",
                payload=payload,
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            return AlertDispatchOutcome(
                channel=channel,
                ok=False,
                detail=f"{channel} alert failed: {exc}",
                payload=payload,
            )
        finally:
            if owns_client:
                active_client.close()

    def send_webhook(
        self,
        url: str,
        report: HealthReport | HealthAlert | str,
        *,
        title: str = "",
        bearer_token: str = "",
        client: httpx.Client | None = None,
    ) -> AlertDispatchOutcome:
        payload = self.format_webhook_payload(report, title=title)
        headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token.strip() else {}
        return self._post_json("webhook", url, payload, headers=headers, client=client)

    def send_feishu(
        self,
        webhook_url: str,
        report: HealthReport | HealthAlert | str,
        *,
        title: str = "",
        secret: str = "",
        client: httpx.Client | None = None,
    ) -> AlertDispatchOutcome:
        payload = self.format_feishu_payload(report, title=title, secret=secret)
        return self._post_json("feishu", webhook_url, payload, client=client)

    def send_wecom(
        self,
        webhook_url: str,
        report: HealthReport | HealthAlert | str,
        *,
        title: str = "",
        client: httpx.Client | None = None,
    ) -> AlertDispatchOutcome:
        payload = self.format_wecom_payload(report, title=title)
        return self._post_json("wecom", webhook_url, payload, client=client)

    def send_email(
        self,
        report: HealthReport | HealthAlert | str,
        *,
        sender: str,
        recipients: Sequence[str],
        subject: str = "",
        smtp_host: str = "localhost",
        smtp_port: int = 25,
        username: str = "",
        password: str = "",
        use_tls: bool = False,
        smtp_sender: Callable[[EmailMessage], None] | None = None,
    ) -> AlertDispatchOutcome:
        if not recipients:
            return AlertDispatchOutcome(channel="email", ok=False, detail="No recipients provided")
        msg = self.format_email_message(
            report, sender=sender, recipients=recipients, subject=subject
        )
        try:
            if smtp_sender is not None:
                smtp_sender(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=self.timeout_sec) as smtp:
                    if use_tls:
                        smtp.starttls()
                    if username and password:
                        smtp.login(username, password)
                    smtp.send_message(msg)
            return AlertDispatchOutcome(
                channel="email",
                ok=True,
                detail=f"Sent to {len(recipients)} recipient(s)",
                payload={
                    "subject": str(msg["Subject"]),
                    "from": sender,
                    "to": list(recipients),
                },
            )
        except (smtplib.SMTPException, OSError, ValueError) as exc:
            return AlertDispatchOutcome(
                channel="email",
                ok=False,
                detail=f"email alert failed: {exc}",
            )


__all__ = [
    "AlertDispatchOutcome",
    "AlertDispatcher",
    "HealthAlert",
    "HealthReport",
    "OpsHealthMonitor",
    "PublisherSuccessStats",
]
