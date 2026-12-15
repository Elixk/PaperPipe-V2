"""SQLite + FTS5 persistent ledger for PaperPipe-V2 (100% V1 schema compatible + V2 extensions)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import sqlite3
from pathlib import Path
from typing import Any

from .models import (
    AuthChallengeTask,
    CandidatePaper,
    CitationEdge,
    JournalMetrics,
    PaperRecord,
    PaperStatus,
    PublisherHealthRecord,
    RunRecord,
    SyncRecord,
    Topic,
    TopicCreate,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_approved_delivery_channel,
    is_chinese_text,
    utc_now_iso,
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS topics (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    queries_json TEXT NOT NULL DEFAULT '[]',
    rss_urls_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '["arxiv","openalex","crossref"]',
    max_per_query INTEGER NOT NULL DEFAULT 10,
    min_score REAL NOT NULL DEFAULT 6.0,
    year_from INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1,
    schedule_hours INTEGER NOT NULL DEFAULT 24,
    extra_rules_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    canonical_id TEXT PRIMARY KEY,
    doi TEXT NOT NULL DEFAULT '',
    arxiv_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    authors_json TEXT NOT NULL DEFAULT '[]',
    abstract TEXT NOT NULL DEFAULT '',
    journal TEXT NOT NULL DEFAULT '',
    year INTEGER,
    published_date TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    oa_url TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en',
    discovery_source TEXT NOT NULL DEFAULT '',
    topic_slug TEXT NOT NULL DEFAULT 'ad-hoc',
    status TEXT NOT NULL DEFAULT 'discovered',
    llm_score REAL,
    llm_reason TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    download_channel TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT '',
    pdf_path TEXT NOT NULL DEFAULT '',
    md_path TEXT NOT NULL DEFAULT '',
    meta_path TEXT NOT NULL DEFAULT '',
    bib_path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    pages INTEGER NOT NULL DEFAULT 0,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    md_chars INTEGER NOT NULL DEFAULT 0,
    synced_targets_json TEXT NOT NULL DEFAULT '[]',
    citation_count INTEGER,
    impact_factor REAL,
    jcr_quartile TEXT NOT NULL DEFAULT '',
    cas_tier INTEGER,
    parser_used TEXT NOT NULL DEFAULT '',
    supplements_json TEXT NOT NULL DEFAULT '[]',
    structured_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
CREATE INDEX IF NOT EXISTS idx_papers_topic ON papers(topic_slug);
CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    topic_slug TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'running',
    discovered_count INTEGER NOT NULL DEFAULT 0,
    screened_pass_count INTEGER NOT NULL DEFAULT 0,
    downloaded_count INTEGER NOT NULL DEFAULT 0,
    skipped_existing INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    needs_auth_count INTEGER NOT NULL DEFAULT 0,
    deferred_window_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS entitlement_cache (
    entitlement_key TEXT PRIMARY KEY,
    publisher TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'no_entitlement',
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_records (
    canonical_id TEXT NOT NULL,
    sink_name TEXT NOT NULL,
    remote_document_id TEXT NOT NULL DEFAULT '',
    remote_dataset_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'synced',
    content_sha256 TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    retry_at INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (canonical_id, sink_name)
);

CREATE TABLE IF NOT EXISTS auth_queue (
    task_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    institution TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    identifier TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    action_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS publisher_health (
    publisher_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'international_builtin',
    channel TEXT NOT NULL DEFAULT 'carsi',
    attempts INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    no_entitlements INTEGER NOT NULL DEFAULT 0,
    auth_required INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT 'untested',
    last_checked_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS citation_edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 1,
    source_engine TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (source_id, target_id, direction)
);

CREATE TABLE IF NOT EXISTS journal_metrics_cache (
    journal_key TEXT PRIMARY KEY,
    metrics_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cropcanon_daily_budget (
    day_cst TEXT NOT NULL,
    kb_id TEXT NOT NULL,
    canonical_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT '',
    channel_kind TEXT NOT NULL DEFAULT 'public_oa',
    reserved_at TEXT NOT NULL,
    PRIMARY KEY (day_cst, kb_id, canonical_id)
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
    canonical_id UNINDEXED,
    title,
    abstract,
    journal,
    tags,
    doi
);
"""


class PaperPipeDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fts_available = False
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate_v1_columns(conn)
            try:
                conn.executescript(FTS_SQL)
                self._fts_available = True
            except sqlite3.OperationalError:
                self._fts_available = False

    def _migrate_v1_columns(self, conn: sqlite3.Connection) -> None:
        """Seamlessly upgrade an existing PaperPipe-V1 SQLite database in place."""
        migrations: dict[str, list[tuple[str, str]]] = {
            "topics": [
                ("extra_rules_json", "TEXT NOT NULL DEFAULT '{}'"),
            ],
            "papers": [
                ("citation_count", "INTEGER"),
                ("impact_factor", "REAL"),
                ("jcr_quartile", "TEXT NOT NULL DEFAULT ''"),
                ("cas_tier", "INTEGER"),
                ("parser_used", "TEXT NOT NULL DEFAULT ''"),
                ("supplements_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("structured_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
            ],
            "runs": [
                ("deferred_window_count", "INTEGER NOT NULL DEFAULT 0"),
            ],
            "sync_records": [
                ("retry_at", "INTEGER NOT NULL DEFAULT 0"),
                ("failures", "INTEGER NOT NULL DEFAULT 0"),
            ],
            "cropcanon_daily_budget": [
                ("channel_kind", "TEXT NOT NULL DEFAULT 'public_oa'"),
            ],
        }
        for table, cols in migrations.items():
            existing = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, col_def in cols:
                if col_name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _sync_fts(self, conn: sqlite3.Connection, canonical_id: str) -> None:
        if not self._fts_available:
            return
        row = conn.execute(
            "SELECT canonical_id, title, abstract, journal, tags_json, doi FROM papers WHERE canonical_id = ?",
            (canonical_id,),
        ).fetchone()
        conn.execute("DELETE FROM papers_fts WHERE canonical_id = ?", (canonical_id,))
        if row:
            tags_text = " ".join(json.loads(row["tags_json"] or "[]"))
            conn.execute(
                "INSERT INTO papers_fts (canonical_id, title, abstract, journal, tags, doi) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row["canonical_id"],
                    row["title"] or "",
                    row["abstract"] or "",
                    row["journal"] or "",
                    tags_text,
                    row["doi"] or "",
                ),
            )

    # ---------------- Topics ----------------

    def upsert_topic(self, data: TopicCreate) -> Topic:
        now = utc_now_iso()
        existing = self.get_topic(data.slug)
        created_at = existing.created_at if existing else now
        extra_rules = {
            "rss_boolean_filter": data.rss_boolean_filter,
            "min_if": data.min_if,
            "jcr_quartiles": data.jcr_quartiles,
            "cas_tiers": data.cas_tiers,
            "allowed_languages": data.allowed_languages,
            "exclude_journals": data.exclude_journals,
            "exclude_keywords": data.exclude_keywords,
            "discipline_profile": data.discipline_profile,
            "enable_snowball": data.enable_snowball,
            "snowball_depth": data.snowball_depth,
            "lookback_days": data.lookback_days,
            "max_pages": data.max_pages,
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO topics (
                    slug, name, description, queries_json, rss_urls_json, sources_json,
                    max_per_query, min_score, year_from, enabled, schedule_hours,
                    extra_rules_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    queries_json = excluded.queries_json,
                    rss_urls_json = excluded.rss_urls_json,
                    sources_json = excluded.sources_json,
                    max_per_query = excluded.max_per_query,
                    min_score = excluded.min_score,
                    year_from = excluded.year_from,
                    enabled = excluded.enabled,
                    schedule_hours = excluded.schedule_hours,
                    extra_rules_json = excluded.extra_rules_json,
                    updated_at = excluded.updated_at
                """,
                (
                    data.slug,
                    data.name,
                    data.description,
                    json.dumps(data.queries, ensure_ascii=False),
                    json.dumps(data.rss_urls, ensure_ascii=False),
                    json.dumps(data.sources, ensure_ascii=False),
                    data.max_per_query,
                    data.min_score,
                    data.year_from,
                    1 if data.enabled else 0,
                    data.schedule_hours,
                    json.dumps(extra_rules, ensure_ascii=False),
                    created_at,
                    now,
                ),
            )
        return self.get_topic(data.slug)  # type: ignore[return-value]

    def get_topic(self, slug: str) -> Topic | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM topics WHERE slug = ?", (slug,)).fetchone()
        return self._row_to_topic(row) if row else None

    def list_topics(self, enabled_only: bool = False) -> list[Topic]:
        sql = "SELECT * FROM topics"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY updated_at DESC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_topic(r) for r in rows]

    def delete_topic(self, slug: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM topics WHERE slug = ?", (slug,))
        return cur.rowcount > 0

    @staticmethod
    def _row_to_topic(row: sqlite3.Row) -> Topic:
        extra: dict[str, Any] = {}
        try:
            extra = json.loads(row["extra_rules_json"] or "{}")
        except Exception:
            extra = {}
        return Topic(
            slug=row["slug"],
            name=row["name"],
            description=row["description"],
            queries=json.loads(row["queries_json"]),
            rss_urls=json.loads(row["rss_urls_json"]),
            sources=json.loads(row["sources_json"]),
            max_per_query=row["max_per_query"],
            min_score=row["min_score"],
            year_from=row["year_from"],
            enabled=bool(row["enabled"]),
            schedule_hours=row["schedule_hours"],
            rss_boolean_filter=extra.get("rss_boolean_filter", ""),
            min_if=extra.get("min_if"),
            jcr_quartiles=extra.get("jcr_quartiles", []),
            cas_tiers=extra.get("cas_tiers", []),
            allowed_languages=extra.get("allowed_languages", []),
            exclude_journals=extra.get("exclude_journals", []),
            exclude_keywords=extra.get("exclude_keywords", []),
            discipline_profile=extra.get("discipline_profile", ""),
            enable_snowball=bool(extra.get("enable_snowball", False)),
            snowball_depth=int(extra.get("snowball_depth", 1)),
            lookback_days=extra.get("lookback_days"),
            max_pages=extra.get("max_pages", 5),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---------------- Papers ----------------

    def upsert_candidate(
        self, candidate: CandidatePaper, topic_slug: str
    ) -> tuple[PaperRecord, bool]:
        """Insert or enrich a paper without downgrading an already-archived record."""
        c_doi = canonicalize_doi(candidate.doi)
        c_arxiv = canonicalize_arxiv_id(candidate.arxiv_id)
        cid = candidate.canonical_id()
        lang = candidate.language or ("zh" if is_chinese_text(candidate.title) else "en")
        now = utc_now_iso()

        m_if = candidate.metrics.impact_factor if candidate.metrics else None
        m_jcr = candidate.metrics.jcr_quartile if candidate.metrics else ""
        m_cas = candidate.metrics.cas_tier if candidate.metrics else None

        existing = self.get_paper(cid)
        if existing:
            new_abstract = (
                candidate.abstract
                if len(candidate.abstract) > len(existing.abstract)
                else existing.abstract
            )
            new_oa = existing.oa_url or candidate.oa_url
            if (existing.topic_slug == topic_slug and existing.status == "failed"
                    and existing.error_code == "oa_not_available" and candidate.oa_url):
                new_oa = candidate.oa_url.strip() or existing.oa_url
            new_url = existing.url or candidate.url
            new_journal = existing.journal or candidate.journal
            new_year = existing.year or candidate.year
            new_authors = existing.authors if existing.authors else candidate.authors
            new_doi = existing.doi or c_doi
            new_arxiv = existing.arxiv_id or c_arxiv
            new_cit = (
                candidate.citation_count
                if candidate.citation_count is not None
                else existing.citation_count
            )
            new_if = m_if if m_if is not None else existing.impact_factor
            new_jcr = m_jcr or existing.jcr_quartile
            new_cas = m_cas if m_cas is not None else existing.cas_tier
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE papers SET
                        doi = ?, arxiv_id = ?, abstract = ?, journal = ?, year = ?,
                        url = ?, oa_url = ?, authors_json = ?, citation_count = ?,
                        impact_factor = ?, jcr_quartile = ?, cas_tier = ?, updated_at = ?
                    WHERE canonical_id = ?
                    """,
                    (
                        new_doi,
                        new_arxiv,
                        new_abstract,
                        new_journal,
                        new_year,
                        new_url,
                        new_oa,
                        json.dumps(new_authors, ensure_ascii=False),
                        new_cit,
                        new_if,
                        new_jcr,
                        new_cas,
                        now,
                        cid,
                    ),
                )
                self._sync_fts(conn, cid)
            return self.get_paper(cid), False  # type: ignore[return-value]

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO papers (
                    canonical_id, doi, arxiv_id, title, authors_json, abstract,
                    journal, year, published_date, url, oa_url, language,
                    discovery_source, topic_slug, status, citation_count,
                    impact_factor, jcr_quartile, cas_tier, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    c_doi,
                    c_arxiv,
                    candidate.title.strip(),
                    json.dumps(candidate.authors, ensure_ascii=False),
                    candidate.abstract.strip(),
                    candidate.journal.strip(),
                    candidate.year,
                    candidate.published_date.strip(),
                    candidate.url.strip(),
                    candidate.oa_url.strip(),
                    lang,
                    candidate.discovery_source.strip(),
                    topic_slug,
                    candidate.citation_count,
                    m_if,
                    m_jcr,
                    m_cas,
                    now,
                    now,
                ),
            )
            self._sync_fts(conn, cid)
        return self.get_paper(cid), True  # type: ignore[return-value]

    def upsert_archived_record(self, rec: PaperRecord) -> PaperRecord:
        """Upsert an already-archived paper (e.g., imported from a PaperPipe-V1 library)."""
        now = utc_now_iso()
        existing = self.get_paper(rec.canonical_id)
        created_at = existing.created_at if existing else (rec.created_at or now)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO papers (
                    canonical_id, doi, arxiv_id, title, authors_json, abstract,
                    journal, year, published_date, url, oa_url, language,
                    discovery_source, topic_slug, status, llm_score, llm_reason,
                    tags_json, download_channel, error_code, error_detail,
                    pdf_path, md_path, meta_path, bib_path, sha256, pages,
                    size_bytes, md_chars, synced_targets_json, citation_count,
                    impact_factor, jcr_quartile, cas_tier, parser_used,
                    supplements_json, structured_meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_id) DO UPDATE SET
                    status = 'archived',
                    pdf_path = excluded.pdf_path,
                    md_path = excluded.md_path,
                    meta_path = excluded.meta_path,
                    bib_path = excluded.bib_path,
                    sha256 = excluded.sha256,
                    pages = excluded.pages,
                    size_bytes = excluded.size_bytes,
                    md_chars = excluded.md_chars,
                    download_channel = CASE WHEN papers.download_channel = '' THEN excluded.download_channel ELSE papers.download_channel END,
                    updated_at = excluded.updated_at
                """,
                (
                    rec.canonical_id,
                    canonicalize_doi(rec.doi),
                    canonicalize_arxiv_id(rec.arxiv_id),
                    rec.title,
                    json.dumps(rec.authors, ensure_ascii=False),
                    rec.abstract,
                    rec.journal,
                    rec.year,
                    rec.published_date,
                    rec.url,
                    rec.oa_url,
                    rec.language,
                    rec.discovery_source,
                    rec.topic_slug,
                    "archived",
                    rec.llm_score,
                    rec.llm_reason,
                    json.dumps(rec.tags, ensure_ascii=False),
                    rec.download_channel,
                    rec.error_code,
                    rec.error_detail,
                    rec.pdf_path,
                    rec.md_path,
                    rec.meta_path,
                    rec.bib_path,
                    rec.sha256,
                    rec.pages,
                    rec.size_bytes,
                    rec.md_chars,
                    json.dumps(rec.synced_targets, ensure_ascii=False),
                    rec.citation_count,
                    rec.impact_factor,
                    rec.jcr_quartile,
                    rec.cas_tier,
                    rec.parser_used,
                    json.dumps(rec.supplements, ensure_ascii=False),
                    json.dumps(rec.structured_meta, ensure_ascii=False),
                    created_at,
                    now,
                ),
            )
            self._sync_fts(conn, rec.canonical_id)
        return self.get_paper(rec.canonical_id)  # type: ignore[return-value]

    def get_paper(self, canonical_id: str) -> PaperRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM papers WHERE canonical_id = ?", (canonical_id,)
            ).fetchone()
        return self._row_to_paper(row) if row else None

    def get_paper_by_doi(self, doi: str) -> PaperRecord | None:
        c_doi = canonicalize_doi(doi)
        if not c_doi:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM papers WHERE doi = ?", (c_doi,)).fetchone()
        return self._row_to_paper(row) if row else None

    def list_papers(
        self,
        *,
        topic_slug: str | None = None,
        status: PaperStatus | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PaperRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if topic_slug:
            clauses.append("p.topic_slug = ?")
            params.append(topic_slug)
        if status:
            clauses.append("p.status = ?")
            params.append(status)

        with self._connect() as conn:
            if query and query.strip():
                q_clean = query.strip()
                like = f"%{q_clean}%"
                fts_ids: list[str] = []
                if self._fts_available:
                    fts_query = " ".join(
                        f'"{tok}"' for tok in q_clean.replace('"', " ").split() if tok
                    )
                    if fts_query:
                        try:
                            fts_rows = conn.execute(
                                "SELECT canonical_id FROM papers_fts WHERE papers_fts MATCH ? LIMIT 200",
                                (fts_query,),
                            ).fetchall()
                            fts_ids = [r["canonical_id"] for r in fts_rows]
                        except sqlite3.OperationalError:
                            fts_ids = []
                if fts_ids:
                    placeholders = ",".join("?" for _ in fts_ids)
                    clauses.append(
                        f"(p.canonical_id IN ({placeholders}) OR p.title LIKE ? OR p.abstract LIKE ? OR p.doi LIKE ? OR p.journal LIKE ?)"
                    )
                    params.extend(fts_ids)
                    params.extend([like, like, like, like])
                else:
                    clauses.append(
                        "(p.title LIKE ? OR p.abstract LIKE ? OR p.doi LIKE ? OR p.journal LIKE ? OR p.tags_json LIKE ?)"
                    )
                    params.extend([like, like, like, like, like])

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"SELECT p.* FROM papers p {where} ORDER BY p.updated_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_paper(r) for r in rows]

    def update_screening(
        self,
        canonical_id: str,
        *,
        score: float,
        keep: bool,
        reason: str,
        tags: list[str],
        structured_meta: dict[str, Any] | None = None,
    ) -> None:
        status: PaperStatus = "queued" if keep else "screened_out"
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE papers SET
                    status = CASE WHEN status = 'archived' THEN 'archived' ELSE ? END,
                    llm_score = ?,
                    llm_reason = ?,
                    tags_json = ?,
                    structured_meta_json = ?,
                    updated_at = ?
                WHERE canonical_id = ?
                """,
                (
                    status,
                    score,
                    reason,
                    json.dumps(tags, ensure_ascii=False),
                    json.dumps(structured_meta or {}, ensure_ascii=False),
                    utc_now_iso(),
                    canonical_id,
                ),
            )
            self._sync_fts(conn, canonical_id)

    def update_download_state(
        self,
        canonical_id: str,
        *,
        status: PaperStatus,
        download_channel: str = "",
        error_code: str = "",
        error_detail: str = "",
        pdf_path: str = "",
        md_path: str = "",
        meta_path: str = "",
        bib_path: str = "",
        sha256: str = "",
        pages: int = 0,
        size_bytes: int = 0,
        md_chars: int = 0,
        parser_used: str = "",
        supplements: list[str] | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE papers SET
                    status = ?,
                    download_channel = CASE WHEN ? != '' THEN ? ELSE download_channel END,
                    error_code = ?,
                    error_detail = ?,
                    pdf_path = CASE WHEN ? != '' THEN ? ELSE pdf_path END,
                    md_path = CASE WHEN ? != '' THEN ? ELSE md_path END,
                    meta_path = CASE WHEN ? != '' THEN ? ELSE meta_path END,
                    bib_path = CASE WHEN ? != '' THEN ? ELSE bib_path END,
                    sha256 = CASE WHEN ? != '' THEN ? ELSE sha256 END,
                    pages = CASE WHEN ? > 0 THEN ? ELSE pages END,
                    size_bytes = CASE WHEN ? > 0 THEN ? ELSE size_bytes END,
                    md_chars = CASE WHEN ? > 0 THEN ? ELSE md_chars END,
                    parser_used = CASE WHEN ? != '' THEN ? ELSE parser_used END,
                    supplements_json = CASE WHEN ? IS NOT NULL THEN ? ELSE supplements_json END,
                    updated_at = ?
                WHERE canonical_id = ?
                """,
                (
                    status,
                    download_channel,
                    download_channel,
                    error_code,
                    error_detail,
                    pdf_path,
                    pdf_path,
                    md_path,
                    md_path,
                    meta_path,
                    meta_path,
                    bib_path,
                    bib_path,
                    sha256,
                    sha256,
                    pages,
                    pages,
                    size_bytes,
                    size_bytes,
                    md_chars,
                    md_chars,
                    parser_used,
                    parser_used,
                    supplements,
                    json.dumps(supplements, ensure_ascii=False) if supplements is not None else "[]",
                    utc_now_iso(),
                    canonical_id,
                ),
            )
            self._sync_fts(conn, canonical_id)

    def mark_synced(self, canonical_id: str, target_name: str) -> None:
        rec = self.get_paper(canonical_id)
        if not rec:
            return
        targets = list(rec.synced_targets)
        if target_name not in targets:
            targets.append(target_name)
        with self._connect() as conn:
            conn.execute(
                "UPDATE papers SET synced_targets_json = ?, updated_at = ? WHERE canonical_id = ?",
                (json.dumps(targets, ensure_ascii=False), utc_now_iso(), canonical_id),
            )

    @staticmethod
    def _row_to_paper(row: sqlite3.Row) -> PaperRecord:
        return PaperRecord(
            canonical_id=row["canonical_id"],
            doi=row["doi"],
            arxiv_id=row["arxiv_id"],
            title=row["title"],
            authors=json.loads(row["authors_json"] or "[]"),
            abstract=row["abstract"],
            journal=row["journal"],
            year=row["year"],
            published_date=row["published_date"],
            url=row["url"],
            oa_url=row["oa_url"],
            language=row["language"],
            discovery_source=row["discovery_source"],
            topic_slug=row["topic_slug"],
            status=row["status"],
            llm_score=row["llm_score"],
            llm_reason=row["llm_reason"],
            tags=json.loads(row["tags_json"] or "[]"),
            download_channel=row["download_channel"],
            error_code=row["error_code"],
            error_detail=row["error_detail"],
            pdf_path=row["pdf_path"],
            md_path=row["md_path"],
            meta_path=row["meta_path"],
            bib_path=row["bib_path"],
            sha256=row["sha256"],
            pages=row["pages"],
            size_bytes=row["size_bytes"],
            md_chars=row["md_chars"],
            synced_targets=json.loads(row["synced_targets_json"] or "[]"),
            citation_count=row["citation_count"],
            impact_factor=row["impact_factor"],
            jcr_quartile=row["jcr_quartile"] or "",
            cas_tier=row["cas_tier"],
            parser_used=row["parser_used"] or "",
            supplements=json.loads(row["supplements_json"] or "[]"),
            structured_meta=json.loads(row["structured_meta_json"] or "{}"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---------------- Runs ----------------

    def create_run(self, run: RunRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, topic_slug, trigger, status, discovered_count,
                    screened_pass_count, downloaded_count, skipped_existing,
                    failed_count, needs_auth_count, deferred_window_count,
                    summary_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.topic_slug,
                    run.trigger,
                    run.status,
                    run.discovered_count,
                    run.screened_pass_count,
                    run.downloaded_count,
                    run.skipped_existing,
                    run.failed_count,
                    run.needs_auth_count,
                    run.deferred_window_count,
                    json.dumps(run.summary, ensure_ascii=False),
                    run.started_at,
                    run.finished_at,
                ),
            )

    def finish_run(self, run: RunRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs SET
                    status = ?, discovered_count = ?, screened_pass_count = ?,
                    downloaded_count = ?, skipped_existing = ?, failed_count = ?,
                    needs_auth_count = ?, deferred_window_count = ?,
                    summary_json = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (
                    run.status,
                    run.discovered_count,
                    run.screened_pass_count,
                    run.downloaded_count,
                    run.skipped_existing,
                    run.failed_count,
                    run.needs_auth_count,
                    run.deferred_window_count,
                    json.dumps(run.summary, ensure_ascii=False),
                    run.finished_at or utc_now_iso(),
                    run.run_id,
                ),
            )

    def list_runs(self, limit: int = 20) -> list[RunRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            RunRecord(
                run_id=r["run_id"],
                topic_slug=r["topic_slug"],
                trigger=r["trigger"],
                status=r["status"],
                discovered_count=r["discovered_count"],
                screened_pass_count=r["screened_pass_count"],
                downloaded_count=r["downloaded_count"],
                skipped_existing=r["skipped_existing"],
                failed_count=r["failed_count"],
                needs_auth_count=r["needs_auth_count"],
                deferred_window_count=r["deferred_window_count"],
                summary=json.loads(r["summary_json"] or "{}"),
                started_at=r["started_at"],
                finished_at=r["finished_at"],
            )
            for r in rows
        ]

    # ---------------- Entitlement cache ----------------

    def set_entitlement(
        self, key: str, publisher: str, status: str, reason: str = ""
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entitlement_cache (entitlement_key, publisher, status, reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(entitlement_key) DO UPDATE SET
                    publisher = excluded.publisher,
                    status = excluded.status,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (key, publisher, status, reason, utc_now_iso()),
            )

    def get_entitlement(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM entitlement_cache WHERE entitlement_key = ?", (key,)
            ).fetchone()
        return dict(row) if row else None

    def list_entitlements(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entitlement_cache ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_entitlement(self, key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM entitlement_cache WHERE entitlement_key = ?", (key,)
            )
        return cur.rowcount > 0

    # ---------------- Sync Records (RAGFlow / CropCanon bidirectional tracking) ----------------

    @staticmethod
    def _write_sync(conn: sqlite3.Connection, rec: SyncRecord) -> None:
        conn.execute(
            """INSERT INTO sync_records (canonical_id,sink_name,remote_document_id,remote_dataset_id,
                    status,content_sha256,detail,synced_at,retry_at,failures)
               VALUES (:canonical_id,:sink_name,:remote_document_id,:remote_dataset_id,
                    :status,:content_sha256,:detail,:synced_at,:retry_at,:failures)
               ON CONFLICT(canonical_id,sink_name) DO UPDATE SET
                    remote_document_id=excluded.remote_document_id, remote_dataset_id=excluded.remote_dataset_id,
                    status=excluded.status, content_sha256=excluded.content_sha256, detail=excluded.detail,
                    synced_at=excluded.synced_at, retry_at=excluded.retry_at, failures=excluded.failures""",
            rec.model_dump(),
        )

    def upsert_sync_record(self, rec: SyncRecord) -> SyncRecord:
        rec.synced_at = rec.synced_at or utc_now_iso()
        with self._connect() as conn:
            self._write_sync(conn, rec)
            row = conn.execute("SELECT synced_targets_json FROM papers WHERE canonical_id=?",
                               (rec.canonical_id,)).fetchone()
            if row:
                targets = json.loads(row[0] or "[]")
                # Existing sinks keep their original receipt semantics. File delivery needs a verified GET.
                ready = rec.status == "ready" if rec.sink_name.startswith("cropcanon-file:") else rec.status != "failed"
                if ready and rec.sink_name not in targets:
                    targets.append(rec.sink_name)
                elif not ready and rec.sink_name in targets:
                    targets.remove(rec.sink_name)
                else:
                    return rec
                conn.execute("UPDATE papers SET synced_targets_json=?,updated_at=? WHERE canonical_id=?",
                             (json.dumps(targets), utc_now_iso(), rec.canonical_id))
        return rec

    def delivery_candidates(
        self, sink: str, topic: str, *, now: int, limit: int, allow_institutional: bool, retry_failed: bool,
        readback_only: bool = False,
    ) -> list[PaperRecord]:
        """Archived files form the durable queue, including archives made before a crash."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT p.* FROM papers p LEFT JOIN sync_records s
                   ON s.canonical_id=p.canonical_id AND s.sink_name=?
                   WHERE p.topic_slug=? AND p.status='archived'
                     AND (NOT ? OR (s.remote_document_id<>'' AND s.content_sha256=p.sha256))
                     AND (
                          p.download_channel GLOB 'oa:*'
                          OR p.download_channel GLOB 'scansci:*'
                          OR p.download_channel IN ('chrome_oa', 'direct', 'enriched_oa')
                          OR (? AND (
                               p.download_channel GLOB 'carsi:*'
                               OR p.download_channel GLOB 'webvpn:*'
                               OR p.download_channel GLOB 'ezproxy:*'
                               OR p.download_channel GLOB 'institutional:*'
                               OR p.download_channel IN ('carsi', 'webvpn', 'ezproxy')
                          ))
                     )
                     AND NOT EXISTS (SELECT 1 FROM sync_records cooldown
                         WHERE cooldown.sink_name=? AND cooldown.detail IN ('http_429','http_503')
                           AND cooldown.retry_at>?)
                     AND (s.canonical_id IS NULL OR s.content_sha256<>p.sha256
                          OR (s.status IN ('pending','parsing') AND s.retry_at<=?)
                          OR (? AND s.status IN ('failed','quarantined')))
                   ORDER BY CASE WHEN s.remote_document_id<>'' AND s.content_sha256=p.sha256 THEN 0
                                 WHEN p.download_channel GLOB 'carsi:*'
                                      OR p.download_channel GLOB 'webvpn:*'
                                      OR p.download_channel GLOB 'ezproxy:*'
                                      OR p.download_channel GLOB 'institutional:*'
                                      OR p.download_channel IN ('carsi', 'webvpn', 'ezproxy') THEN 1
                                 ELSE 2 END,
                            CASE WHEN s.retry_at>0 THEN s.retry_at ELSE strftime('%s',p.created_at)+0 END,
                            p.canonical_id LIMIT ?""",
                (sink, topic, readback_only, allow_institutional, sink, now, now, retry_failed, limit),
            ).fetchall()
        return [
            p
            for p in (self._row_to_paper(row) for row in rows)
            if is_approved_delivery_channel(p.download_channel, allow_institutional=allow_institutional)
        ]

    def daily_delivery_usage(
        self, day_cst: str, kb_id: str, cap: int, *, oa_cap: int = 0
    ) -> dict[str, Any]:
        """Return Beijing-day CropCanon upload budget usage (total + OA/institutional split)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN channel_kind='public_oa' THEN 1 ELSE 0 END) AS oa_used,
                          SUM(CASE WHEN channel_kind='institutional' THEN 1 ELSE 0 END) AS inst_used
                   FROM cropcanon_daily_budget WHERE day_cst=? AND kb_id=?""",
                (day_cst, kb_id),
            ).fetchone()
            used = int((row["total"] if row else 0) or 0)
            oa_used = int((row["oa_used"] if row else 0) or 0)
            inst_used = int((row["inst_used"] if row else 0) or 0)
        eff_cap = max(0, int(cap))
        eff_oa_cap = max(0, int(oa_cap))
        return {
            "day": day_cst,
            "kb_id": kb_id,
            "cap": eff_cap,
            "used": used,
            "remaining": max(0, eff_cap - used) if eff_cap > 0 else -1,
            "oa_cap": eff_oa_cap,
            "oa_used": oa_used,
            "oa_remaining": max(0, eff_oa_cap - oa_used) if eff_oa_cap > 0 else -1,
            "institutional_used": inst_used,
        }

    def reserve_daily_delivery_budget(
        self,
        day_cst: str,
        kb_id: str,
        canonical_id: str,
        content_sha256: str,
        cap: int,
        *,
        channel_kind: str = "public_oa",
        oa_cap: int = 0,
    ) -> str:
        """Atomically reserve one Beijing-day upload slot.

        Returns ``"ok"``, ``"daily_limit"`` (total cap reached), or
        ``"oa_daily_limit"`` (public OA sub-cap reached while institutional slots remain).
        """
        eff_cap = max(0, int(cap))
        eff_oa_cap = max(0, int(oa_cap))
        if eff_cap <= 0 and not (channel_kind == "public_oa" and eff_oa_cap > 0):
            return "ok"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM cropcanon_daily_budget WHERE day_cst=? AND kb_id=? AND canonical_id=?",
                (day_cst, kb_id, canonical_id),
            ).fetchone()
            if existing:
                return "ok"
            row = conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN channel_kind='public_oa' THEN 1 ELSE 0 END) AS oa_used
                   FROM cropcanon_daily_budget WHERE day_cst=? AND kb_id=?""",
                (day_cst, kb_id),
            ).fetchone()
            used_total = int((row["total"] if row else 0) or 0)
            used_oa = int((row["oa_used"] if row else 0) or 0)
            if eff_cap > 0 and used_total >= eff_cap:
                return "daily_limit"
            if channel_kind == "public_oa" and eff_oa_cap > 0 and used_oa >= eff_oa_cap:
                return "oa_daily_limit"
            conn.execute(
                """INSERT INTO cropcanon_daily_budget
                   (day_cst, kb_id, canonical_id, content_sha256, channel_kind, reserved_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (day_cst, kb_id, canonical_id, content_sha256, channel_kind, utc_now_iso()),
            )
            return "ok"

    def claim_delivery(self, rec: SyncRecord, now: int, retry_failed: bool) -> tuple[SyncRecord, bool]:
        """Reserve one transfer across CLI and daemon processes. Never hold SQLite during HTTP."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM sync_records WHERE canonical_id=? AND sink_name=?",
                               (rec.canonical_id, rec.sink_name)).fetchone()
            if row and row["content_sha256"] == rec.content_sha256:
                rec = SyncRecord(**dict(row))
                if rec.status in ("failed", "quarantined"):
                    if not retry_failed:
                        return rec, False
                elif rec.status not in ("pending", "parsing") or rec.retry_at > now:
                    return rec, False
            rec.status = "pending"
            rec.retry_at = now + 300
            rec.detail = "in_flight"
            self._write_sync(conn, rec)
            return rec, True

    def get_sync_record(self, canonical_id: str, sink_name: str) -> SyncRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_records WHERE canonical_id = ? AND sink_name = ?",
                (canonical_id, sink_name),
            ).fetchone()
        return SyncRecord(**dict(row)) if row else None

    def list_sync_records(
        self, *, sink_name: str | None = None, canonical_id: str | None = None
    ) -> list[SyncRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if sink_name:
            clauses.append("sink_name = ?")
            params.append(sink_name)
        if canonical_id:
            clauses.append("canonical_id = ?")
            params.append(canonical_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM sync_records {where} ORDER BY synced_at DESC", params
            ).fetchall()
        return [SyncRecord(**dict(r)) for r in rows]

    # ---------------- Auth Human Takeover Queue (2FA / Captcha) ----------------

    def upsert_auth_task(self, task: AuthChallengeTask) -> AuthChallengeTask:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO auth_queue (
                    task_id, channel, institution, publisher, identifier,
                    reason, action_url, status, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    action_url = excluded.action_url,
                    resolved_at = excluded.resolved_at
                """,
                (
                    task.task_id,
                    task.channel,
                    task.institution,
                    task.publisher,
                    task.identifier,
                    task.reason,
                    task.action_url,
                    task.status,
                    task.created_at,
                    task.resolved_at,
                ),
            )
        return task

    def list_auth_tasks(self, *, status: str | None = None) -> list[AuthChallengeTask]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM auth_queue WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM auth_queue ORDER BY created_at DESC"
                ).fetchall()
        return [AuthChallengeTask(**dict(r)) for r in rows]

    def resolve_auth_task(self, task_id: str, status: str = "resolved") -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE auth_queue SET status = ?, resolved_at = ? WHERE task_id = ?",
                (status, utc_now_iso(), task_id),
            )
        return cur.rowcount > 0

    # ---------------- Publisher Health Matrix ----------------

    def record_publisher_outcome(
        self,
        publisher_id: str,
        name: str,
        category: str,
        channel: str,
        outcome_status: str,
        note: str = "",
    ) -> None:
        now = utc_now_iso()
        s_inc = 1 if outcome_status in ("archived", "VERIFIED", "success") else 0
        ne_inc = 1 if outcome_status == "no_entitlement" else 0
        au_inc = 1 if outcome_status == "needs_human_auth" else 0
        f_inc = 1 if outcome_status in ("failed", "error") else 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO publisher_health (
                    publisher_id, name, category, channel, attempts,
                    successes, no_entitlements, auth_required, failures,
                    last_status, last_checked_at, note
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(publisher_id) DO UPDATE SET
                    name = excluded.name,
                    category = excluded.category,
                    channel = excluded.channel,
                    attempts = attempts + 1,
                    successes = successes + excluded.successes,
                    no_entitlements = no_entitlements + excluded.no_entitlements,
                    auth_required = auth_required + excluded.auth_required,
                    failures = failures + excluded.failures,
                    last_status = excluded.last_status,
                    last_checked_at = excluded.last_checked_at,
                    note = excluded.note
                """,
                (
                    publisher_id,
                    name,
                    category,
                    channel,
                    s_inc,
                    ne_inc,
                    au_inc,
                    f_inc,
                    outcome_status,
                    now,
                    note,
                ),
            )

    def list_publisher_health(self) -> list[PublisherHealthRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM publisher_health ORDER BY category, publisher_id"
            ).fetchall()
        return [PublisherHealthRecord(**dict(r)) for r in rows]

    # ---------------- Citation Edges & Journal Metrics Cache ----------------

    def add_citation_edge(self, edge: CitationEdge) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO citation_edges (
                    source_id, target_id, direction, depth, source_engine, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    edge.source_id,
                    edge.target_id,
                    edge.direction,
                    edge.depth,
                    edge.source_engine,
                    edge.created_at,
                ),
            )

    def list_citation_edges(self, canonical_id: str | None = None) -> list[CitationEdge]:
        with self._connect() as conn:
            if canonical_id:
                rows = conn.execute(
                    "SELECT * FROM citation_edges WHERE source_id = ? OR target_id = ?",
                    (canonical_id, canonical_id),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM citation_edges").fetchall()
        return [CitationEdge(**dict(r)) for r in rows]

    def cache_journal_metrics(self, journal_key: str, metrics: JournalMetrics) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO journal_metrics_cache (journal_key, metrics_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(journal_key) DO UPDATE SET
                    metrics_json = excluded.metrics_json,
                    updated_at = excluded.updated_at
                """,
                (journal_key.strip().lower(), metrics.model_dump_json(), utc_now_iso()),
            )

    def get_cached_journal_metrics(self, journal_key: str) -> JournalMetrics | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT metrics_json FROM journal_metrics_cache WHERE journal_key = ?",
                (journal_key.strip().lower(),),
            ).fetchone()
        if not row:
            return None
        try:
            return JournalMetrics.model_validate_json(row["metrics_json"])
        except Exception:
            return None

    # ---------------- Stats ----------------

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
            by_status = {
                r["status"]: r["cnt"]
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM papers GROUP BY status"
                ).fetchall()
            }
            topics_cnt = conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0]
            runs_cnt = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            ent_cnt = conn.execute("SELECT COUNT(*) FROM entitlement_cache").fetchone()[0]
            pending_auth = conn.execute(
                "SELECT COUNT(*) FROM auth_queue WHERE status = 'pending'"
            ).fetchone()[0]
            synced_cnt = conn.execute(
                "SELECT COUNT(DISTINCT canonical_id) FROM sync_records WHERE status IN ('synced', 'ready')"
            ).fetchone()[0]
        return {
            "total_papers": total,
            "by_status": by_status,
            "topics": topics_cnt,
            "runs": runs_cnt,
            "entitlement_cache": ent_cnt,
            "pending_auth_tasks": pending_auth,
            "synced_papers": synced_cnt,
            "fts5_enabled": self._fts_available,
        }
