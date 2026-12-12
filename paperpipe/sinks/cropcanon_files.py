"""CropCanon native knowledge/file transport. The legacy JSON sink stays separate."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
from contextlib import nullcontext
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, SyncRecord, utc_now_iso
from paperpipe.download.oa.pdf_guard import validate_pdf_bytes
from .base import BaseSink, SyncOutcome

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _display_name(paper: PaperRecord) -> str:
    # CropCanon presents fileName as the knowledge title. Strip path syntax; preserve Chinese.
    title = re.sub(r"[^\w -]+", " ", unicodedata.normalize("NFKC", paper.title))
    title = " ".join(title.split()).encode()[:180].decode(errors="ignore").strip()
    return f"{title or 'paper'}-{paper.sha256[:12]}.pdf"


def _metadata(paper: PaperRecord) -> str:
    # The Go handler accepts map[string]string. Never forward arbitrary structured_meta or links.
    fields = {
        "paperpipe_canonical_id": paper.canonical_id,
        "paperpipe_sha256": paper.sha256,
        "paperpipe_topic": paper.topic_slug,
        "doi": paper.doi,
        "title": paper.title,
        "authors": json.dumps(paper.authors, ensure_ascii=False),
        "journal": paper.journal,
        "year": str(paper.year or ""),
        "published_date": paper.published_date,
        "language": paper.language,
        "discovery_source": paper.discovery_source,
    }
    return json.dumps({k: v for k, v in fields.items() if v}, ensure_ascii=False)


def _retry_delay(value: str, now: int) -> int:
    try:
        return max(0, int(value) if value.isdecimal() else int(parsedate_to_datetime(value).timestamp()) - now)
    except (ValueError, TypeError, OverflowError):
        return 0


class CropCanonFileSink(BaseSink):
    """An explicit topic → knowledge-base binding, never a fallback from the legacy API."""

    def __init__(self, cfg: PaperPipeConfig, db: PaperPipeDB, client: httpx.Client | None = None,
                 *, api_key: str | None = None):
        dst = cfg.sinks
        self.base = dst.cropcanon_base_url.rstrip("/")
        url = urlsplit(self.base)
        local = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not url.hostname or url.username is not None or url.query or url.fragment
                or (url.scheme != "https" and not local) or url.path):
            raise ValueError("CROPCANON_BASE_URL must be an HTTPS origin or a loopback tunnel")
        self.topic = dst.cropcanon_topic
        self.kb = dst.cropcanon_kb_id
        if not _ID.fullmatch(self.kb) or not _ID.fullmatch(self.topic):
            raise ValueError("Set CROPCANON_KB_ID and CROPCANON_TOPIC explicitly")
        self.key = (os.environ.get(dst.cropcanon_api_key_env, "") if api_key is None else api_key).strip()
        if not self.key or not self.key.isascii() or not self.key.isprintable():
            raise ValueError("Missing or invalid CropCanon API key")
        self.institutional = dst.cropcanon_allow_institutional
        self.library = cfg.library_dir.resolve()
        self.db = db
        self.client = client
        target = hashlib.sha256(f"{self.base}/{self.kb}".encode()).hexdigest()[:16]
        self.name = f"cropcanon-file:{target}"

    def due(self, *, now: int, limit: int, retry_failed: bool = False,
            readback_only: bool = False) -> list[PaperRecord]:
        topic = self.db.get_topic(self.topic)
        if topic is None:
            raise ValueError("CROPCANON_TOPIC does not exist in this PaperPipe home")
        if not topic.enabled or limit <= 0:
            return []
        return self.db.delivery_candidates(self.name, self.topic, now=now, limit=limit,
                                           allow_institutional=self.institutional, retry_failed=retry_failed,
                                           readback_only=readback_only)

    def drain(self, *, limit: int = 10, now: int | None = None, retry_failed: bool = False) -> list[SyncOutcome]:
        results = []
        for paper in self.due(now=int(time.time()) if now is None else now, limit=limit, retry_failed=retry_failed):
            result = self.push(paper, force=retry_failed, now=now)
            results.append(result)
            if result.detail in {"http_401", "http_403", "http_429", "http_503", "transport_error", "daily_limit"}:
                break
        return results

    def push(self, paper: PaperRecord, *, force: bool = False, now: int | None = None) -> SyncOutcome:
        now = int(time.time()) if now is None else now
        if paper.status != "archived" or paper.topic_slug != self.topic:
            raise ValueError("Only archived files in the bound topic may be sent")
        if not paper.download_channel.startswith("oa:") and not (
                self.institutional and paper.download_channel.startswith(("carsi:", "webvpn:", "ezproxy:"))):
            raise ValueError("Not an approved delivery channel")
        rec, claimed = self.db.claim_delivery(SyncRecord(
            canonical_id=paper.canonical_id, sink_name=self.name, remote_dataset_id=self.kb,
            content_sha256=paper.sha256, status="pending",
        ), now, force)
        if claimed:
            try:
                self._exchange(paper, rec, now)
            except httpx.TransportError:
                self._retry(rec, now, "transport_error")
            except (ValueError, OSError, httpx.HTTPError, RuntimeError):
                rec.status, rec.detail = "failed", "invalid_file_or_receipt"
            rec.synced_at = utc_now_iso()
            self.db.upsert_sync_record(rec)
        return SyncOutcome(**rec.model_dump(exclude={"synced_at", "retry_at", "failures"}),
                           ok=rec.status in ("ready", "parsing"),
                           skipped_already_synced=not claimed and rec.status == "ready",
                           target_path_or_id=rec.remote_document_id)

    @staticmethod
    def _retry(rec: SyncRecord, now: int, detail: str, retry_after: str = "") -> None:
        rec.failures += 1
        rec.status, rec.detail = "pending", detail
        delay = min(3600, 30 * 2 ** min(7, rec.failures - 1))
        rec.retry_at = now + max(delay, _retry_delay(retry_after, now))

    def _admit_upload(self, paper: PaperRecord, raw: bytes, rec: SyncRecord) -> bool:
        """Last gate before a file POST. Readback GETs never pass through it."""
        return True

    def _exchange(self, paper: PaperRecord, rec: SyncRecord, now: int) -> None:
        headers = {"X-API-Key": self.key, "Accept": "application/json"}
        poll = bool(rec.remote_document_id)
        rec.retry_at = 0
        # Never reuse browser sessions, follow redirects with a custom auth header or log response bodies.
        ctx = nullcontext(self.client) if self.client is not None else httpx.Client(trust_env=False, timeout=45)
        with ctx as client:
            if poll:
                if not _ID.fullmatch(rec.remote_document_id):
                    raise ValueError("Invalid knowledge id")
                url = f"{self.base}/api/v1/knowledge/{rec.remote_document_id}"
                response = client.get(url, headers=headers, follow_redirects=False)
            else:
                path = Path(paper.pdf_path).resolve(strict=True)
                if not path.is_relative_to(self.library) or path.name != "paper.pdf" or not path.is_file():
                    raise ValueError("Untrusted archive path")
                if path.stat().st_size > 100 * 1024 * 1024:
                    rec.status, rec.detail = "failed", "pdf_over_100_mib"
                    return
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != paper.sha256 or not validate_pdf_bytes(raw):
                    raise ValueError("Invalid or changed PDF")
                filename = f"paper-{paper.sha256[:16]}.pdf"
                url = f"{self.base}/api/v1/knowledge-bases/{self.kb}/knowledge/file"
                if not self._admit_upload(paper, raw, rec):
                    return
                response = client.post(url, headers=headers, follow_redirects=False,
                                       data={"metadata": _metadata(paper), "channel": "api",
                                             "fileName": _display_name(paper)},
                                       files={"file": (filename, raw, "application/pdf")})
        code = response.status_code
        duplicate = not poll and code == 409
        if code in (408, 429) or code >= 500:
            self._retry(rec, now, f"http_{code}", response.headers.get("Retry-After", ""))
            return
        if code != 200 and not duplicate:
            rec.status, rec.detail = "failed", f"http_{code}"
            return
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or data.get("knowledge_base_id") != self.kb:
            raise ValueError("Wrong KB")
        doc_id = data.get("id")
        if not isinstance(doc_id, str) or not _ID.fullmatch(doc_id) or (poll and doc_id != rec.remote_document_id):
            raise ValueError("Wrong knowledge id")
        meta = data.get("metadata")
        if meta is None:
            meta = {}
        if (not isinstance(meta, dict) or meta.get("paperpipe_sha256", paper.sha256) != paper.sha256
                or meta.get("p0_sha256", paper.sha256) != paper.sha256):
            raise ValueError("Mismatched metadata")
        if duplicate:
            # file_hash in the deployed Go API is MD5; the archive identity remains SHA-256.
            if (body.get("code") != "duplicate_file" or data.get("file_size") != len(raw)
                    or data.get("file_hash") != hashlib.md5(raw, usedforsecurity=False).hexdigest()):
                raise ValueError("Unverified conflict")
        elif body.get("success") is not True:
            raise ValueError("Receipt did not confirm success")
        rec.remote_document_id = doc_id
        rec.failures = 0
        status = data.get("parse_status")
        if not poll or status in ("pending", "processing", "finalizing"):
            rec.status = "parsing"
            rec.detail = "duplicate_verified" if duplicate else "awaiting_readback"
            rec.retry_at = now + 30
        elif status != "completed":
            rec.status = "failed"
            rec.detail = status if status in ("failed", "deleting", "cancelled") else "unknown_parse_status"
        elif (str(meta.get("parse_risk", "")).lower() in ("true", "1", "yes")
              or meta.get("quarantine_tag_id") == "parse_risk"):
            rec.status, rec.detail = "quarantined", "parse_risk"
        elif data.get("enable_status") != "enabled":
            rec.status, rec.detail = "failed", "not_enabled"
        else:
            rec.status, rec.detail = "ready", "completed_enabled"
