"""Journal RSS monitoring, boolean expression filtering, and daily digest rendering.

Adapted from MIT-licensed `paper-feed-d1109`.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import feedparser
import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import (
    CandidatePaper,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_chinese_text,
)

from .international.base import DEFAULT_USER_AGENT, clean_text, merge_candidates, parse_authors_list, strip_html_tags

_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_DOI_IN_TEXT_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
_ARXIV_IN_TEXT_RE = re.compile(r"\b(\d{4}\.\d{4,5}|[a-z-]+/\d{7})(?:v\d+)?\b", re.I)
_WS_RE = re.compile(r"\s+")

# Built-in journal RSS feed title -> standard citation abbreviation (from paper-feed-d1109)
JOURNAL_ABBR_MAP: dict[str, str] = {
    # arXiv & preprints
    "cond-mat updates on arXiv.org": "arXiv",
    "AI for Science - latest papers": "arXiv",
    "ChemRxiv": "ChemRxiv",
    # APS
    "Recent Articles in Phys. Rev. B": "PRB",
    "Recent Articles in Phys. Rev. Lett.": "PRL",
    "Recent Articles in PRX Energy": "PRX Energy",
    # Nature Portfolio
    "Nature": "Nature",
    "Nature Communications": "Nat. Commun.",
    "Nature Energy": "Nat. Energy",
    "Nature Materials": "Nat. Mater.",
    "Nature Nanotechnology": "Nat. Nanotechnol.",
    "Nature Machine Intelligence": "Nat. Mach. Intell.",
    "npj Computational Materials": "npj Comput. Mater.",
    "Communications Materials": "Commun. Mater.",
    "Communications Physics": "Commun. Phys.",
    # Science / AAAS
    "AAAS: Science: Table of Contents": "Science",
    # ACS
    "Journal of the American Chemical Society: Latest Articles (ACS Publications)": "JACS",
    "JACS Au: Latest Articles (ACS Publications)": "JACS Au",
    "ACS Nano: Latest Articles (ACS Publications)": "ACS Nano",
    "ACS Energy Letters: Latest Articles (ACS Publications)": "ACS Energy Lett.",
    "ACS Materials Letters: Latest Articles (ACS Publications)": "ACS Mater. Lett.",
    "Accounts of Materials Research: Latest Articles (ACS Publications)": "Acc. Mater. Res.",
    "Journal of Chemical Theory and Computation: Latest Articles (ACS Publications)": "JCTC",
    "The Journal of Physical Chemistry Letters: Latest Articles (ACS Publications)": "J. Phys. Chem. Lett.",
    "The Journal of Physical Chemistry C: Latest Articles (ACS Publications)": "J. Phys. Chem. C",
    # Wiley
    "Wiley: Advanced Materials: Table of Contents": "Adv. Mater.",
    "Wiley: Advanced Energy Materials: Table of Contents": "Adv. Energy Mater.",
    "Wiley: Advanced Functional Materials: Table of Contents": "Adv. Funct. Mater.",
    "Wiley: Advanced Science: Table of Contents": "Adv. Sci.",
    "Wiley: Advanced Intelligent Discovery: Table of Contents": "Adv. Intell. Discov.",
    "Wiley: Angewandte Chemie International Edition: Table of Contents": "Angew. Chem. Int. Ed.",
    "Wiley: Small: Table of Contents": "Small",
    "Wiley: Small Methods: Table of Contents": "Small Methods",
    "Wiley: Small Structures: Table of Contents": "Small Struct.",
    "Wiley: InfoMat: Table of Contents": "InfoMat",
    "Wiley: ENERGY & ENVIRONMENTAL MATERIALS: Table of Contents": "Energy Environ. Mater.",
    "Wiley: Chinese Journal of Chemistry: Table of Contents": "Chin. J. Chem.",
    # Elsevier / ScienceDirect
    "ScienceDirect Publication: Joule": "Joule",
    "ScienceDirect Publication: Matter": "Matter",
    "ScienceDirect Publication: Acta Materialia": "Acta Mater.",
    "ScienceDirect Publication: Nano Energy": "Nano Energy",
    "ScienceDirect Publication: Materials Today": "Mater. Today",
    "ScienceDirect Publication: Materials Today Physics": "Mater. Today Phys.",
    "ScienceDirect Publication: Progress in Materials Science": "Prog. Mater. Sci.",
    "ScienceDirect Publication: Computational Materials Science": "Comput. Mater. Sci.",
    "ScienceDirect Publication: Journal of Energy Storage": "J. Energy Storage",
    "ScienceDirect Publication: Journal of Catalysis": "J. Catal.",
    "ScienceDirect Publication: Journal of Materiomics": "J. Materiomics",
    "ScienceDirect Publication: Current Opinion in Solid State and Materials Science": "Curr. Opin. Solid State Mater. Sci.",
    "ScienceDirect Publication: Solid State Ionics": "Solid State Ionics",
    "ScienceDirect Publication: Science Bulletin": "Sci. Bull.",
    "ScienceDirect Publication: eScience": "eScience",
    "ScienceDirect Publication: Artificial Intelligence Chemistry": "AI Chem.",
    "ScienceDirect Publication: Review of Materials Research": "Rev. Mater. Res.",
    # Cell Press
    "Joule": "Joule",
    "Matter": "Matter",
    "Chem": "Chem",
    "Chem Catalysis": "Chem Catal.",
    "iScience": "iScience",
    "Newton": "Newton",
    "Cell Reports Physical Science": "Cell Rep. Phys. Sci.",
    # Chinese Chemical Society
    "Chinese Chemical Society: CCS Chemistry: Table of Contents": "CCS Chemistry",
    # AIP
    "APL Materials Current Issue": "APL Mater.",
    "APL Machine Learning Current Issue": "APL Mach. Learn.",
    "Applied Physics Letters Current Issue": "Appl. Phys. Lett.",
    "Applied Physics Reviews Current Issue": "Appl. Phys. Rev.",
    # RSC
    "RSC - Chem. Sci. latest articles": "Chem. Sci.",
    "RSC - Digital Discovery latest articles": "Digital Discovery",
    # PNAS
    "Proceedings of the National Academy of Sciences: Physical Sciences": "PNAS",
    "Proceedings of the National Academy of Sciences: Proceedings of the National Academy of Sciences: Table of Contents": "PNAS",
}

_EXACT_ABBR_LOOKUP = {k.strip(): v for k, v in JOURNAL_ABBR_MAP.items()}
_CONTAINS_ABBR_LOOKUP = sorted(
    ((k.lower(), v) for k, v in JOURNAL_ABBR_MAP.items()),
    key=lambda pair: len(pair[0]),
    reverse=True,
)


def remove_illegal_xml_chars(text: str | None) -> str:
    """Strip ASCII control characters disallowed by XML 1.0 (preserving tab, LF, CR)."""
    if not text:
        return ""
    return _ILLEGAL_XML_CHARS_RE.sub("", str(text))


def get_journal_abbr(journal_raw: str | None) -> str:
    """Map an RSS feed title to its standard citation abbreviation when known."""
    raw = clean_text(journal_raw)
    if not raw:
        return ""
    if raw in _EXACT_ABBR_LOOKUP:
        return _EXACT_ABBR_LOOKUP[raw]
    lower = raw.lower()
    for prefix_lower, abbr in _CONTAINS_ABBR_LOOKUP:
        if prefix_lower in lower:
            return abbr
    return raw


def clean_rss_title(title: str | None, journal_raw: str | None = "") -> str:
    """Strip leading '[<journal>] [ASAP] ...' prefixes from RSS article titles."""
    text = clean_text(title)
    if not text:
        return ""
    raw_journal = clean_text(journal_raw)
    if raw_journal:
        escaped = re.escape(raw_journal)
        pattern = rf"^\[{escaped}\]\s*(?:\[[^\]]*\]\s*)*"
        cleaned = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
        if cleaned:
            return cleaned
    cleaned = re.sub(r"^(?:\[(?:ASAP|Early View|Advance Article)\]\s*)+", "", text, flags=re.IGNORECASE).strip()
    return cleaned or text


# ---------------------------------------------------------------------------
# Boolean Expression Parser & Evaluator (AND / OR / NOT / () / "..." phrases)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    kind: str  # LPAREN | RPAREN | AND | OR | NOT | PHRASE | TERM
    value: str


class _Node:
    def evaluate(self, normalized_text: str) -> bool:
        raise NotImplementedError


@dataclass(frozen=True)
class _TermNode(_Node):
    value: str
    is_phrase: bool = False

    def evaluate(self, normalized_text: str) -> bool:
        needle = _WS_RE.sub(" ", self.value.lower()).strip()
        if not needle:
            return True
        if self.is_phrase:
            return needle in normalized_text
        if needle.isascii() and needle.isalnum() and len(needle) <= 3:
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(needle)}s?(?![a-z0-9])", normalized_text))
        return needle in normalized_text


@dataclass(frozen=True)
class _NotNode(_Node):
    operand: _Node

    def evaluate(self, normalized_text: str) -> bool:
        return not self.operand.evaluate(normalized_text)


@dataclass(frozen=True)
class _AndNode(_Node):
    left: _Node
    right: _Node

    def evaluate(self, normalized_text: str) -> bool:
        return self.left.evaluate(normalized_text) and self.right.evaluate(normalized_text)


@dataclass(frozen=True)
class _OrNode(_Node):
    left: _Node
    right: _Node

    def evaluate(self, normalized_text: str) -> bool:
        return self.left.evaluate(normalized_text) or self.right.evaluate(normalized_text)


def _tokenize_boolean(expr: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(_Token("LPAREN", "("))
            i += 1
            continue
        if ch == ")":
            tokens.append(_Token("RPAREN", ")"))
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                cur = expr[i]
                if cur == "\\" and i + 1 < n:
                    buf.append(expr[i + 1])
                    i += 2
                    continue
                if cur == '"':
                    closed = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise ValueError(f"Unterminated double-quoted phrase in boolean expression: {expr!r}")
            phrase = "".join(buf).strip()
            if not phrase:
                raise ValueError(f"Empty quoted phrase in boolean expression: {expr!r}")
            tokens.append(_Token("PHRASE", phrase))
            continue

        start = i
        while i < n and not expr[i].isspace() and expr[i] not in '()"':
            i += 1
        word = expr[start:i]
        upper = word.upper()
        if upper in ("AND", "OR", "NOT"):
            tokens.append(_Token(upper, upper))
        else:
            tokens.append(_Token("TERM", word))
    return tokens


class _BooleanParser:
    def __init__(self, tokens: list[_Token], raw_expr: str) -> None:
        self.tokens = tokens
        self.raw_expr = raw_expr
        self.pos = 0

    def peek(self) -> _Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def consume(self) -> _Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> _Node:
        node = self._parse_or()
        if self.peek() is not None:
            raise ValueError(f"Unexpected token {self.peek().value!r} in boolean expression: {self.raw_expr!r}")
        return node

    def _parse_or(self) -> _Node:
        node = self._parse_and()
        while (tok := self.peek()) is not None and tok.kind == "OR":
            self.consume()
            right = self._parse_and()
            node = _OrNode(node, right)
        return node

    def _parse_and(self) -> _Node:
        node = self._parse_not()
        while (tok := self.peek()) is not None:
            if tok.kind == "AND":
                self.consume()
                right = self._parse_not()
                node = _AndNode(node, right)
            elif tok.kind in ("TERM", "PHRASE", "LPAREN", "NOT"):
                # Implicit conjunction between adjacent factors (e.g. `sugarcane yield` or `A (B OR C)`)
                right = self._parse_not()
                node = _AndNode(node, right)
            else:
                break
        return node

    def _parse_not(self) -> _Node:
        tok = self.peek()
        if tok is not None and tok.kind == "NOT":
            self.consume()
            return _NotNode(self._parse_not())
        return self._parse_primary()

    def _parse_primary(self) -> _Node:
        tok = self.peek()
        if tok is None:
            raise ValueError(f"Unexpected end of boolean expression: {self.raw_expr!r}")
        if tok.kind == "LPAREN":
            self.consume()
            if self.peek() is not None and self.peek().kind == "RPAREN":
                raise ValueError(f"Empty parentheses in boolean expression: {self.raw_expr!r}")
            inner = self._parse_or()
            closing = self.peek()
            if closing is None or closing.kind != "RPAREN":
                raise ValueError(f"Missing closing ')' in boolean expression: {self.raw_expr!r}")
            self.consume()
            return inner
        if tok.kind in ("TERM", "PHRASE"):
            self.consume()
            return _TermNode(tok.value, is_phrase=(tok.kind == "PHRASE"))
        raise ValueError(f"Unexpected token {tok.value!r} in boolean expression: {self.raw_expr!r}")


class BooleanExpression:
    """Safe recursive-descent boolean filter supporting AND, OR, NOT, (), and quoted phrases."""

    def __init__(self, expr: str) -> None:
        self.raw = (expr or "").strip()
        if not self.raw:
            self._ast: _Node | None = None
        else:
            tokens = _tokenize_boolean(self.raw)
            self._ast = _BooleanParser(tokens, self.raw).parse()

    @classmethod
    def parse(cls, expr: str) -> BooleanExpression:
        return cls(expr)

    def matches(self, text: str | None) -> bool:
        if self._ast is None:
            return True
        normalized = _WS_RE.sub(" ", str(text or "").lower()).strip()
        return self._ast.evaluate(normalized)

    def __call__(self, text: str | None) -> bool:
        return self.matches(text)


def evaluate_boolean_filter(expr: str | BooleanExpression | None, text: str | None) -> bool:
    """Evaluate a boolean expression string (or compiled BooleanExpression) against text."""
    if expr is None:
        return True
    if isinstance(expr, BooleanExpression):
        return expr.matches(text)
    if not str(expr).strip():
        return True
    return BooleanExpression.parse(str(expr)).matches(text)


# ---------------------------------------------------------------------------
# RSS Monitor
# ---------------------------------------------------------------------------


class _ClassOrInstanceMethod:
    """Descriptor allowing RSSMonitor.fetch_feeds(...) to work on both class and instance."""

    def __init__(self, func: Callable[..., Any]) -> None:
        self.func = func

    def __get__(self, instance: Any, owner: type[Any] | None = None) -> Callable[..., Any]:
        target = instance if instance is not None else owner()
        return self.func.__get__(target, owner)


def _extract_entry_pdf_url(entry: Any, arxiv_id: str) -> str:
    for link in entry.get("links") or []:
        if not isinstance(link, dict):
            continue
        href = str(link.get("href") or "").strip()
        ltype = str(link.get("type") or "").lower()
        if href and ("pdf" in ltype or href.lower().endswith(".pdf")):
            return href
    if arxiv_id:
        return f"https://arxiv.org/pdf/{arxiv_id}.pdf"
    return ""


class RSSMonitor:
    """Journal RSS/Atom monitor with XML sanitization, abbreviation mapping, and boolean filtering."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        default_limit: int = 50,
        timeout: float = 20.0,
    ) -> None:
        self.config = config
        self.default_limit = max(1, int(default_limit))
        self.timeout = float(timeout)
        self.last_warnings: list[str] = []

    def fetch_feed(
        self,
        url: str,
        *,
        boolean_filter: str | BooleanExpression | None = None,
        client: httpx.Client | None = None,
        limit: int | None = None,
    ) -> tuple[list[CandidatePaper], str]:
        """Fetch and parse a single RSS/Atom feed URL."""
        feed_url = (url or "").strip()
        if not feed_url:
            return [], "Empty RSS URL"
        compiled_filter = (
            boolean_filter
            if isinstance(boolean_filter, BooleanExpression)
            else BooleanExpression.parse(boolean_filter) if (boolean_filter and str(boolean_filter).strip()) else None
        )
        headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml"}
        try:
            if client is not None:
                resp = client.get(feed_url, headers=headers)
            else:
                with httpx.Client(timeout=self.timeout, follow_redirects=True) as owned:
                    resp = owned.get(feed_url, headers=headers)
            resp.raise_for_status()
        except Exception as exc:
            return [], f"RSS fetch error ({feed_url}): {exc}"

        sanitized_xml = remove_illegal_xml_chars(resp.text)
        parsed = feedparser.parse(sanitized_xml)
        feed_meta = parsed.feed or {}
        raw_journal = remove_illegal_xml_chars(str(feed_meta.get("title") or "")).strip()
        journal_abbr = get_journal_abbr(raw_journal)

        cap = limit if limit is not None else self.default_limit
        papers: list[CandidatePaper] = []
        for entry in (parsed.entries or [])[:cap]:
            raw_title = remove_illegal_xml_chars(str(entry.get("title") or ""))
            title = clean_rss_title(raw_title, raw_journal)
            link = str(entry.get("link") or "").strip()
            raw_summary = remove_illegal_xml_chars(
                str(entry.get("summary") or entry.get("description") or "")
            )
            abstract = strip_html_tags(raw_summary)[:3000]

            blob = " ".join(
                [
                    link,
                    str(entry.get("id") or ""),
                    str(entry.get("prism_doi") or ""),
                    str(entry.get("dc_identifier") or ""),
                    raw_summary,
                ]
            )
            doi_match = _DOI_IN_TEXT_RE.search(blob)
            doi = canonicalize_doi(doi_match.group(1)) if doi_match else ""
            arxiv_id = ""
            if "arxiv.org" in blob.lower():
                arx_match = _ARXIV_IN_TEXT_RE.search(blob)
                if arx_match:
                    arxiv_id = canonicalize_arxiv_id(arx_match.group(1))

            if not (doi or arxiv_id or title):
                continue

            authors: list[str] = []
            if entry.get("authors"):
                authors = [
                    clean_text(remove_illegal_xml_chars(str(a.get("name") or "")))
                    for a in entry["authors"]
                    if isinstance(a, dict) and a.get("name")
                ]
            elif entry.get("author"):
                authors = parse_authors_list(remove_illegal_xml_chars(str(entry.get("author"))))

            pub_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
            year = pub_parsed.tm_year if pub_parsed else None
            pub_date = remove_illegal_xml_chars(
                str(entry.get("published") or entry.get("updated") or "")
            ).strip()

            entry_journal = journal_abbr or clean_text(
                remove_illegal_xml_chars(str(entry.get("dc_source") or ""))
            )

            searchable = " ".join([title, abstract, entry_journal, raw_journal, " ".join(authors)])
            if compiled_filter is not None and not compiled_filter.matches(searchable):
                continue

            papers.append(
                CandidatePaper(
                    doi=doi,
                    arxiv_id=arxiv_id,
                    title=title or doi or arxiv_id,
                    authors=authors,
                    abstract=abstract,
                    journal=entry_journal,
                    year=year,
                    published_date=pub_date,
                    url=link or (f"https://doi.org/{doi}" if doi else ""),
                    oa_url=_extract_entry_pdf_url(entry, arxiv_id),
                    language="zh" if is_chinese_text(title) else "en",
                    discovery_source="rss",
                    extra={
                        "feed_url": feed_url,
                        "raw_journal": raw_journal,
                        "entry_id": str(entry.get("id") or link),
                    },
                )
            )
        return papers, ""

    def fetch_feeds_with_warnings(
        self,
        urls: Sequence[str] | str,
        *,
        boolean_filter: str | BooleanExpression | None = None,
        client: httpx.Client | None = None,
        limit_per_feed: int | None = None,
        deduplicate: bool = True,
    ) -> tuple[list[CandidatePaper], list[str]]:
        """Fetch multiple RSS/Atom feeds, apply boolean filter, and return (papers, warnings)."""
        url_list = [urls] if isinstance(urls, str) else list(urls)
        compiled_filter = (
            boolean_filter
            if isinstance(boolean_filter, BooleanExpression)
            else BooleanExpression.parse(boolean_filter) if (boolean_filter and str(boolean_filter).strip()) else None
        )
        collected: list[CandidatePaper] = []
        warnings: list[str] = []
        for url in url_list:
            items, warn = self.fetch_feed(
                url,
                boolean_filter=compiled_filter,
                client=client,
                limit=limit_per_feed,
            )
            collected.extend(items)
            if warn:
                warnings.append(warn)
        self.last_warnings = warnings
        if deduplicate:
            return merge_candidates(collected), warnings
        return collected, warnings

    @_ClassOrInstanceMethod
    def fetch_feeds(
        self,
        urls: Sequence[str] | str,
        *,
        boolean_filter: str | BooleanExpression | None = None,
        client: httpx.Client | None = None,
        limit_per_feed: int | None = None,
        deduplicate: bool = True,
    ) -> list[CandidatePaper]:
        """Fetch multiple RSS/Atom feeds, apply boolean filter, and return matching papers."""
        papers, _ = self.fetch_feeds_with_warnings(
            urls,
            boolean_filter=boolean_filter,
            client=client,
            limit_per_feed=limit_per_feed,
            deduplicate=deduplicate,
        )
        return papers


# ---------------------------------------------------------------------------
# Daily Digest & Filtered RSS Renderers
# ---------------------------------------------------------------------------


def _safe_generated_at(generated_at: str | None) -> str:
    if generated_at:
        return generated_at
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_daily_digest_markdown(
    papers: Sequence[CandidatePaper],
    *,
    title: str = "Daily Literature Digest",
    generated_at: str | None = None,
) -> str:
    """Render filtered RSS/discovery papers into a structured Markdown digest."""
    ts = _safe_generated_at(generated_at)
    lines = [
        f"# {remove_illegal_xml_chars(title)}",
        "",
        f"- Generated: {ts}",
        f"- Matched Papers: {len(papers)}",
        "",
    ]
    if not papers:
        lines.append("_No matching papers for this update._")
        return "\n".join(lines) + "\n"

    for idx, p in enumerate(papers, start=1):
        ptitle = remove_illegal_xml_chars(p.title or p.doi or p.arxiv_id or "Untitled")
        link = p.url or (f"https://doi.org/{p.doi}" if p.doi else "")
        heading = f"## {idx}. [{ptitle}]({link})" if link else f"## {idx}. {ptitle}"
        lines.append(heading)
        meta_parts: list[str] = []
        if p.journal:
            meta_parts.append(f"**Journal:** {remove_illegal_xml_chars(p.journal)}")
        if p.year:
            meta_parts.append(f"**Year:** {p.year}")
        if p.authors:
            shown = ", ".join(remove_illegal_xml_chars(a) for a in p.authors[:6])
            if len(p.authors) > 6:
                shown += " et al."
            meta_parts.append(f"**Authors:** {shown}")
        if p.doi:
            meta_parts.append(f"**DOI:** `{p.doi}`")
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        if p.abstract:
            lines.append("")
            lines.append(remove_illegal_xml_chars(p.abstract))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_daily_digest_html(
    papers: Sequence[CandidatePaper],
    *,
    title: str = "Daily Literature Digest",
    generated_at: str | None = None,
) -> str:
    """Render filtered RSS/discovery papers into an inline-styled HTML digest."""
    ts = _safe_generated_at(generated_at)
    esc_title = html.escape(remove_illegal_xml_chars(title))
    esc_ts = html.escape(ts)

    header = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Arial,sans-serif;'
        'max-width:840px;margin:0 auto;padding:24px;line-height:1.6;color:#1e293b;background:#ffffff;">'
        '<div style="border-bottom:2px solid #2563eb;padding-bottom:12px;margin-bottom:20px;">'
        f'<h2 style="margin:0;color:#0f172a;font-size:22px;">{esc_title}</h2>'
        f'<p style="margin:6px 0 0;color:#64748b;font-size:13px;">Generated: {esc_ts} | '
        f"Matched Papers: {len(papers)}</p>"
        "</div>"
    )
    if not papers:
        body = (
            '<div style="text-align:center;color:#64748b;padding:32px;border:1px solid #e2e8f0;'
            'border-radius:8px;background:#f8fafc;">No matching papers for this update.</div>'
        )
        return header + body + "</div>"

    cards: list[str] = []
    for idx, p in enumerate(papers, start=1):
        ptitle = html.escape(remove_illegal_xml_chars(p.title or p.doi or "Untitled"))
        link = p.url or (f"https://doi.org/{p.doi}" if p.doi else "")
        title_html = (
            f'<a href="{html.escape(link, quote=True)}" style="color:#1d4ed8;text-decoration:none;">{idx}. {ptitle}</a>'
            if link
            else f"{idx}. {ptitle}"
        )
        journal = html.escape(remove_illegal_xml_chars(p.journal))
        authors = html.escape(
            ", ".join(remove_illegal_xml_chars(a) for a in p.authors[:6])
            + (" et al." if len(p.authors) > 6 else "")
        )
        meta_items = [m for m in (journal, str(p.year) if p.year else "", authors, p.doi) if m]
        meta_html = (
            f'<div style="font-size:12px;color:#475569;margin:4px 0 8px;">{" &middot; ".join(meta_items)}</div>'
            if meta_items
            else ""
        )
        abs_html = (
            f'<p style="margin:0;font-size:14px;color:#334155;">{html.escape(remove_illegal_xml_chars(p.abstract))}</p>'
            if p.abstract
            else ""
        )
        cards.append(
            '<article style="padding:14px 16px;margin-bottom:14px;border:1px solid #e2e8f0;'
            'border-radius:8px;background:#f8fafc;">'
            f'<h3 style="margin:0;font-size:16px;color:#0f172a;">{title_html}</h3>'
            f"{meta_html}{abs_html}</article>"
        )
    return header + "".join(cards) + "</div>"


def _to_rfc822(value: str | None) -> str:
    if value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return format_datetime(dt.astimezone(UTC), usegmt=True)
        except ValueError:
            pass
    return format_datetime(datetime.now(UTC), usegmt=True)


def render_filtered_rss_xml(
    papers: Sequence[CandidatePaper],
    *,
    feed_title: str = "PaperPipe Filtered Feed",
    feed_link: str = "https://paperpipe.local/rss",
    feed_description: str = "Filtered academic research papers",
    language: str = "en-US",
    max_items: int = 1000,
) -> str:
    """Render papers into a sanitized RSS 2.0 XML feed with <dc:source> for Zotero compatibility."""
    now_rfc822 = _to_rfc822(None)
    items_xml: list[str] = []
    for p in list(papers)[:max_items]:
        item_title = remove_illegal_xml_chars(p.title or p.doi or p.arxiv_id or "Untitled")
        item_link = remove_illegal_xml_chars(p.url or (f"https://doi.org/{p.doi}" if p.doi else feed_link))
        item_desc = remove_illegal_xml_chars(p.abstract or "")
        item_guid = remove_illegal_xml_chars(str(p.extra.get("entry_id") or p.doi or p.arxiv_id or item_link))
        item_journal = remove_illegal_xml_chars(get_journal_abbr(p.journal) if p.journal else "")
        item_pub = _to_rfc822(p.published_date)
        dc_source = f"<dc:source>{xml_escape(item_journal)}</dc:source>" if item_journal else ""
        items_xml.append(
            "<item>"
            f"<title>{xml_escape(item_title)}</title>"
            f"<link>{xml_escape(item_link)}</link>"
            f"<description>{xml_escape(item_desc)}</description>"
            f'<guid isPermaLink="false">{xml_escape(item_guid)}</guid>'
            f"<pubDate>{xml_escape(item_pub)}</pubDate>"
            f"{dc_source}"
            "</item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<channel>"
        f"<title>{xml_escape(remove_illegal_xml_chars(feed_title))}</title>"
        f"<link>{xml_escape(remove_illegal_xml_chars(feed_link))}</link>"
        f"<description>{xml_escape(remove_illegal_xml_chars(feed_description))}</description>"
        f"<language>{xml_escape(remove_illegal_xml_chars(language))}</language>"
        f"<lastBuildDate>{xml_escape(now_rfc822)}</lastBuildDate>"
        f'{"".join(items_xml)}'
        "</channel>"
        "</rss>"
    )


__all__ = [
    "JOURNAL_ABBR_MAP",
    "BooleanExpression",
    "RSSMonitor",
    "clean_rss_title",
    "evaluate_boolean_filter",
    "get_journal_abbr",
    "remove_illegal_xml_chars",
    "render_daily_digest_html",
    "render_daily_digest_markdown",
    "render_filtered_rss_xml",
]
