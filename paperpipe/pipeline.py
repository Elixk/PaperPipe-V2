"""End-to-end PaperPipe-V2 service orchestrator (100% V1 compatible + V2 full capabilities)."""

from __future__ import annotations

from collections.abc import Callable
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .archive.archiver import PaperArchiver, import_v1_library
from .archive.exporters import (
    export_bibtex,
    export_csl_json,
    export_ris,
    export_zotero_json,
)
from .auth.browser_pool import find_chrome_executable, is_patchright_available
from .auth.federations.registry import FederationRegistry
from .auth.proxy import detect_system_proxy
from .auth.webvpn import load_webvpn_directory
from .core.config import PaperPipeConfig, load_config
from .core.db import PaperPipeDB
from .core.models import (
    CandidatePaper,
    DownloadOutcome,
    PaperRecord,
    RunRecord,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_chinese_text,
    utc_now_iso,
)
from .core.scheduler import CarsiWindowGuard
from .discovery.engine import DiscoveryEngine
from .discovery.metrics import JournalMetricsEngine
from .discovery.snowball import CitationSnowballer, SnowballResult
from .download.domestic_cn import load_gxu_carsi_cn_catalog
from .download.publishers.registry import default_registry
from .download.router import DownloadRouter
from .ops.health import OpsHealthMonitor
from .parsing.router import TieredParsingRouter
from .screening.llm import LLMScreener
from .screening.rules import RulePreFilter
from .sinks.base import BaseSink
from .sinks.cropcanon import CropCanonSink
from .sinks.cropcanon_files import CropCanonFileSink, load_cropcanon_targets
from .sinks.ragflow import RAGFlowSink

DOMESTIC_CN_MATRIX_ENTRIES = [
    {"id": "cnki", "name": "CNKI 中国知网 (三通道容错)", "channel": "carsi/webvpn/roaming", "domains": ["cnki.net", "fsso.cnki.net"], "doi_prefixes": ["10.13430"]},
    {"id": "cnki_data", "name": "CNKI 中国经济社会大数据研究平台", "channel": "carsi/webvpn", "domains": ["data.cnki.net"], "doi_prefixes": []},
    {"id": "wanfang", "name": "万方数据 (期刊/专利)", "channel": "carsi/webvpn", "domains": ["wanfangdata.com.cn"], "doi_prefixes": ["10.3969"]},
    {"id": "vip", "name": "维普中文期刊 (TLS 兼容)", "channel": "carsi/webvpn", "domains": ["cqvip.com"], "doi_prefixes": []},
    {"id": "chaoxing", "name": "超星发现 / 百链 / 读秀", "channel": "carsi", "domains": ["zhizhen.com", "blyun.com", "duxiu.com"], "doi_prefixes": []},
    {"id": "airiti", "name": "台湾学术文献数据库 Airiti", "channel": "carsi", "domains": ["airitilibrary.cn"], "doi_prefixes": []},
    {"id": "rdfybk", "name": "人大复印报刊资料全文库", "channel": "carsi", "domains": ["rdfybk.com"], "doi_prefixes": []},
    {"id": "pishu", "name": "皮书数据库", "channel": "carsi", "domains": ["pishu.com.cn"], "doi_prefixes": []},
    {"id": "cei", "name": "中经网系列 (产业/统计/专网)", "channel": "carsi", "domains": ["cei.cn", "cyk.cei.cn", "db.cei.cn"], "doi_prefixes": []},
    {"id": "patyee", "name": "壹专利检索分析数据库 (Patyee)", "channel": "carsi", "domains": ["patyee.com"], "doi_prefixes": []},
    {"id": "cn-editorial-templates", "name": "国内期刊通用采编直采 (玛格泰克/勤云/仁和/chndoi)", "channel": "direct", "domains": ["chndoi.org", "sciengine.com"], "doi_prefixes": ["10.12074", "10.1360"]},
]


class PaperPipeService:
    def __init__(
        self,
        cfg: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.cfg.ensure_dirs()
        self.db = PaperPipeDB(self.cfg.db_path)
        self.discovery = DiscoveryEngine(self.cfg, db=self.db, client=client)
        self.metrics_engine = JournalMetricsEngine(db=self.db, cfg=self.cfg, client=client)
        self.rule_filter = RulePreFilter(metrics_engine=self.metrics_engine)
        self.screener = LLMScreener(self.cfg.llm, client=client)
        self.router = DownloadRouter(self.cfg, self.db, client=client)
        self.parser_router = TieredParsingRouter(self.cfg.remote_parser, client=client)
        self.archiver = PaperArchiver(self.cfg.library_dir, parser_router=self.parser_router)
        self.snowballer = CitationSnowballer(db=self.db, mailto=self.cfg.unpaywall_email, client=client)
        self.window_guard = CarsiWindowGuard(self.cfg.institution.carsi_window)
        self.ops_monitor = OpsHealthMonitor(self.db)
        self._client = client

    def doctor(self, *, now: datetime | None = None) -> dict[str, Any]:
        pub_reg = default_registry()
        fed_reg = FederationRegistry()
        webvpn_schools = load_webvpn_directory()
        proxy_info = detect_system_proxy()
        win = self.window_guard.evaluate(now)
        tier_summary = pub_reg.tier_summary()
        intl_pub_count = len(pub_reg.list_all_profiles())
        cn_count = len(DOMESTIC_CN_MATRIX_ENTRIES)

        return {
            "ok": True,
            "service": "paperpipe",
            "version": __version__,
            "architecture": "pure_python_v2_mit",
            "node_required": False,
            "external_cli_required": False,
            "legal_only": self.cfg.legal_only,
            "institution": {
                "code": self.cfg.institution.code,
                "name": self.cfg.institution.name,
                "federation": self.cfg.institution.federation,
                "idp_entity_id": self.cfg.institution.idp_entity_id,
                "webvpn_host": self.cfg.institution.webvpn_host,
            },
            "carsi_window": {
                "allowed": win.allowed,
                "window_label": win.window_label,
                "timezone_name": win.timezone_name,
                "current_local_time": win.current_local_time,
                "next_open_at": win.next_open_at,
                "reason": win.reason,
            },
            "auth_isolation": {
                "carsi_profile_dir_name": self.cfg.carsi_profile_dir.name,
                "webvpn_profile_dir_name": self.cfg.webvpn_profile_dir.name,
                "carsi_profile_distinct_from_webvpn": (
                    self.cfg.carsi_profile_dir.resolve() != self.cfg.webvpn_profile_dir.resolve()
                ),
                "active_channel_lock": self.router.lock.active_status(),
            },
            "browser": {
                "patchright_installed": is_patchright_available(),
                "chrome_detected": find_chrome_executable() is not None,
                "warm_cdp_browser": (
                    {"source": cdp[0], "endpoint": cdp[1]}
                    if (cdp := self.router.browser_pool.resolve_cdp_url()) is not None
                    else None
                ),
                "carsi_profile_warm": self.router.browser_pool.has_warm_profile("carsi"),
            },
            "proxy": {
                "read_only": True,
                "enabled": proxy_info.has_proxy,
                "source": proxy_info.source,
                "http_proxy": proxy_info.http_proxy,
                "https_proxy": proxy_info.https_proxy,
                "socks_proxy": proxy_info.socks_proxy,
            },
            "counts": {
                "international_discovery_sources": len(self.discovery.intl_registry.list_sources()),
                "domestic_cn_discovery_sources": len(self.discovery.cn_registry.list_sources()),
                "legal_oa_sources": len(self.router.oa_engine.list_sources()),
                "international_publishers": intl_pub_count,
                "international_builtin_34": len(tier_summary.get("builtin_34", [])),
                "international_gxu_new_12": len(tier_summary.get("gxu_m2_new", [])),
                "domestic_cn_sources": cn_count,
                "total_publishers_and_cn": intl_pub_count + cn_count,
                "gxu_carsi_cn_catalog_entries": len(load_gxu_carsi_cn_catalog().get("databases", [])),
                "federations": len(fed_reg.list_federations()),
                "webvpn_universities": len(webvpn_schools),
            },
            "llm": {
                "base_url": self.cfg.llm.base_url,
                "model": self.cfg.llm.model,
                "api_key_available": bool(self.cfg.llm.resolve_api_key()),
            },
            "stats": self.db.stats(),
        }

    def auth_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Return live CARSI & WebVPN authentication status and discovered warm browsers."""
        carsi = self.router.carsi_broker.auth_status(now=now)
        webvpn_valid = self.router.webvpn_client.is_session_valid() if self.cfg.institution.webvpn_enabled else False
        return {
            "carsi": carsi,
            "webvpn": {
                "enabled": self.cfg.institution.webvpn_enabled,
                "host": self.cfg.institution.webvpn_host,
                "session_valid": webvpn_valid,
            },
            "active_lock": self.router.lock.active_status(),
        }

    def publisher_matrix(self) -> list[dict[str, Any]]:
        pub_reg = default_registry()
        health_map = {h.publisher_id: h for h in self.db.list_publisher_health()}
        items: list[dict[str, Any]] = []

        for meta in pub_reg.list_profile_metadata():
            key = meta["key"]
            h = health_map.get(key)
            cat = (
                "international_gxu_new"
                if meta.get("tier") == "gxu_m2_new"
                else "international_builtin"
            )
            items.append(
                {
                    "id": key,
                    "name": meta["name"],
                    "category": cat,
                    "channel": "carsi",
                    "domains": list(meta.get("base_domains", [])),
                    "doi_prefixes": list(meta.get("doi_prefixes", [])),
                    "attempts": h.attempts if h else 0,
                    "successes": h.successes if h else 0,
                    "no_entitlements": h.no_entitlements if h else 0,
                    "auth_required": h.auth_required if h else 0,
                    "failures": h.failures if h else 0,
                    "last_status": h.last_status if h else "untested",
                    "last_checked_at": h.last_checked_at if h else "",
                    "note": h.note if h else "",
                }
            )

        for cn in DOMESTIC_CN_MATRIX_ENTRIES:
            cid = str(cn["id"])
            h = health_map.get(cid)
            items.append(
                {
                    "id": cid,
                    "name": cn["name"],
                    "category": "domestic_cn",
                    "channel": cn["channel"],
                    "domains": list(cn["domains"]),
                    "doi_prefixes": list(cn["doi_prefixes"]),
                    "attempts": h.attempts if h else 0,
                    "successes": h.successes if h else 0,
                    "no_entitlements": h.no_entitlements if h else 0,
                    "auth_required": h.auth_required if h else 0,
                    "failures": h.failures if h else 0,
                    "last_status": h.last_status if h else "untested",
                    "last_checked_at": h.last_checked_at if h else "",
                    "note": h.note if h else "",
                }
            )
        return items

    def run_topic(
        self,
        topic_slug: str,
        *,
        limit: int = 10,
        skip_screening: bool = False,
        trigger: str = "manual",
        sinks: list[BaseSink] | None = None,
        allow_institutional: bool = True,
        now: datetime | None = None,
        candidate_filter: Callable[[CandidatePaper], bool] | None = None,
        screening_tags: list[str] | None = None,
    ) -> RunRecord:
        topic = self.db.get_topic(topic_slug)
        if not topic:
            raise ValueError(f"Topic not found: {topic_slug}")

        run = RunRecord(
            run_id=f"run_{uuid.uuid4().hex[:10]}",
            topic_slug=topic.slug,
            trigger=trigger,
            status="running",
        )
        if now is not None:
            stamp = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
            run.started_at = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.create_run(run)
        warnings: list[str] = []

        try:
            candidates, disc_warns = (self.discovery.discover_topic(topic, now=now)
                                      if topic.lookback_days else self.discovery.discover_topic(topic))
            warnings.extend(disc_warns)
            run.discovered_count = len(candidates)
            if candidate_filter is not None:
                candidates = [p for p in candidates if candidate_filter(p)]
            requires_rank = False
            if re.fullmatch(r"research-[a-f0-9]{32}", topic.slug):
                from .workbench import Workbench

                candidates, requires_rank = Workbench(self).retain_ranked_subscription(topic, candidates)
                if requires_rank and not candidates:
                    warnings.append("没有核验到符合订阅等级条件的论文")

            to_screen: list[PaperRecord] = []
            ready_queue: list[PaperRecord] = []

            for cand in candidates:
                rec, _is_new = self.db.upsert_candidate(cand, topic.slug)
                if rec.status == "archived":
                    run.skipped_existing += 1
                elif rec.status == "queued":
                    ready_queue.append(rec)
                elif (topic.lookback_days and rec.topic_slug == topic.slug and rec.status == "failed"
                      and rec.error_code == "oa_not_available" and (allow_institutional or rec.oa_url or rec.doi)):
                    # Requeue only on rediscovery, not every polling tick. Overflow survives restart.
                    self.db.update_download_state(rec.canonical_id, status="queued")
                    ready_queue.append(rec.model_copy(update={"status": "queued", "error_code": "", "error_detail": ""}))
                elif rec.status == "discovered":
                    # Rule pre-filter before LLM screening
                    decision = self.rule_filter.evaluate(rec, topic)
                    if not decision.passed:
                        self.db.update_screening(
                            rec.canonical_id,
                            score=0.0,
                            keep=False,
                            reason=f"rule_filtered:{decision.reason_summary}",
                            tags=[],
                        )
                    else:
                        to_screen.append(rec)

            if to_screen:
                if skip_screening:
                    warnings.append("screening_skipped_by_flag")
                    for rec in to_screen:
                        self.db.update_screening(
                            rec.canonical_id,
                            score=topic.min_score,
                            keep=True,
                            reason="screening_skipped",
                            tags=screening_tags or [],
                        )
                        refreshed = self.db.get_paper(rec.canonical_id)
                        if refreshed:
                            ready_queue.append(refreshed)
                else:
                    results, warn = (
                        self.screener.screen_batch(topic, to_screen, fallback_on_missing_key=False)
                        if requires_rank else self.screener.screen_batch(topic, to_screen)
                    )
                    if warn:
                        warnings.append(warn)
                    for sr in results:
                        self.db.update_screening(
                            sr.canonical_id,
                            score=sr.score,
                            keep=sr.keep,
                            reason=sr.reason,
                            tags=sr.tags,
                            structured_meta=sr.structured_meta,
                        )
                        if sr.keep:
                            refreshed = self.db.get_paper(sr.canonical_id)
                            if refreshed:
                                ready_queue.append(refreshed)

            run.screened_pass_count = len(ready_queue)

            sync_failed = 0
            batch_ctx = self.router.browser_session("carsi") if allow_institutional else None
            if batch_ctx is not None:
                batch_ctx.__enter__()
            try:
                for rec in ready_queue[:limit]:
                    updated, outcome = self._download_record(rec, now=now, allow_institutional=allow_institutional)
                    if updated.status == "archived":
                        run.downloaded_count += 1
                        for sink in sinks or []:
                            try:
                                result = sink.push(updated)
                                if not result.ok:
                                    sync_failed += 1
                                    warnings.append(f"sink_error:{sink.name}:{result.status}")
                            except Exception as sink_exc:
                                sync_failed += 1
                                warnings.append(f"sink_error:{sink.name}:{type(sink_exc).__name__}")
                    elif outcome.status == "needs_human_auth":
                        run.needs_auth_count += 1
                    elif outcome.status == "deferred_window":
                        run.deferred_window_count += 1
                    else:
                        run.failed_count += 1
            finally:
                if batch_ctx is not None:
                    batch_ctx.__exit__(None, None, None)

            incomplete = bool(topic.lookback_days and disc_warns)
            run.status = "failed" if sync_failed or (incomplete and not candidates) else "completed"
            run.summary = {"warnings": warnings, "sync_failed": sync_failed, "window_incomplete": incomplete}
            run.finished_at = utc_now_iso()
            self.db.finish_run(run)
            return run
        except Exception as exc:
            run.status = "failed"
            run.summary = {"error": str(exc), "warnings": warnings}
            run.finished_at = utc_now_iso()
            self.db.finish_run(run)
            raise

    def fetch_single(
        self,
        identifier: str,
        *,
        topic_slug: str = "ad-hoc",
        title: str = "",
        oa_url: str = "",
        force: bool = False,
        now: datetime | None = None,
    ) -> PaperRecord:
        raw = identifier.strip()
        c_doi = canonicalize_doi(raw) if ("10." in raw) else ""
        c_arxiv = canonicalize_arxiv_id(raw) if not c_doi else ""
        url = raw if raw.startswith(("http://", "https://")) else ""

        cand = CandidatePaper(
            doi=c_doi,
            arxiv_id=c_arxiv,
            title=title or raw,
            url=url,
            oa_url=oa_url,
            language="zh" if is_chinese_text(title or raw) else "en",
            discovery_source="manual",
        )
        if c_doi and not title:
            enriched = self.discovery.lookup_metadata_by_doi(c_doi)
            if enriched:
                cand.title = enriched.title or cand.title
                cand.authors = enriched.authors or cand.authors
                cand.abstract = enriched.abstract or cand.abstract
                cand.journal = enriched.journal or cand.journal
                cand.year = enriched.year or cand.year
                cand.oa_url = cand.oa_url or enriched.oa_url
                cand.url = cand.url or enriched.url

        return self.fetch_candidate(cand, topic_slug=topic_slug, force=force, now=now)[0]

    def fetch_candidate(
        self, cand: CandidatePaper, *, topic_slug: str = "ad-hoc",
        force: bool = False, now: datetime | None = None, allow_institutional: bool = True,
    ) -> tuple[PaperRecord, DownloadOutcome | None]:
        """Archive a resolved candidate; return the actual route outcome for new jobs."""
        rec, _ = self.db.upsert_candidate(cand, topic_slug)
        if rec.status == "archived" and not force and rec.pdf_path and Path(rec.pdf_path).is_file():
            return rec, None

        return self._download_record(rec, now=now, allow_institutional=allow_institutional)

    def _download_record(
        self, rec: PaperRecord, *, now: datetime | None, allow_institutional: bool,
    ) -> tuple[PaperRecord, DownloadOutcome]:
        outcome = (self.router.download(rec, now=now) if allow_institutional
                   else self.router.download(rec, now=now, allow_institutional=False))
        if outcome.success and outcome.pdf_path:
            asset = self.archiver.archive(rec, Path(outcome.pdf_path), channel=outcome.channel)
            self.db.update_download_state(
                rec.canonical_id,
                status="archived",
                download_channel=outcome.channel,
                pdf_path=str(asset.pdf_path),
                md_path=str(asset.md_path),
                meta_path=str(asset.meta_path),
                bib_path=str(asset.bib_path),
                sha256=asset.sha256,
                pages=asset.pages,
                size_bytes=asset.size_bytes,
                md_chars=asset.md_chars,
                parser_used=asset.parser_used,
            )
        else:
            self.db.update_download_state(
                rec.canonical_id,
                status=outcome.status,
                download_channel=outcome.channel,
                error_code=outcome.error_code,
                error_detail=outcome.error_detail,
            )
        updated = self.db.get_paper(rec.canonical_id)
        if updated is None:
            raise RuntimeError("Paper record disappeared during archive")
        return updated, outcome

    def resume_topic_downloads(
        self,
        topic_slug: str,
        *,
        limit: int,
        now: datetime | None,
        allow_institutional: bool,
        title_filter: Callable[[PaperRecord], bool] | None = None,
    ) -> list[PaperRecord]:
        """Drain earlier pages and resume deferred_window papers once CARSI window opens."""
        topic = self.db.get_topic(topic_slug)
        if not topic or not topic.enabled or limit <= 0:
            return []
        pool_limit = max(limit * 4, 20) if title_filter is not None else limit
        raw_pending: list[PaperRecord] = []
        window_open = self.window_guard.evaluate(now).allowed
        if allow_institutional and window_open:
            raw_pending = self.db.list_papers(
                topic_slug=topic_slug, status="deferred_window", limit=pool_limit
            )
        raw_pending.extend(
            self.db.list_papers(
                topic_slug=topic_slug,
                status="queued",
                limit=max(0, pool_limit - len(raw_pending)),
            )
        )
        pending: list[PaperRecord] = []
        for cand in raw_pending:
            if title_filter is not None and not title_filter(cand):
                self.db.update_screening(
                    cand.canonical_id,
                    score=0.0,
                    keep=False,
                    reason="title_keywords_mismatch",
                    tags=[],
                )
                continue
            pending.append(cand)
            if len(pending) >= limit:
                break
        if not pending:
            return []
        batch_ctx = self.router.browser_session("carsi") if (allow_institutional and window_open) else None
        if batch_ctx is not None:
            batch_ctx.__enter__()
        try:
            return [self._download_record(p, now=now, allow_institutional=allow_institutional)[0] for p in pending]
        finally:
            if batch_ctx is not None:
                batch_ctx.__exit__(None, None, None)

    def import_v1_library(self, library_dir: Path | str | None = None) -> dict[str, Any]:
        return import_v1_library(library_dir or self.cfg.library_dir, self.db)

    def run_snowball(
        self,
        seed_dois: str | list[str],
        *,
        depth: int = 1,
        direction: str = "both",
        max_per_node: int = 20,
        topic_slug: str | None = None,
    ) -> SnowballResult:
        return self.snowballer.snowball(
            seed_dois,
            depth=depth,
            direction=direction,  # type: ignore[arg-type]
            max_per_node=max_per_node,
            db=self.db,
            persist_candidates_topic=topic_slug,
        )

    def export_papers(self, papers: list[PaperRecord], fmt: str = "bibtex") -> str:
        f = fmt.strip().lower()
        if f in ("bib", "bibtex"):
            return export_bibtex(papers)
        if f == "ris":
            return export_ris(papers)
        if f in ("csl", "csl-json", "csl_json"):
            return export_csl_json(papers)
        if f in ("zotero", "zotero-json"):
            return export_zotero_json(papers)
        raise ValueError(f"Unsupported citation export format: {fmt}")

    def cropcanon_sinks(self, topic_slug: str | None = None) -> list[CropCanonFileSink]:
        targets = load_cropcanon_targets(self.cfg)
        if topic_slug is not None:
            targets = [t for t in targets if t.topic == topic_slug]
        return [CropCanonFileSink(self.cfg, self.db, self._client, target=t) for t in targets]

    def cropcanon_files(self, topic_slug: str | None = None) -> CropCanonFileSink:
        sinks = self.cropcanon_sinks(topic_slug=topic_slug)
        if sinks:
            return sinks[0]
        return CropCanonFileSink(self.cfg, self.db, self._client)

    def sync_paper(self, canonical_id: str, sink_name: str, *, force: bool = False) -> dict[str, Any]:
        rec = self.db.get_paper(canonical_id)
        if not rec:
            raise ValueError(f"Paper not found: {canonical_id}")
        name = sink_name.strip().lower()
        if name == "ragflow":
            sink: BaseSink = RAGFlowSink(db=self.db, cfg=self.cfg.sinks, client=self._client)
        elif name == "cropcanon":
            matching = self.cropcanon_sinks(topic_slug=rec.topic_slug)
            if matching:
                return matching[0].push(rec, force=force).model_dump()
            if self.cfg.sinks.cropcanon_kb_id or self.cfg.sinks.cropcanon_topic:
                return self.cropcanon_files().push(rec, force=force).model_dump()
            sink = CropCanonSink(db=self.db, cfg=self.cfg.sinks, client=self._client)
        else:
            raise ValueError(f"Unsupported sink: {sink_name}")
        outcome = sink.push(rec, force=force)
        return outcome.model_dump()
