"""One isolated, OA-only sugarcane poll. Only the dedicated macOS job calls main()."""
from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import quote, urlsplit

import httpx
import pymupdf

from paperpipe.core.config import load_config
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import CandidatePaper, PaperRecord, SyncRecord, TopicCreate, canonicalize_doi
from paperpipe.discovery.international.sources import OpenAlexSource
from paperpipe.download.oa.pdf_guard import check_pdf_bytes, write_validated_pdf
from paperpipe.download.publishers.browser_capture import is_supplementary_pdf_bytes
from paperpipe.pipeline import PaperPipeService
from paperpipe.sinks.cropcanon_files import CropCanonFileSink

BEIJING = timezone(timedelta(hours=8))
CAP = 20
TOPIC = "cane-daily"
ORIGIN = "http://127.0.0.1:29522"
KB_NAME = "甘蔗论文"
# Crossref matches "de" independently. Keep the full Portuguese phrase in the title check.
QUERIES = ["sugarcane", "sugar cane", "Saccharum officinarum", "甘蔗", "cana açúcar"]
_CANE = re.compile(
    r"甘蔗|\b(?:sugar[\s‐‑–-]*canes?|saccharum\s+(?:officinarum|spontaneum|spp|hybrids?)|"
    r"cana[- ]de[- ]a[çc][úu]car)\b", re.I
)


def local_time() -> datetime:
    return datetime.now(BEIJING)


def subscription() -> TopicCreate:
    return TopicCreate(slug=TOPIC, name="甘蔗公开正文", queries=QUERIES,
                       sources=["openalex", "crossref"], lookback_days=7, max_per_query=50,
                       max_pages=5, schedule_hours=24)


def _text(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def body_status(paper: PaperRecord, raw: bytes) -> str:
    """Prefer a missed paper to admitting an unrelated PDF or a separate supplement."""
    if not _CANE.search(paper.title) or is_supplementary_pdf_bytes(raw):
        return "body_mismatch"
    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        if len(doc) < 2:
            return "body_mismatch"
        cover = doc[0].get_text()
        first = cover + "\n" + doc[1].get_text()
    if re.search(r"(?im)^\s*(?:this (?:is a |article is a )?|author['’]?s? )?"
                 r"(?:pre[- ]?print|accepted manuscript|submitted manuscript)\b"
                 r"|\b10\.22541/au\.", cover):
        return "nonfinal_version"
    normalized = _text(first)
    title = _text(paper.title)
    doi = canonicalize_doi(paper.doi)
    if len(normalized) < 300 or len(title) < 8 or title not in normalized:
        return "body_mismatch"
    if doi:
        # Keep line-wrapped DOIs, but never accept a prefix of a different identifier.
        pattern = r"(?<![\w.])" + r"\s*".join(map(re.escape, doi)) + r"(?![\w/-]|\.\w)"
        if not re.search(pattern, first.casefold()):
            return "body_mismatch"
    return "ok"


def matches_body(paper: PaperRecord, raw: bytes) -> bool:
    return body_status(paper, raw) == "ok"


def _repository_pdfs(locations: list[dict]) -> list[str]:
    """Only published repository copies on known public hosts, never arbitrary redirects."""
    urls = []
    for loc in locations:
        if loc.get("version") != "publishedVersion" or (loc.get("source") or {}).get("type") != "repository":
            continue
        url = loc.get("pdf_url") or ""
        if not url:
            pmc = re.fullmatch(r"https://pmc\.ncbi\.nlm\.nih\.gov/articles/(PMC\d+)/?",
                               loc.get("landing_page_url") or "")
            if pmc:
                url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmc[1]}/pdf/"
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.netloc in
                {"pmc.ncbi.nlm.nih.gov", "hal.science", "zenodo.org", "agritrop.cirad.fr"}
                and not parts.query and not parts.fragment and url not in urls):
            urls.append(url)
    return urls[:3]


def _fetch_body(h, url, headers, paper, dest):
    with h.stream("GET", url, headers=headers, follow_redirects=False) as pdf:
        if pdf.status_code != 200:
            return f"http_{pdf.status_code}"
        buf = bytearray()
        for chunk in pdf.iter_bytes():
            if len(buf) + len(chunk) > 100 * 1024 * 1024:
                return "too_large"
            buf.extend(chunk)
    raw = bytes(buf)
    check = check_pdf_bytes(raw)
    if not check.valid:
        return check.reason
    status = body_status(paper, raw)
    if status != "ok":
        return status
    return "ok" if write_validated_pdf(raw, dest).valid else "write_failed"


def openalex_content(paper: PaperRecord, dest: Path, *, client: httpx.Client | None = None) -> str:
    """Metered last resort for the dedicated sender. Never share publisher or receiver credentials."""
    doi = canonicalize_doi(paper.doi)
    if paper.topic_slug != TOPIC or "cane_oa_verified" not in paper.tags or not doi:
        return "ineligible"
    try:
        source = OpenAlexSource()
        key = source.resolve_api_key()
        if not key:
            return "no_key"
        headers = {"Authorization": f"Bearer {key}"}
        with (nullcontext(client) if client is not None else httpx.Client(timeout=35)) as h:
            response = h.get(f"{source.base_url}/https://doi.org/{quote(doi, safe='/')}",
                             headers=headers, follow_redirects=False)
            if response.status_code != 200:
                return f"metadata_http_{response.status_code}"
            work = response.json()
            match = re.fullmatch(r"https://openalex\.org/(W[0-9]+)", work.get("id") or "")
            if not match or canonicalize_doi(work.get("doi") or "") != doi or work.get("is_retracted"):
                return "wrong_work"
            if (work.get("open_access") or {}).get("is_oa") is not True:
                return "not_open"
            locations = [loc for loc in work.get("locations") or []
                         if isinstance(loc, dict) and loc.get("is_oa") is True]
            versions = {loc.get("version") for loc in locations}
            if versions == {"submittedVersion"}:
                return "submitted_only"
            if versions == {"acceptedVersion"}:
                return "accepted_only"
            last = "no_pdf"
            for archive in _repository_pdfs(locations):
                try:
                    last = _fetch_body(h, archive, {}, paper, dest)
                except httpx.HTTPError as exc:
                    last = type(exc).__name__
                if last == "ok":
                    return "repository_ok"
            if (work.get("has_content") or {}).get("pdf") is not True:
                return last
            url = f"https://content.openalex.org/works/{match[1]}.pdf"
            return _fetch_body(h, url, headers, paper, dest)
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        return type(exc).__name__


class DailyBudget:
    """Durable, single-target allowance. Missing initialization is an error, never a reset."""

    @staticmethod
    def provision(db: PaperPipeDB, kb: str, known: list[tuple[str, str]],
                  day: str, carried: int) -> None:
        if not kb or not known or carried < 0 or day != local_time().date().isoformat():
            raise ValueError("Stale or incomplete receiver snapshot")
        with db._connect() as c:
            c.execute("BEGIN IMMEDIATE")
            # Intentionally no IF NOT EXISTS: installing twice must never replace the usage ledger.
            c.execute("CREATE TABLE cane_binding(kb TEXT PRIMARY KEY)")
            c.execute("INSERT INTO cane_binding VALUES (?)", (kb,))
            c.execute("CREATE TABLE cane_existing(doi TEXT, sha TEXT)")
            c.executemany("INSERT INTO cane_existing VALUES (?,?)",
                          [(canonicalize_doi(doi), sha.lower()) for doi, sha in known])
            c.execute("CREATE TABLE cane_budget(day TEXT PRIMARY KEY, carried INTEGER, attempts INTEGER)")
            c.execute("INSERT INTO cane_budget VALUES (?,?,0)", (day, carried))
            c.execute("CREATE TABLE cane_posts(day TEXT, slot INTEGER, cid TEXT, sha TEXT, "
                      "reserved_at TEXT, PRIMARY KEY(day,slot))")

    def __init__(self, db: PaperPipeDB, kb: str):
        self.db = db
        with db._connect() as c:
            if [r[0] for r in c.execute("SELECT kb FROM cane_binding")] != [kb]:
                raise ValueError("Daily sender target mismatch")
            rows = c.execute("SELECT doi,sha FROM cane_existing").fetchall()
        self.dois = {r[0] for r in rows if r[0]}
        self.hashes = {r[1] for r in rows if r[1]}

    def accepts(self, item: CandidatePaper) -> bool:
        return bool(_CANE.search(item.title) and canonicalize_doi(item.doi) not in self.dois
                    and (item.extra.get("is_oa") is True or item.extra.get("has_open_license") is True))

    def usage(self) -> dict:
        day = local_time().date().isoformat()
        with self.db._connect() as c:
            row = c.execute("SELECT carried,attempts FROM cane_budget WHERE day=?", (day,)).fetchone()
        carried, attempts = row or (0, 0)
        return dict(day=day, cap=CAP, carried=carried, attempts=attempts,
                    remaining=max(0, CAP - carried - attempts))

    def reserve(self, paper: PaperRecord) -> bool:
        with self.db._connect() as c:
            c.execute("BEGIN IMMEDIATE")
            # Use the wall clock *here*, not the discovery time or a caller-supplied test timestamp.
            now = local_time()
            day = now.date().isoformat()
            c.execute("INSERT OR IGNORE INTO cane_budget VALUES (?,0,0)", (day,))
            if not c.execute("UPDATE cane_budget SET attempts=attempts+1 "
                             "WHERE day=? AND carried+attempts<?", (day, CAP)).rowcount:
                return False
            c.execute("INSERT INTO cane_posts SELECT day,carried+attempts,?,?,? FROM cane_budget WHERE day=?",
                      (paper.canonical_id, paper.sha256, now.isoformat(), day))
        return True


class CaneSink(CropCanonFileSink):
    def __init__(self, svc: PaperPipeService, key: str, client: httpx.Client):
        super().__init__(svc.cfg, svc.db, client=client, api_key=key)
        if self.topic != TOPIC or self.base != ORIGIN or self.institutional:
            raise ValueError("Invalid sugarcane sender configuration")
        # Keep this receiver-only client independent of publisher sessions. Compressed
        # knowledge-base responses stalled on the provisioned streaming connection.
        client.headers["Accept-Encoding"] = "identity"
        self.budget = DailyBudget(self.db, self.kb)

    def verify_receiver(self) -> None:
        response = self.client.get(f"{self.base}/api/v1/knowledge-bases/{self.kb}",
                                   headers={"X-API-Key": self.key}, follow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Receiver unavailable: {response.status_code}")
        data = response.json()
        info = data.get("data") or {}
        if data.get("success") is not True or info.get("id") != self.kb or info.get("name") != KB_NAME:
            raise ValueError("Wrong knowledge base")

    def due(self, *, now: int, limit: int, retry_failed: bool = False, readback_only: bool = False):
        return super().due(now=now, limit=limit, retry_failed=retry_failed,
                           readback_only=readback_only or self.budget.usage()["remaining"] == 0)

    def _admit_upload(self, paper: PaperRecord, raw: bytes, rec: SyncRecord) -> bool:
        if canonicalize_doi(paper.doi) in self.budget.dois or paper.sha256 in self.budget.hashes:
            rec.status, rec.detail = "quarantined", "already_present"
        elif (not paper.download_channel.startswith("oa:") or "cane_oa_verified" not in paper.tags
              or not matches_body(paper, raw)):
            rec.status, rec.detail = "quarantined", "unverified_public_body"
        elif not self.budget.reserve(paper):
            rec.status, rec.detail = "pending", "daily_limit"
            rec.retry_at = int((local_time() + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp())
        else:
            return True
        return False


class ReceiverTransport(httpx.BaseTransport):
    """The pinned relay may hold an EOF-delimited JSON response open until idle timeout."""

    def __init__(self, inner: httpx.BaseTransport | None = None):
        self.inner = inner or httpx.HTTPTransport(trust_env=False, retries=0)

    def close(self) -> None:
        self.inner.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if (request.url.scheme, request.url.host, request.url.port) != ("http", "127.0.0.1", 29522):
            raise ValueError("Not the dedicated receiver")
        response = self.inner.handle_request(request)
        h = response.headers
        if ("content-length" in h or "transfer-encoding" in h or h.get("connection", "").lower() != "close"
                or h.get("content-encoding", "identity").lower() != "identity"
                or h.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
            return response

        # These endpoints return one JSON object. Do not wait for the relay to close
        # after receiving the complete object. Receipt and KB checks still apply.
        body = bytearray()
        try:
            for block in response.iter_raw():
                body.extend(block)
                if len(body) > 2 * 1024 * 1024:
                    raise httpx.RemoteProtocolError("Oversized CropCanon response")
                if not body.rstrip().endswith(b"}"):
                    continue
                try:
                    obj = json.loads(body)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(obj, dict):
                    return httpx.Response(response.status_code, headers=h, content=bytes(body))
            raise httpx.RemoteProtocolError("Incomplete CropCanon response")
        finally:
            response.close()


def poll(svc: PaperPipeService, sink: CaneSink | None) -> dict:
    topic = svc.db.get_topic(TOPIC)
    if not topic or not topic.enabled:
        return {"paused": True}
    if (topic.sources != subscription().sources or topic.queries != QUERIES or topic.rss_urls
            or topic.lookback_days != 7):
        raise ValueError("Unapproved subscription")
    if sink is None:
        # Local collection must not need a working receiver or its credentials.
        with svc.db._connect() as db:
            (binding,) = db.execute("SELECT kb FROM cane_binding").fetchall()
        budget = DailyBudget(svc.db, binding[0])
    else:
        sink.verify_receiver()
        budget = sink.budget
    status = {}
    now = local_time()
    last = next((r for r in svc.db.list_runs(limit=10) if r.topic_slug == TOPIC), None)
    today = now.date()
    remaining = budget.usage()["remaining"]
    # Discovery is daily. Existing queues and acknowledgements survive job exits.
    batch = 3 if sink is None else min(3, remaining)
    if not last or datetime.fromisoformat(last.started_at).astimezone(BEIJING).date() < today:
        run = svc.run_topic(TOPIC, limit=batch, allow_institutional=False, now=now,
                            trigger="daemon", skip_screening=True, candidate_filter=budget.accepts,
                            screening_tags=["cane_oa_verified"])
        status.update(found=run.discovered_count, eligible=run.screened_pass_count,
                      downloaded=run.downloaded_count, download_failed=run.failed_count,
                      incomplete=run.summary.get("window_incomplete", False))
    elif batch:
        resumed = svc.resume_topic_downloads(TOPIC, limit=batch, now=now, allow_institutional=False)
        status.update(downloaded=sum(r.status == "archived" for r in resumed),
                      download_failed=sum(r.status == "failed" for r in resumed))
    if sink is None:
        return dict(status, delivery_paused=True, usage=budget.usage())
    results = sink.drain(limit=CAP)
    status.update(usage=sink.budget.usage(), results=dict(Counter(r.detail for r in results)),
                  states=dict(Counter(r.status for r in svc.db.list_sync_records(sink_name=sink.name))))
    return status


def private_binding(path: Path) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise ValueError("Invalid sender binding")
        return json.load(handle)


def main() -> None:
    import fcntl

    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    root = Path.home() / ".config" / "paperpipe-v2" / TOPIC
    if root.resolve() != root or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise ValueError("Insecure sender home")
    with (root / "poll.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        cfg = load_config(root)
        if (cfg.db_path.resolve() != root / "data/paperpipe.db" or not cfg.db_path.is_file()
                or cfg.library_dir.resolve() != root / "data/library" or cfg.sinks.cropcanon_allow_institutional):
            raise ValueError("Missing or incorrect dedicated state")
        cfg.sinks.cropcanon_base_url, cfg.sinks.cropcanon_topic = ORIGIN, TOPIC
        cfg.remote_parser.enabled = False
        cfg.remote_parser.route_policy = "local_only"
        svc = PaperPipeService(cfg)
        svc.router.openalex_content = openalex_content
        svc.router.public_body_status = body_status
        if os.path.lexists(root / "send.paused"):
            status = poll(svc, None)
        else:
            binding = private_binding(root / "binding.json")
            cfg.sinks.cropcanon_kb_id = binding["kb"]
            with httpx.Client(transport=ReceiverTransport(), timeout=45, trust_env=False, follow_redirects=False) as client:
                status = poll(svc, CaneSink(svc, binding["key"], client))
        print(json.dumps({"stamp": local_time().isoformat(), **status}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Do not print remote response bodies, URLs, headers, secret file contents or local paths.
        print(json.dumps({"stamp": local_time().isoformat(), "failure": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
