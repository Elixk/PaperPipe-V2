"""Polling daemon with topic cadence and CARSI service-window task splitting."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from paperpipe.core.config import CarsiWindowConfig, PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import (
    CandidatePaper,
    PaperRecord,
    RunRecord,
    Topic,
    utc_now_iso,
)
from paperpipe.core.scheduler import CarsiWindowGuard
from paperpipe.sinks.base import BaseSink
from paperpipe.sinks.cropcanon_files import CropCanonFileSink, matches_title_keywords

logger = logging.getLogger(__name__)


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


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _to_iso_utc(dt: datetime | None) -> str:
    return _to_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


class DaemonTickReport(BaseModel):
    """Structured summary of one deterministic daemon polling tick."""

    ok: bool = True
    skipped_locked: bool = False
    timestamp: str
    carsi_window: dict[str, Any]
    oa_rss_screening_allowed: bool = True
    carsi_allowed: bool
    topics_checked: int = 0
    topics_due: list[str] = Field(default_factory=list)
    topics_executed: list[str] = Field(default_factory=list)
    oa_tasks_executed: int = 0
    carsi_tasks_executed: int = 0
    carsi_deferred: list[str] = Field(default_factory=list)
    deferred_resumed: list[str] = Field(default_factory=list)
    runs: list[dict[str, Any]] = Field(default_factory=list)
    deliveries: list[dict[str, Any]] = Field(default_factory=list)
    cropcanon_budget: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


@contextmanager
def _try_nonblocking_file_lock(lock_path: Path | None) -> Iterator[bool]:
    """Acquire an advisory non-blocking OS file lock across CLI/daemon processes."""
    if lock_path is None:
        yield True
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


DiscoverFn = Callable[[Topic], Sequence[CandidatePaper]]
ScreenFn = Callable[[Topic, Sequence[PaperRecord]], dict[str, tuple[float, bool, str, list[str]]]]
DownloadFn = Callable[[PaperRecord], bool | str]


class PaperPipeDaemon:
    """Periodic topic daemon obeying ``CarsiWindowGuard``.

    Outside the configured CARSI window (default 07:00-23:00 Asia/Shanghai), OA, RSS,
    metadata discovery, rule/LLM screening, and downstream syncing execute normally,
    while CARSI paywall download tasks are cleanly deferred to ``deferred_window``.
    """

    def __init__(
        self,
        db: PaperPipeDB,
        cfg: PaperPipeConfig | None = None,
        *,
        window_cfg: CarsiWindowConfig | None = None,
        poll_interval_sec: int = 300,
        download_limit: int = 10,
        discover_fn: DiscoverFn | None = None,
        screen_fn: ScreenFn | None = None,
        oa_download_fn: DownloadFn | None = None,
        carsi_download_fn: DownloadFn | None = None,
        sinks: list[BaseSink] | None = None,
        service: Any = None,
        cropcanon: CropCanonFileSink | Sequence[CropCanonFileSink] | None = None,
        lock_path: Path | None = None,
    ) -> None:
        self.db = db
        self.cfg = cfg
        eff_window_cfg = window_cfg or (cfg.institution.carsi_window if cfg else CarsiWindowConfig())
        self.guard = CarsiWindowGuard(eff_window_cfg)
        self.poll_interval_sec = max(1, int(poll_interval_sec))
        self.download_limit = max(1, int(download_limit))
        self.discover_fn = discover_fn
        self.screen_fn = screen_fn
        self.oa_download_fn = oa_download_fn
        self.carsi_download_fn = carsi_download_fn
        self.sinks = list(sinks or [])
        self.service = service
        if cropcanon is None:
            self.cropcanon_sinks: list[CropCanonFileSink] = []
        elif isinstance(cropcanon, CropCanonFileSink):
            self.cropcanon_sinks = [cropcanon]
        else:
            self.cropcanon_sinks = list(cropcanon)
        self.cropcanon: CropCanonFileSink | None = self.cropcanon_sinks[0] if self.cropcanon_sinks else None
        self.lock_path = lock_path

    def _get_last_topic_run(self, topic_slug: str) -> RunRecord | None:
        for run in self.db.list_runs(limit=500):
            if run.topic_slug == topic_slug:
                return run
        return None

    def is_topic_due(self, topic: Topic, now: datetime | None = None) -> bool:
        if not topic.enabled:
            return False
        last_run = self._get_last_topic_run(topic.slug)
        if last_run is None:
            return True
        started = _parse_iso_utc(last_run.started_at)
        if started is None:
            return True
        return (_to_utc(now) - started) >= timedelta(hours=topic.schedule_hours)

    def tick(
        self,
        *,
        now: datetime | None = None,
        force_all: bool = False,
        limit: int | None = None,
    ) -> DaemonTickReport:
        """Execute a single polling cycle deterministically for the given timestamp."""
        with _try_nonblocking_file_lock(self.lock_path) as acquired:
            if not acquired:
                win_status = self.guard.evaluate(now)
                carsi_status = self.guard.can_run_task("carsi", now)
                return DaemonTickReport(
                    ok=True,
                    skipped_locked=True,
                    timestamp=now.isoformat() if now is not None else utc_now_iso(),
                    carsi_window={
                        "allowed": win_status.allowed,
                        "current_local_time": win_status.current_local_time,
                        "window_label": win_status.window_label,
                        "timezone_name": win_status.timezone_name,
                        "next_open_at": win_status.next_open_at,
                        "reason": win_status.reason,
                    },
                    oa_rss_screening_allowed=True,
                    carsi_allowed=carsi_status.allowed,
                    stats=self.db.stats(),
                )
            return self._tick_locked(now=now, force_all=force_all, limit=limit)

    def _tick_locked(
        self,
        *,
        now: datetime | None = None,
        force_all: bool = False,
        limit: int | None = None,
    ) -> DaemonTickReport:
        eff_limit = self.download_limit if limit is None else max(0, int(limit))
        win_status = self.guard.evaluate(now)
        oa_status = self.guard.can_run_task("oa", now)
        carsi_status = self.guard.can_run_task("carsi", now)
        carsi_open = carsi_status.allowed

        topics = self.db.list_topics(enabled_only=True)
        cropcanon_by_topic = {s.topic: s for s in self.cropcanon_sinks}
        if cropcanon_by_topic:
            topics = [topic for topic in topics if topic.slug in cropcanon_by_topic]
        due_topics = [t for t in topics if force_all or self.is_topic_due(t, now=now)]
        due_slugs = [t.slug for t in due_topics]

        executed_topics: list[str] = []
        runs_summary: list[dict[str, Any]] = []
        oa_tasks_executed = 0
        carsi_tasks_executed = 0
        carsi_deferred: list[str] = []
        deferred_resumed: list[str] = []
        errors: list[str] = []

        if self.service is not None and hasattr(self.service, "run_topic"):
            for topic in due_topics:
                bound_sink = cropcanon_by_topic.get(topic.slug)
                try:
                    run_kwargs: dict[str, Any] = {}
                    if bound_sink is not None:
                        run_kwargs["allow_institutional"] = bound_sink.institutional
                        if bound_sink.title_keywords:
                            kws = bound_sink.title_keywords
                            run_kwargs["candidate_filter"] = lambda c, _kws=kws: matches_title_keywords(c.title, _kws)
                    run = self.service.run_topic(
                        topic.slug,
                        limit=eff_limit,
                        trigger="daemon",
                        sinks=self.sinks,
                        now=now,
                        **run_kwargs,
                    )
                    executed_topics.append(topic.slug)
                    runs_summary.append(run.model_dump())
                    if run.status == "failed":
                        errors.append(f"topic:{topic.slug}: failed")
                    elif run.summary.get("window_incomplete"):
                        errors.append(f"topic:{topic.slug}: window incomplete")
                except (RuntimeError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError) as exc:
                    errors.append(f"topic:{topic.slug}: {exc}")

            due_set = set(due_slugs)
            for bound_sink in self.cropcanon_sinks:
                if bound_sink.topic in due_set or not any(t.slug == bound_sink.topic for t in topics):
                    continue
                try:
                    resume_kwargs: dict[str, Any] = {
                        "limit": eff_limit,
                        "now": now,
                        "allow_institutional": bound_sink.institutional,
                    }
                    if bound_sink.title_keywords:
                        kws = bound_sink.title_keywords
                        resume_kwargs["title_filter"] = lambda p, _kws=kws: matches_title_keywords(p.title, _kws)
                    resumed = self.service.resume_topic_downloads(bound_sink.topic, **resume_kwargs)
                    for record in resumed:
                        if record.status == "archived":
                            deferred_resumed.append(record.canonical_id)
                        elif record.status == "deferred_window":
                            carsi_deferred.append(record.canonical_id)
                        elif record.status == "failed":
                            errors.append(f"download:{record.canonical_id}:{record.error_code}")
                except (RuntimeError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError) as exc:
                    errors.append(f"resume_topic_downloads:{bound_sink.topic}:{type(exc).__name__}")
            if carsi_open and hasattr(self.service, "process_deferred") and not self.cropcanon_sinks:
                try:
                    resumed = self.service.process_deferred(limit=eff_limit, sinks=self.sinks, now=now)
                    for item in resumed or []:
                        cid = item.get("canonical_id") if isinstance(item, dict) else str(item)
                        if cid:
                            deferred_resumed.append(str(cid))
                except (RuntimeError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError) as exc:
                    errors.append(f"process_deferred: {exc}")
        else:
            now_iso = _to_iso_utc(now) if now is not None else utc_now_iso()
            for topic in due_topics:
                run = RunRecord(
                    run_id=f"run_{uuid.uuid4().hex[:10]}",
                    topic_slug=topic.slug,
                    trigger="daemon",
                    status="running",
                    started_at=now_iso,
                )
                self.db.create_run(run)
                try:
                    # 1. Discovery / RSS (always allowed 24/7)
                    if self.discover_fn is not None and self.guard.can_run_task("discovery", now).allowed:
                        cands = list(self.discover_fn(topic))
                        run.discovered_count = len(cands)
                        for cand in cands:
                            rec, _ = self.db.upsert_candidate(cand, topic.slug)
                            if rec.status == "archived":
                                run.skipped_existing += 1

                    # 2. Screening (always allowed 24/7)
                    discovered_papers = self.db.list_papers(
                        topic_slug=topic.slug, status="discovered", limit=max(eff_limit * 3, 50)
                    )
                    if self.screen_fn is not None and discovered_papers and self.guard.can_run_task("screening", now).allowed:
                        decisions = self.screen_fn(topic, discovered_papers)
                        for p in discovered_papers:
                            dec = decisions.get(p.canonical_id)
                            if dec is not None:
                                score, keep, reason, tags = dec
                                self.db.update_screening(
                                    p.canonical_id,
                                    score=score,
                                    keep=keep,
                                    reason=reason,
                                    tags=tags,
                                )

                    # 3. Queued download routing (OA always open; CARSI gated by window)
                    ready_papers = self.db.list_papers(
                        topic_slug=topic.slug, status="queued", limit=eff_limit
                    )
                    if carsi_open:
                        deferred_for_topic = self.db.list_papers(
                            topic_slug=topic.slug, status="deferred_window", limit=eff_limit
                        )
                        seen_ids = {p.canonical_id for p in ready_papers}
                        for dp in deferred_for_topic:
                            if dp.canonical_id not in seen_ids:
                                ready_papers.append(dp)
                                seen_ids.add(dp.canonical_id)

                    run.screened_pass_count = len(ready_papers)
                    for paper in ready_papers[:eff_limit]:
                        was_deferred = paper.status == "deferred_window"
                        oa_ok = False
                        if self.oa_download_fn is not None and oa_status.allowed:
                            oa_tasks_executed += 1
                            res_oa = self.oa_download_fn(paper)
                            oa_ok = bool(res_oa)
                            if oa_ok:
                                ch = res_oa if isinstance(res_oa, str) else "oa_racing"
                                self.db.update_download_state(
                                    paper.canonical_id,
                                    status="archived",
                                    download_channel=ch,
                                )
                                run.downloaded_count += 1
                                self._push_sinks(paper.canonical_id)
                                if was_deferred:
                                    deferred_resumed.append(paper.canonical_id)
                                continue

                        # Needs institutional CARSI channel
                        if carsi_open:
                            if self.carsi_download_fn is not None:
                                carsi_tasks_executed += 1
                                res_c = self.carsi_download_fn(paper)
                                if res_c:
                                    ch = res_c if isinstance(res_c, str) else "carsi"
                                    self.db.update_download_state(
                                        paper.canonical_id,
                                        status="archived",
                                        download_channel=ch,
                                    )
                                    run.downloaded_count += 1
                                    self._push_sinks(paper.canonical_id)
                                    if was_deferred:
                                        deferred_resumed.append(paper.canonical_id)
                                else:
                                    self.db.update_download_state(
                                        paper.canonical_id,
                                        status="failed",
                                        download_channel="carsi",
                                        error_code="carsi_download_failed",
                                    )
                                    run.failed_count += 1
                        else:
                            self.db.update_download_state(
                                paper.canonical_id,
                                status="deferred_window",
                                download_channel="carsi",
                                error_code="outside_carsi_window",
                                error_detail=win_status.reason,
                            )
                            run.deferred_window_count += 1
                            if paper.canonical_id not in carsi_deferred:
                                carsi_deferred.append(paper.canonical_id)

                    run.status = "completed"
                    run.finished_at = now_iso
                    run.summary = {
                        "carsi_window": win_status.window_label,
                        "carsi_allowed": carsi_open,
                        "oa_tasks_executed": oa_tasks_executed,
                        "carsi_tasks_executed": carsi_tasks_executed,
                    }
                    self.db.finish_run(run)
                    executed_topics.append(topic.slug)
                    runs_summary.append(run.model_dump())
                except (RuntimeError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError) as exc:
                    run.status = "failed"
                    run.finished_at = now_iso
                    run.summary = {"error": str(exc)}
                    self.db.finish_run(run)
                    errors.append(f"topic:{topic.slug}: {exc}")

            # Outside due-topic runs, handle remaining deferred_window papers if window is open
            if carsi_open and self.carsi_download_fn is not None:
                remaining_deferred = self.db.list_papers(status="deferred_window", limit=eff_limit)
                for dp in remaining_deferred:
                    if dp.canonical_id in deferred_resumed:
                        continue
                    carsi_tasks_executed += 1
                    res_c = self.carsi_download_fn(dp)
                    if res_c:
                        ch = res_c if isinstance(res_c, str) else "carsi"
                        self.db.update_download_state(
                            dp.canonical_id,
                            status="archived",
                            download_channel=ch,
                        )
                        deferred_resumed.append(dp.canonical_id)
                        self._push_sinks(dp.canonical_id)

        deliveries = []
        budget_reports = []
        eff_ts = int(_to_utc(now).timestamp()) if now else None
        for cc_sink in self.cropcanon_sinks:
            # Poll after restarts and in between discovery runs; accepted documents only need GET.
            try:
                for item in cc_sink.drain(limit=eff_limit, now=eff_ts):
                    deliveries.append(item.model_dump())
                    if not item.ok and item.detail not in {"daily_limit", "oa_daily_limit", "delivery_paused"}:
                        errors.append(f"cropcanon:{item.canonical_id}:{item.detail}")
                if cc_sink.daily_cap > 0 or cc_sink.oa_daily_cap > 0:
                    budget_reports.append({"topic": cc_sink.topic, **cc_sink.budget_usage(eff_ts)})
            except (ValueError, OSError, httpx.HTTPError) as exc:
                errors.append(f"cropcanon:{cc_sink.topic}:{type(exc).__name__}")
        return DaemonTickReport(
            deliveries=deliveries,
            cropcanon_budget=budget_reports,
            ok=len(errors) == 0,
            timestamp=now.isoformat() if now is not None else utc_now_iso(),
            carsi_window={
                "allowed": win_status.allowed,
                "current_local_time": win_status.current_local_time,
                "window_label": win_status.window_label,
                "timezone_name": win_status.timezone_name,
                "next_open_at": win_status.next_open_at,
                "reason": win_status.reason,
            },
            oa_rss_screening_allowed=oa_status.allowed,
            carsi_allowed=carsi_open,
            topics_checked=len(topics),
            topics_due=due_slugs,
            topics_executed=executed_topics,
            oa_tasks_executed=oa_tasks_executed,
            carsi_tasks_executed=carsi_tasks_executed,
            carsi_deferred=carsi_deferred,
            deferred_resumed=deferred_resumed,
            runs=runs_summary,
            errors=errors,
            stats=self.db.stats(),
        )

    def _push_sinks(self, canonical_id: str) -> None:
        if not self.sinks:
            return
        paper = self.db.get_paper(canonical_id)
        if not paper:
            return
        for sink in self.sinks:
            try:
                res = sink.push(paper)
                if res.ok and res.status in ("synced", "ready"):
                    self.db.mark_synced(canonical_id, sink.name)
            except (RuntimeError, ValueError, TypeError, OSError, httpx.HTTPError) as exc:
                logger.warning("Sink %s push failed for %s: %s", sink.name, canonical_id, exc)
                continue

    def run_forever(
        self,
        *,
        stop_event: threading.Event | None = None,
        max_cycles: int | None = None,
        on_cycle: Callable[[DaemonTickReport], Any] | None = None,
    ) -> None:
        stop = stop_event or threading.Event()

        def _handle_signal(_signum: int, _frame: Any) -> None:
            stop.set()

        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _handle_signal)
                except (ValueError, OSError, AttributeError):
                    pass

        cycles = 0
        while not stop.is_set():
            report = self.tick()
            cycles += 1
            if on_cycle is not None:
                on_cycle(report)
            else:
                print(json.dumps(report.model_dump(), ensure_ascii=False), flush=True)
            if max_cycles is not None and cycles >= max_cycles:
                break
            stop.wait(timeout=self.poll_interval_sec)


__all__ = ["DaemonTickReport", "PaperPipeDaemon"]
