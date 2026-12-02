"""HTML article page analyzer & PDF trap/paywall/auth guard.

Parses publisher landing HTML to:
1. Detect CARSI / Shibboleth / SSO login gates (never mistaking login HTML for PDF!).
2. Detect ``no_entitlement`` paywalls ("Purchase PDF", "Get Access", "Subscribe",
   "Buy this article", "Order a copy", etc.).
3. Extract verified PDF download links from ``citation_pdf_url``, ``pdf_url_markers``,
   and download buttons/links.
4. Intercept EPUB/HTML reader traps (e.g., ASM ``/doi/epub/`` -> ``/doi/pdf/``).
5. Separate supplementary material links from main article PDF candidates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from .model import PublisherProfile, SingleJournalRule

PageStatus = Literal["pdf_available", "no_entitlement", "needs_human_auth", "unknown"]

_NOT_PDF_LINK_RE = re.compile(
    r"/action/(?:showlogin|clickthrough|requestresetpassword|ssostart|registration|showpurchase)"
    r"|/(?:login|logon|signin|sign-in|register|registration|share|sharer|cart|checkout|purchase|subscribe)(?:[/.?]|$)"
    r"|password|/ads?/|doubleclick|addtoany|mailto:|javascript:",
    re.I,
)

_AUTH_URL_RE = re.compile(
    r"(?:/login|/logon|/signin|/sign-in|/saml/|/sso/|/shibboleth|/wayf|/idp/|/cas/"
    r"|/action/ssostart|/action/showlogin|ds\.carsi\.edu\.cn/login|login\.openathens\.net)",
    re.I,
)

_AUTH_TEXT_MARKERS: tuple[str, ...] = (
    "shibboleth authentication request",
    "china cernet federation",
    "select your institution",
    "choose your institution",
    "institutional sign in",
    "sign in via your institution",
    "统一身份认证",
    "请输入您的机构",
    "请选择您所属学校",
    "短信验证码",
)

_DEFAULT_NO_ENTITLEMENT_MARKERS: tuple[str, ...] = (
    "purchase pdf",
    "buy this article",
    "buy article",
    "rent this article",
    "rent or buy",
    "get access",
    "subscribe to read",
    "subscribe to access",
    "subscribe to this journal",
    "subscribe or purchase",
    "you do not currently have access",
    "you do not have access",
    "does not subscribe to",
    "full text is not available",
    "no full text available",
    "order a copy",
    "purchase instant access",
    "check access",
    "购买全文",
    "暂未购买",
    "无下载权限",
)

_PAYWALL_CTA_EXACT_RE = re.compile(
    r"^(?:purchase\s+pdf|get\s+access|subscribe(?:\s+now)?|buy\s+(?:this\s+)?article"
    r"|buy\s+pdf|rent\s+(?:this\s+)?article|order\s+a\s+copy|check\s+access|购买全文)$",
    re.I,
)

_ENTITLED_TEXT_MARKERS: tuple[str, ...] = (
    "you have full access",
    "access provided by",
    "brought to you by",
    "full text access",
    "open access",
    "free access",
    "free to read",
    "creative commons",
    "subscribed",
)

_DEFAULT_PDF_URL_MARKERS: tuple[str, ...] = (
    "/doi/pdf/",
    "/doi/pdfdirect/",
    "/article-pdf/",
    "/content/pdf/",
    "/stable/pdf/",
    "/full/pdf",
    "/pdfft",
    "downloadpdf",
    "pdfviewer",
    "media.proquest.com",
    ".pdf",
)

_DEFAULT_PDF_TEXT_MARKERS: tuple[str, ...] = (
    "download pdf",
    "full text pdf",
    "view pdf",
    "pdf",
    "下载pdf",
    "全文下载",
    "pdf下载",
)

_DEFAULT_SUPPLEMENT_MARKERS: tuple[str, ...] = (
    "supplementary",
    "supplement",
    "suppl_file",
    "suppdata",
    "supporting-information",
    "/suppl/",
    "/supinfo/",
    "downloadsupplement",
    "moesm",
)

_PDF_JS_URL_RE = re.compile(
    r"(?:defaultUrl|pdfUrl|downloadUrl)\s*[:=,(]\s*['\"]([^'\"]+)['\"]",
    re.I,
)


def is_valid_pdf_payload(data: bytes, content_type: str = "") -> bool:
    """Strictly verify response bytes are a real PDF, never an HTML login/error page."""
    if not data or len(data) < 8:
        return False
    head = data[:512].lstrip()
    if head.startswith((b"<html", b"<!doctype", b"<!DOCTYPE", b"<?xml", b"<HTML", b"<script", b"{")):
        return False
    ct = (content_type or "").lower()
    if "text/html" in ct and not head.startswith(b"%PDF-"):
        return False
    return b"%PDF-" in data[:1024]


@dataclass
class PageAnalysisResult:
    """Structured analysis verdict for a publisher HTML landing/auth page."""

    status: PageStatus
    pdf_urls: list[str] = field(default_factory=list)
    rewritten_trap_urls: list[str] = field(default_factory=list)
    ignored_trap_urls: list[str] = field(default_factory=list)
    supplementary_urls: list[str] = field(default_factory=list)
    citation_doi: str = ""
    institution_banner: str = ""
    reason: str = ""
    matched_markers: list[str] = field(default_factory=list)


def _clean_text(text: str | None) -> str:
    return " ".join(str(text or "").split()).strip()


def _abs_url(raw_url: str, base_url: str) -> str:
    cleaned = str(raw_url or "").strip().replace("&amp;", "&")
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    joined = urljoin(base_url, cleaned) if base_url else cleaned
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return joined


def _rewrite_reader_trap(url: str, trap_markers: tuple[str, ...]) -> tuple[str, str]:
    """Return ``(rewritten_pdf_url, trap_reason)``. Empty rewritten URL means discard trap."""
    lower = url.lower()
    if "/doi/epub/" in lower:
        rewritten = re.sub(r"/doi/epub/", "/doi/pdf/", url, count=1, flags=re.I)
        return rewritten, "asm_epub_reader_trap_rewritten"
    if "/doi/epdf/" in lower:
        rewritten = re.sub(r"/doi/epdf/", "/doi/pdf/", url, count=1, flags=re.I)
        return rewritten, "epdf_reader_trap_rewritten"
    if "/full/html" in lower and "emerald.com" in lower:
        rewritten = re.sub(r"/full/html", "/full/pdf", url, count=1, flags=re.I)
        return rewritten, "emerald_html_reader_rewritten"
    if any(m.lower() in lower for m in trap_markers):
        return "", "reader_trap_ignored"
    if any(m in lower for m in ("/doi/reader/", "/core/reader/")):
        return "", "reader_trap_ignored"
    return url, ""


def _is_supplementary(url: str, extra_markers: tuple[str, ...]) -> bool:
    decoded = unquote(url).lower()
    return any(m.lower() in decoded for m in (*_DEFAULT_SUPPLEMENT_MARKERS, *extra_markers))


def _is_auth_page_url(page_url: str, extra_markers: tuple[str, ...]) -> bool:
    if not page_url:
        return False
    parsed = urlparse(page_url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    query = parsed.query.lower()
    # EBSCOhost article permalinks use /login.aspx?direct=true&AN=... when authenticated.
    if "ebscohost.com" in host and path == "/login.aspx" and "direct=true" in query and "authtype=" not in query:
        return False
    where = f"{host}{path}" if host else page_url.lower()
    if _AUTH_URL_RE.search(where):
        return True
    return any(m.lower() in page_url.lower() for m in extra_markers if m)


_ERROR_PAGE_MARKERS: tuple[str, ...] = (
    "doi not found",
    "handle not found",
    "page not found",
    "404 not found",
    "404 error",
    "error 404",
    "403 forbidden",
    "article not found",
    "cannot be found",
    "the requested url was not found",
)

_WAF_CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "client challenge",
    "verify you are human",
    "bot verification",
    "human verification",
)

_RESOLVER_HOSTS: frozenset[str] = frozenset({"doi.org", "dx.doi.org", "handle.net", "crossref.org"})


def is_resolver_host(url: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in _RESOLVER_HOSTS


def _is_error_page(title_text: str, visible_text: str, http_status: int) -> bool:
    if http_status >= 400 and http_status != 401:
        return True
    t_low = (title_text or "").lower()
    if any(m in t_low for m in _ERROR_PAGE_MARKERS):
        return True
    head_vis = (visible_text or "")[:1500].lower()
    if "doi not found" in head_vis or "handle not found" in head_vis:
        return True
    return False


def _is_waf_challenge(title_text: str, raw_html: str) -> bool:
    t_low = (title_text or "").lower()
    if any(m in t_low for m in _WAF_CHALLENGE_TITLE_MARKERS):
        return True
    h_low = (raw_html or "")[:6000].lower()
    if "cf-browser-verification" in h_low or "/cdn-cgi/challenge-platform" in h_low:
        return True
    return False


class PublisherPageAnalyzer:
    """Deterministic HTML parser for publisher pages, paywalls, traps, and auth gates."""

    def analyze(
        self,
        html_text: str,
        page_url: str = "",
        *,
        profile: PublisherProfile | None = None,
        journal_rule: SingleJournalRule | None = None,
        target_doi: str = "",
        http_status: int = 200,
    ) -> PageAnalysisResult:
        raw_html = html_text or ""
        soup = BeautifulSoup(raw_html, "html.parser")
        title_text = _clean_text(soup.title.get_text(" ", strip=True) if soup.title else "")

        # Extract citation_doi early
        citation_doi = ""
        for meta in soup.find_all("meta"):
            name = _clean_text(meta.get("name") or meta.get("property")).lower()
            if name == "citation_doi" and meta.get("content"):
                citation_doi = _clean_text(meta["content"]).lower()
                citation_doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", citation_doi)
                break

        # 0. Reject HTTP 4xx/5xx error pages & DOI-not-found pages immediately
        #    (never mistake a 404 page for pdf_available or no_entitlement).
        if http_status >= 400 and http_status not in (401,):
            if not _is_auth_page_url(page_url, tuple(profile.auth_url_markers) if profile else ()):
                return PageAnalysisResult(
                    status="unknown",
                    citation_doi=citation_doi,
                    reason=f"HTTP {http_status} error page at {page_url or 'unknown'}",
                    matched_markers=["http_error_or_not_found"],
                )

        # 1. Check auth/login/CARSI/Shibboleth gate first — never misjudge login HTML!
        auth_markers = tuple(profile.auth_url_markers) if profile else ()
        if _is_auth_page_url(page_url, auth_markers):
            return PageAnalysisResult(
                status="needs_human_auth",
                citation_doi=citation_doi or target_doi,
                reason=f"Auth/SSO URL detected: {page_url}",
                matched_markers=["auth_url"],
            )

        has_password_input = soup.find("input", attrs={"type": re.compile(r"^password$", re.I)}) is not None
        has_saml_form = (
            soup.find("input", attrs={"name": re.compile(r"^(?:SAMLRequest|SAMLResponse|RelayState)$", re.I)})
            is not None
        )

        body_for_text = BeautifulSoup(raw_html, "html.parser")
        for tag in body_for_text.find_all(["script", "style", "noscript"]):
            tag.decompose()
        visible_text = _clean_text(body_for_text.get_text(" ", strip=True))
        lower_visible = visible_text.lower()
        lower_title = title_text.lower()

        if _is_error_page(title_text, visible_text, http_status):
            return PageAnalysisResult(
                status="unknown",
                citation_doi=citation_doi,
                reason=f"Error or not-found page detected (http={http_status}, title={title_text!r})",
                matched_markers=["http_error_or_not_found"],
            )

        if _is_waf_challenge(title_text, raw_html):
            return PageAnalysisResult(
                status="unknown",
                citation_doi=citation_doi,
                reason=f"WAF or bot challenge detected (http={http_status}, title={title_text!r})",
                matched_markers=["waf_or_bot_challenge"],
            )

        if has_password_input or has_saml_form or any(m in lower_visible for m in _AUTH_TEXT_MARKERS):
            # If there is no real article body / citation_pdf_url, this is a login page.
            # Authenticated publisher document pages (e.g. ProQuest docview?accountid=...)
            # sometimes embed a hidden personal-account sign-in modal with <input type="password">.
            has_meta_pdf = soup.find("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.I)}) is not None
            has_authenticated_doc_signal = (
                ("accountid=" in (page_url or "").lower() and "/docview/" in (page_url or "").lower())
                or soup.find("a", attrs={"id": re.compile(r"downloadpdf", re.I)}) is not None
            )
            is_login_title = any(
                tok in lower_title for tok in ("login", "sign in", "shibboleth", "identity provider", "统一身份认证")
            )
            if has_saml_form or is_login_title or (has_password_input and not has_authenticated_doc_signal) or (
                not has_meta_pdf and not has_authenticated_doc_signal
            ):
                return PageAnalysisResult(
                    status="needs_human_auth",
                    citation_doi=citation_doi or target_doi,
                    reason=f"Login/CARSI/Shibboleth gate detected (title={title_text!r})",
                    matched_markers=["auth_form_or_wayf"],
                )

        if any(tok in lower_title for tok in ("login", "sign in", "shibboleth", "identity provider", "统一身份认证")):
            return PageAnalysisResult(
                status="needs_human_auth",
                citation_doi=citation_doi or target_doi,
                reason=f"Login page title detected: {title_text!r}",
                matched_markers=["auth_title"],
            )

        # 2. Extract institution banner & entitlement vs paywall signals
        institution_banner = ""
        banner_match = re.search(
            r"(?:access provided by|brought to you by|you have full access(?: to this article)? via)\s*:?\s*([^.<\n]{3,80})",
            visible_text,
            re.I,
        )
        if banner_match:
            institution_banner = banner_match.group(0).strip()

        # Strip header/nav/footer when inspecting generic CTA/OA markers so chrome links don't false-trigger.
        content_soup = BeautifulSoup(raw_html, "html.parser")
        for tag in content_soup.find_all(["script", "style", "noscript", "header", "nav", "footer"]):
            tag.decompose()
        main_text_lower = _clean_text(content_soup.get_text(" ", strip=True)).lower()

        custom_ne_markers = tuple(
            [
                *(profile.no_entitlement_markers if profile else ()),
                *(journal_rule.no_entitlement_markers if journal_rule else ()),
            ]
        )
        all_ne_markers = (*_DEFAULT_NO_ENTITLEMENT_MARKERS, *custom_ne_markers)

        matched_ne: list[str] = []
        for marker in all_ne_markers:
            m_low = marker.strip().lower()
            if not m_low:
                continue
            if m_low in ("subscribe", "get access"):
                # Match as button/anchor text or phrase in main body
                continue
            if m_low in main_text_lower:
                matched_ne.append(marker)

        for ctrl in content_soup.find_all(["a", "button"]):
            ctrl_text = _clean_text(ctrl.get_text(" ", strip=True) or ctrl.get("aria-label") or "")
            if not ctrl_text:
                continue
            if _PAYWALL_CTA_EXACT_RE.match(ctrl_text) or any(
                ctrl_text.lower() == m.lower() for m in custom_ne_markers
            ):
                if ctrl_text not in matched_ne:
                    matched_ne.append(ctrl_text)

        # 3. Extract PDF candidates, trap rewrites, and supplementary links
        trap_markers = tuple(profile.reader_trap_markers) if profile else ()
        pdf_url_markers = tuple(
            dict.fromkeys([*_DEFAULT_PDF_URL_MARKERS, *(profile.pdf_url_markers if profile else ())])
        )
        pdf_text_markers = tuple(
            dict.fromkeys([*_DEFAULT_PDF_TEXT_MARKERS, *(profile.pdf_link_text_markers if profile else ())])
        )
        supp_markers = tuple(profile.supplementary_url_markers) if profile else ()

        pdf_urls: list[str] = []
        rewritten_trap_urls: list[str] = []
        ignored_trap_urls: list[str] = []
        supplementary_urls: list[str] = []

        def _record_candidate(raw_candidate: str) -> None:
            abs_u = _abs_url(raw_candidate, page_url)
            if not abs_u:
                return
            if _NOT_PDF_LINK_RE.search(abs_u):
                return
            if _is_supplementary(abs_u, supp_markers):
                if abs_u not in supplementary_urls:
                    supplementary_urls.append(abs_u)
                return

            rewritten, trap_reason = _rewrite_reader_trap(abs_u, trap_markers)
            if trap_reason:
                if abs_u not in ignored_trap_urls:
                    ignored_trap_urls.append(abs_u)
                if rewritten:
                    if rewritten not in rewritten_trap_urls:
                        rewritten_trap_urls.append(rewritten)
                    if rewritten not in pdf_urls:
                        pdf_urls.append(rewritten)
                return

            if abs_u not in pdf_urls:
                pdf_urls.append(abs_u)

        # If current page_url itself is an ASM /doi/epub/ trap page, automatically rewrite it!
        if page_url:
            rewritten_page, page_trap = _rewrite_reader_trap(page_url, trap_markers)
            if page_trap and rewritten_page and "/doi/epub/" in page_url.lower():
                ignored_trap_urls.append(page_url)
                rewritten_trap_urls.append(rewritten_page)
                pdf_urls.append(rewritten_page)

        # Strategy A: <meta name="citation_pdf_url">
        for meta in soup.find_all("meta"):
            key = _clean_text(meta.get("name") or meta.get("property")).lower()
            content = _clean_text(meta.get("content"))
            if content and (key == "citation_pdf_url" or key.endswith("pdf_url")):
                _record_candidate(content)

        # Strategy B: <a>, <button>, <link>, <iframe>, <embed>, <object>
        for node in soup.find_all(["a", "button", "link", "iframe", "embed", "object"]):
            href = _clean_text(
                node.get("href")
                or node.get("src")
                or node.get("data")
                or node.get("data-pdf-url")
                or node.get("data-url")
                or node.get("data-href")
            )
            if not href:
                continue
            label = _clean_text(
                " ".join(
                    filter(
                        None,
                        [
                            node.get_text(" ", strip=True),
                            node.get("title"),
                            node.get("aria-label"),
                            " ".join(node.get("class") or []),
                        ],
                    )
                )
            ).lower()

            # Never treat a "Purchase PDF" / "Buy PDF" button as a free/entitled download link!
            if _PAYWALL_CTA_EXACT_RE.match(_clean_text(node.get_text(" ", strip=True))):
                continue

            lower_href = href.lower()
            abs_preview = _abs_url(href, page_url)
            if abs_preview and _is_supplementary(abs_preview, supp_markers):
                if abs_preview not in supplementary_urls:
                    supplementary_urls.append(abs_preview)
                continue

            content_type = _clean_text(node.get("type")).lower()
            is_pdf_like = (
                "pdf" in content_type
                or any(m.lower() in lower_href for m in pdf_url_markers)
                or any(m.lower() in label for m in pdf_text_markers)
                or any(t.lower() in lower_href for t in ("/doi/epub/", "/doi/epdf/", "/doi/reader/"))
            )
            if is_pdf_like:
                _record_candidate(href)
                # Also inspect ?file= / ?pdf= query params
                abs_u = _abs_url(href, page_url)
                if abs_u:
                    qs = parse_qs(urlparse(abs_u).query)
                    for k in ("file", "pdf", "url", "src"):
                        for val in qs.get(k, ()):
                            if ".pdf" in val.lower() or "/pdf" in val.lower():
                                _record_candidate(val)

        # Strategy C: inline script PDF URLs (e.g. PDFViewerApplicationOptions / SciEngine)
        for script in soup.find_all("script"):
            sc_text = script.string if script.string is not None else script.get_text(" ", strip=False)
            for m in _PDF_JS_URL_RE.finditer(str(sc_text or "")):
                _record_candidate(m.group(1))

        # 4. Final classification: paywall/no_entitlement vs pdf_available vs unknown
        has_entitled_signal = bool(institution_banner) or any(
            sig in main_text_lower for sig in _ENTITLED_TEXT_MARKERS
        )

        if matched_ne and not has_entitled_signal:
            return PageAnalysisResult(
                status="no_entitlement",
                pdf_urls=[],
                rewritten_trap_urls=rewritten_trap_urls,
                ignored_trap_urls=ignored_trap_urls,
                supplementary_urls=supplementary_urls,
                citation_doi=citation_doi or target_doi,
                institution_banner=institution_banner,
                reason=f"Paywall / no-entitlement markers matched: {', '.join(matched_ne[:4])}",
                matched_markers=matched_ne,
            )

        if pdf_urls:
            return PageAnalysisResult(
                status="pdf_available",
                pdf_urls=pdf_urls,
                rewritten_trap_urls=rewritten_trap_urls,
                ignored_trap_urls=ignored_trap_urls,
                supplementary_urls=supplementary_urls,
                citation_doi=citation_doi or target_doi,
                institution_banner=institution_banner,
                reason="Extracted verified PDF candidate URL(s)",
                matched_markers=rewritten_trap_urls,
            )

        if matched_ne:
            return PageAnalysisResult(
                status="no_entitlement",
                pdf_urls=[],
                rewritten_trap_urls=rewritten_trap_urls,
                ignored_trap_urls=ignored_trap_urls,
                supplementary_urls=supplementary_urls,
                citation_doi=citation_doi or target_doi,
                institution_banner=institution_banner,
                reason=f"No PDF found and paywall markers matched: {', '.join(matched_ne[:4])}",
                matched_markers=matched_ne,
            )

        return PageAnalysisResult(
            status="unknown",
            pdf_urls=[],
            rewritten_trap_urls=rewritten_trap_urls,
            ignored_trap_urls=ignored_trap_urls,
            supplementary_urls=supplementary_urls,
            citation_doi=citation_doi or target_doi,
            institution_banner=institution_banner,
            reason="No PDF candidate, auth gate, or paywall marker identified",
        )


__all__ = [
    "PageAnalysisResult",
    "PageStatus",
    "PublisherPageAnalyzer",
    "is_valid_pdf_payload",
]
