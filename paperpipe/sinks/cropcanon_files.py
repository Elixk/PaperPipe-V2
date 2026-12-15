"""CropCanon native knowledge/file transport. The legacy JSON sink stays separate."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pymupdf

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import (
    PaperRecord,
    SyncRecord,
    canonicalize_doi,
    classify_delivery_channel,
    is_approved_delivery_channel,
    utc_now_iso,
)
from paperpipe.download.oa.pdf_guard import validate_pdf_bytes
from paperpipe.download.publishers.browser_capture import is_supplementary_pdf_bytes
from .base import BaseSink, SyncOutcome

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
BEIJING_TZ = timezone(timedelta(hours=8))
_PREPRINT_COVER_RE = re.compile(
    r"(?im)^\s*(?:this (?:is a |article is a )?|author['’]?s? )?"
    r"(?:pre[- ]?print|accepted manuscript|submitted manuscript)\b|\b10\.22541/au\."
)


def _norm_alnum(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value or "").casefold())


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


def _read_private_secret(path: Path, *, json_field: str = "") -> str:
    resolved = path.expanduser()
    if os.name == "posix":
        info = os.lstat(resolved)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
            raise ValueError("CropCanon secret file must be an owner-only regular file (0600)")
    raw = resolved.read_text(encoding="utf-8").strip()
    if json_field:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("CropCanon secret JSON must be an object")
        return str(obj.get(json_field) or "").strip()
    return raw


def matches_title_keywords(title: str | None, title_keywords: tuple[str, ...] | list[str]) -> bool:
    """Return True if ``title`` matches at least one configured title keyword (word-boundary for ASCII)."""
    cleaned_kws = [str(k).strip() for k in (title_keywords or ()) if str(k).strip()]
    if not cleaned_kws:
        return True
    norm_title = unicodedata.normalize("NFKC", title or "")
    if not norm_title.strip():
        return False
    low_title = norm_title.casefold()
    for kw in cleaned_kws:
        norm_kw = unicodedata.normalize("NFKC", kw).casefold()
        if all(ord(ch) < 128 for ch in norm_kw):
            # Allow flexible space/hyphen separators and trailing plural 's' for ASCII phrases
            parts = [re.escape(p) for p in re.split(r"[\s\-]+", norm_kw) if p]
            if not parts:
                continue
            pat = r"\b" + r"[\s\-‐‑–]+".join(parts) + r"s?\b"
            if re.search(pat, low_title):
                return True
        else:
            # CJK or accented Latin phrases (e.g. "甘蔗", "cana-de-açúcar")
            if norm_kw in low_title:
                return True
            if "-" in norm_kw or " " in norm_kw:
                parts = [re.escape(p) for p in re.split(r"[\s\-]+", norm_kw) if p]
                if parts and re.search(r"[\s\-‐‑–]+".join(parts), low_title):
                    return True
    return False


def verify_cropcanon_pdf_body(
    paper: PaperRecord,
    raw: bytes,
    *,
    title_keywords: tuple[str, ...] = (),
    keywords: tuple[str, ...] = (),
) -> str:
    """Validate that ``raw`` is a genuine multi-page final paper body suitable for CropCanon."""
    if title_keywords and not matches_title_keywords(paper.title, title_keywords):
        return "title_mismatch"
    if is_supplementary_pdf_bytes(raw):
        return "supplementary_pdf"
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            if len(doc) < 2:
                return "body_mismatch"
            cover = doc[0].get_text("text") or ""
            second = doc[1].get_text("text") or ""
    except Exception:
        return "body_mismatch"

    first = f"{cover}\n{second}"
    if _PREPRINT_COVER_RE.search(cover):
        return "nonfinal_version"

    normalized = _norm_alnum(first)
    if len(normalized) < 200:
        return "body_mismatch"

    if keywords:
        haystack = f"{paper.title or ''}\n{first}".casefold()
        if not any(kw.casefold() in haystack for kw in keywords if kw.strip()):
            return "body_mismatch"

    norm_title = _norm_alnum(paper.title)
    title_matched = len(norm_title) >= 8 and (
        norm_title in normalized
        or (len(norm_title) >= 24 and norm_title[:24] in normalized)
    )
    doi = canonicalize_doi(paper.doi)
    doi_matched = False
    if doi:
        pattern = r"(?<![\w.])" + r"\s*".join(map(re.escape, doi)) + r"(?![\w/-]|\.\w)"
        doi_matched = bool(re.search(pattern, first.casefold()))

    if doi and not (doi_matched or title_matched):
        return "body_mismatch"
    if not doi and len(norm_title) >= 8 and not title_matched:
        return "body_mismatch"
    return "ok"


@dataclass(frozen=True)
class CropCanonTargetConfig:
    """One explicit ``topic_slug -> CropCanon KB`` delivery binding."""

    topic: str
    kb_id: str
    base_url: str
    api_key: str
    allow_institutional: bool = False
    daily_cap: int = 0
    oa_daily_cap: int = 0
    verify_body: bool = False
    title_keywords: tuple[str, ...] = ()
    body_keywords: tuple[str, ...] = ()
    pause_file: str = ""


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def load_cropcanon_targets(cfg: PaperPipeConfig) -> list[CropCanonTargetConfig]:
    """Load multi-topic CropCanon target bindings from config JSON or legacy single-target env vars."""
    targets_file_raw = os.environ.get("CROPCANON_TARGETS_FILE", "").strip()
    targets_path = (
        Path(targets_file_raw).expanduser()
        if targets_file_raw
        else (cfg.root_dir / "config" / "cropcanon_targets.json")
    )
    if targets_path.is_file():
        payload = json.loads(targets_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("cropcanon_targets.json must be a JSON object")
        default_base = (
            os.environ.get("CROPCANON_BASE_URL", "").strip()
            or str(payload.get("base_url") or cfg.sinks.cropcanon_base_url or "").strip()
        )
        raw_targets = payload.get("targets")
        if not isinstance(raw_targets, list):
            raise ValueError("cropcanon_targets.json 'targets' must be a list")
        loaded: list[CropCanonTargetConfig] = []
        seen_topics: set[str] = set()
        for item in raw_targets:
            if not isinstance(item, dict) or item.get("enabled", True) is False:
                continue
            topic = str(item.get("topic") or "").strip()
            kb_id = str(item.get("kb_id") or "").strip()
            base_url = str(item.get("base_url") or default_base).strip()
            if topic in seen_topics:
                raise ValueError(f"Duplicate CropCanon target for topic {topic!r}")
            seen_topics.add(topic)

            key = ""
            env_name = str(item.get("api_key_env") or "").strip()
            if env_name:
                key = os.environ.get(env_name, "").strip()
            if not key and item.get("api_key_file"):
                key = _read_private_secret(
                    Path(str(item["api_key_file"])),
                    json_field=str(item.get("api_key_json_field") or "").strip(),
                )
            if not key and item.get("api_key"):
                if os.name == "posix":
                    info = os.lstat(targets_path)
                    if info.st_uid != os.getuid() or (info.st_mode & 0o077):
                        raise ValueError("Inline api_key requires 0600 permissions on cropcanon_targets.json")
                key = str(item["api_key"]).strip()

            title_keywords = tuple(
                str(k).strip() for k in (item.get("title_keywords") or []) if str(k).strip()
            )
            keywords = tuple(
                str(k).strip() for k in (item.get("body_keywords") or []) if str(k).strip()
            )
            pause_file = str(item.get("pause_file") or "").strip()
            if not pause_file:
                pause_file = str(cfg.db_path.parent / ".cropcanon_send.paused")

            loaded.append(
                CropCanonTargetConfig(
                    topic=topic,
                    kb_id=kb_id,
                    base_url=base_url,
                    api_key=key,
                    allow_institutional=bool(item.get("allow_institutional", False)),
                    daily_cap=max(0, int(item.get("daily_cap") or 0)),
                    oa_daily_cap=max(0, int(item.get("oa_daily_cap") or 0)),
                    verify_body=bool(item.get("verify_body", False)),
                    title_keywords=title_keywords,
                    body_keywords=keywords,
                    pause_file=pause_file,
                )
            )
        return loaded

    dst = cfg.sinks
    if not (dst.cropcanon_base_url or dst.cropcanon_kb_id or dst.cropcanon_topic):
        return []
    key = os.environ.get(dst.cropcanon_api_key_env, "").strip()
    daily_cap = max(0, int(os.environ.get("CROPCANON_DAILY_CAP", "0") or 0))
    oa_daily_cap = max(0, int(os.environ.get("CROPCANON_OA_DAILY_CAP", "0") or 0))
    verify_body = _parse_bool_env("CROPCANON_VERIFY_BODY", default=False)
    return [
        CropCanonTargetConfig(
            topic=dst.cropcanon_topic,
            kb_id=dst.cropcanon_kb_id,
            base_url=dst.cropcanon_base_url,
            api_key=key,
            allow_institutional=dst.cropcanon_allow_institutional,
            daily_cap=daily_cap,
            oa_daily_cap=oa_daily_cap,
            verify_body=verify_body,
        )
    ]


class _LoopbackJsonTransport(httpx.BaseTransport):
    """Avoid waiting for relay EOF on complete JSON responses from a pinned loopback tunnel."""

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self.inner = inner or httpx.HTTPTransport(trust_env=False, retries=0)

    def close(self) -> None:
        self.inner.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "http" or request.url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Loopback transport only serves local tunnel endpoints")
        # Prevent Nginx gzip compression on loopback JSON so complete-JSON early return always engages.
        request.headers["Accept-Encoding"] = "identity"
        request.headers["Connection"] = "close"
        response = self.inner.handle_request(request)
        h = response.headers
        if (
            "content-length" in h
            or "transfer-encoding" in h
            or h.get("connection", "").lower() != "close"
            or h.get("content-encoding", "identity").lower() != "identity"
            or h.get("content-type", "").split(";")[0].strip().lower() != "application/json"
        ):
            return response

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


class CropCanonFileSink(BaseSink):
    """An explicit topic -> knowledge-base binding, never a fallback from the legacy API."""

    def __init__(
        self,
        cfg: PaperPipeConfig,
        db: PaperPipeDB,
        client: httpx.Client | None = None,
        *,
        api_key: str | None = None,
        target: CropCanonTargetConfig | None = None,
        daily_cap: int | None = None,
        oa_daily_cap: int | None = None,
        verify_body: bool | None = None,
        title_keywords: tuple[str, ...] | None = None,
        body_keywords: tuple[str, ...] | None = None,
        pause_file: Path | str | None = None,
    ):
        dst = cfg.sinks
        raw_base = target.base_url if target is not None else dst.cropcanon_base_url
        self.base = raw_base.rstrip("/")
        url = urlsplit(self.base)
        self._is_loopback = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or (url.scheme != "https" and not self._is_loopback)
            or url.path
        ):
            raise ValueError("CROPCANON_BASE_URL must be an HTTPS origin or a loopback tunnel")

        self.topic = target.topic if target is not None else dst.cropcanon_topic
        self.kb = target.kb_id if target is not None else dst.cropcanon_kb_id
        if not _ID.fullmatch(self.kb) or not _ID.fullmatch(self.topic):
            raise ValueError("Set CROPCANON_KB_ID and CROPCANON_TOPIC explicitly")

        if api_key is not None:
            resolved_key = api_key
        elif target is not None:
            resolved_key = target.api_key
        else:
            resolved_key = os.environ.get(dst.cropcanon_api_key_env, "")
        self.key = resolved_key.strip()
        if not self.key or not self.key.isascii() or not self.key.isprintable():
            raise ValueError("Missing or invalid CropCanon API key")

        self.institutional = (
            target.allow_institutional if target is not None else dst.cropcanon_allow_institutional
        )
        if daily_cap is not None:
            self.daily_cap = max(0, int(daily_cap))
        elif target is not None:
            self.daily_cap = max(0, int(target.daily_cap))
        else:
            self.daily_cap = max(0, int(os.environ.get("CROPCANON_DAILY_CAP", "0") or 0))

        if oa_daily_cap is not None:
            self.oa_daily_cap = max(0, int(oa_daily_cap))
        elif target is not None:
            self.oa_daily_cap = max(0, int(target.oa_daily_cap))
        else:
            self.oa_daily_cap = max(0, int(os.environ.get("CROPCANON_OA_DAILY_CAP", "0") or 0))

        if verify_body is not None:
            self.verify_body = bool(verify_body)
        elif target is not None:
            self.verify_body = bool(target.verify_body)
        else:
            self.verify_body = _parse_bool_env("CROPCANON_VERIFY_BODY", default=False)

        self.title_keywords = (
            tuple(title_keywords)
            if title_keywords is not None
            else (target.title_keywords if target is not None else ())
        )
        self.body_keywords = (
            tuple(body_keywords)
            if body_keywords is not None
            else (target.body_keywords if target is not None else ())
        )
        raw_pause = (
            str(pause_file)
            if pause_file is not None
            else (target.pause_file if target is not None else "")
        )
        self.pause_file = Path(raw_pause).expanduser() if raw_pause else None

        self.library = cfg.library_dir.resolve()
        self.db = db
        self.client = client
        target_hash = hashlib.sha256(f"{self.base}/{self.kb}".encode()).hexdigest()[:16]
        self.name = f"cropcanon-file:{target_hash}"

    def budget_usage(self, now: int | None = None) -> dict[str, Any]:
        ts = int(time.time()) if now is None else now
        day_cst = datetime.fromtimestamp(ts, BEIJING_TZ).strftime("%Y-%m-%d")
        return self.db.daily_delivery_usage(day_cst, self.kb, self.daily_cap, oa_cap=self.oa_daily_cap)

    def due(
        self,
        *,
        now: int,
        limit: int,
        retry_failed: bool = False,
        readback_only: bool = False,
    ) -> list[PaperRecord]:
        topic = self.db.get_topic(self.topic)
        if topic is None:
            raise ValueError("CROPCANON_TOPIC does not exist in this PaperPipe home")
        if not topic.enabled or limit <= 0:
            return []
        return self.db.delivery_candidates(
            self.name,
            self.topic,
            now=now,
            limit=limit,
            allow_institutional=self.institutional,
            retry_failed=retry_failed,
            readback_only=readback_only,
        )

    def drain(
        self,
        *,
        limit: int = 10,
        now: int | None = None,
        retry_failed: bool = False,
    ) -> list[SyncOutcome]:
        results = []
        eff_now = int(time.time()) if now is None else now
        for paper in self.due(now=eff_now, limit=limit, retry_failed=retry_failed):
            result = self.push(paper, force=retry_failed, now=eff_now)
            results.append(result)
            if result.detail in {
                "http_401",
                "http_403",
                "http_429",
                "http_503",
                "transport_error",
                "daily_limit",
                "delivery_paused",
            }:
                break
        return results

    def push(self, paper: PaperRecord, *, force: bool = False, now: int | None = None) -> SyncOutcome:
        now = int(time.time()) if now is None else now
        if paper.status != "archived" or paper.topic_slug != self.topic:
            raise ValueError("Only archived files in the bound topic may be sent")
        if not is_approved_delivery_channel(
            paper.download_channel, allow_institutional=self.institutional
        ):
            raise ValueError("Not an approved delivery channel")
        rec, claimed = self.db.claim_delivery(
            SyncRecord(
                canonical_id=paper.canonical_id,
                sink_name=self.name,
                remote_dataset_id=self.kb,
                content_sha256=paper.sha256,
                status="pending",
            ),
            now,
            force,
        )
        if claimed:
            try:
                self._exchange(paper, rec, now)
            except httpx.TransportError:
                self._retry(rec, now, "transport_error")
            except (ValueError, OSError, httpx.HTTPError, RuntimeError):
                rec.status, rec.detail = "failed", "invalid_file_or_receipt"
            rec.synced_at = utc_now_iso()
            self.db.upsert_sync_record(rec)
        return SyncOutcome(
            **rec.model_dump(exclude={"synced_at", "retry_at", "failures"}),
            ok=rec.status in ("ready", "parsing"),
            skipped_already_synced=not claimed and rec.status == "ready",
            target_path_or_id=rec.remote_document_id,
        )

    @staticmethod
    def _retry(rec: SyncRecord, now: int, detail: str, retry_after: str = "") -> None:
        rec.failures += 1
        rec.status, rec.detail = "pending", detail
        delay = min(3600, 30 * 2 ** min(7, rec.failures - 1))
        rec.retry_at = now + max(delay, _retry_delay(retry_after, now))

    def _admit_upload(
        self,
        paper: PaperRecord,
        raw: bytes,
        rec: SyncRecord,
        now: int | None = None,
    ) -> bool:
        """Last gate before a file POST. Readback GETs never pass through it."""
        eff_now = int(time.time()) if now is None else now
        if self.pause_file is not None and os.path.lexists(self.pause_file):
            rec.status, rec.detail = "pending", "delivery_paused"
            rec.retry_at = eff_now + 300
            return False
        if self.title_keywords and not matches_title_keywords(paper.title, self.title_keywords):
            rec.status, rec.detail = "quarantined", "title_mismatch"
            return False
        if self.verify_body:
            body_verdict = verify_cropcanon_pdf_body(
                paper,
                raw,
                title_keywords=self.title_keywords,
                keywords=self.body_keywords,
            )
            if body_verdict != "ok":
                rec.status, rec.detail = "quarantined", body_verdict
                return False
        if self.daily_cap > 0 or self.oa_daily_cap > 0:
            cst_dt = datetime.fromtimestamp(eff_now, BEIJING_TZ)
            day_cst = cst_dt.strftime("%Y-%m-%d")
            channel_kind = classify_delivery_channel(paper.download_channel)
            budget_verdict = self.db.reserve_daily_delivery_budget(
                day_cst,
                self.kb,
                paper.canonical_id,
                paper.sha256,
                self.daily_cap,
                channel_kind=channel_kind,
                oa_cap=self.oa_daily_cap,
            )
            if budget_verdict != "ok":
                next_midnight = (cst_dt + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                rec.status, rec.detail = "pending", budget_verdict
                rec.retry_at = int(next_midnight.timestamp())
                return False
        return True

    def _build_client(self) -> httpx.Client:
        if self._is_loopback:
            return httpx.Client(
                transport=_LoopbackJsonTransport(),
                timeout=45,
                trust_env=False,
                follow_redirects=False,
            )
        return httpx.Client(trust_env=False, timeout=45, follow_redirects=False)

    def _exchange(self, paper: PaperRecord, rec: SyncRecord, now: int) -> None:
        headers = {"X-API-Key": self.key, "Accept": "application/json"}
        poll = bool(rec.remote_document_id)
        rec.retry_at = 0
        # Never reuse browser sessions, follow redirects with a custom auth header or log response bodies.
        ctx = nullcontext(self.client) if self.client is not None else self._build_client()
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
                # Backward-compatible call for subclasses overriding _admit_upload(paper, raw, rec)
                if type(self)._admit_upload is CropCanonFileSink._admit_upload:
                    allowed = self._admit_upload(paper, raw, rec, now)
                else:
                    allowed = self._admit_upload(paper, raw, rec)
                if not allowed:
                    return
                response = client.post(
                    url,
                    headers=headers,
                    follow_redirects=False,
                    data={
                        "metadata": _metadata(paper),
                        "channel": "api",
                        "fileName": _display_name(paper),
                    },
                    files={"file": (filename, raw, "application/pdf")},
                )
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
        if (
            not isinstance(meta, dict)
            or meta.get("paperpipe_sha256", paper.sha256) != paper.sha256
            or meta.get("p0_sha256", paper.sha256) != paper.sha256
        ):
            raise ValueError("Mismatched metadata")
        if duplicate:
            # file_hash in the deployed Go API is MD5; the archive identity remains SHA-256.
            if (
                body.get("code") != "duplicate_file"
                or data.get("file_size") != len(raw)
                or data.get("file_hash") != hashlib.md5(raw, usedforsecurity=False).hexdigest()
            ):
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
        elif (
            str(meta.get("parse_risk", "")).lower() in ("true", "1", "yes")
            or meta.get("quarantine_tag_id") == "parse_risk"
        ):
            rec.status, rec.detail = "quarantined", "parse_risk"
        elif data.get("enable_status") != "enabled":
            rec.status, rec.detail = "failed", "not_enabled"
        else:
            rec.status, rec.detail = "ready", "completed_enabled"
