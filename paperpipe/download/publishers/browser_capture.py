"""Real-browser PDF capture with CDP Fetch interception and same-tab PDF clickers.

Pure-Python MIT module (cleanly inspired by MIT PaperSearch-v0.6.1/school):
1. Intercepts Chromium PDF streams at the CDP ``Fetch.requestPaused`` (Response)
   stage via ``Fetch.getResponseBody`` + HTTP 204 fulfillment so Chrome's built-in
   PDF viewer never swallows bytes and ``~/Downloads`` stays untouched.
2. Forces same-tab navigation (``target="_self"``) on ScienceDirect ``View PDF``
   (PII-bound, excluding recommended-articles column and ``mmc*`` supplements) and
   generic publisher PDF buttons, while also monitoring spawned popup tabs.
3. Handles PMC AWS JS Proof-of-Work reload waits, IEEE Xplore ``stamp.jsp`` PDF
   iframes, rendered-DOM ``no_entitlement`` / ``needs_human_auth`` detection, and
   read-only cookie export back into ``CarsiBroker``.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlparse

from ...auth.browser_pool import IsolatedBrowserPool
from ...auth.proxy import select_proxy_for_url
from ...core.config import DEFAULT_CN_NO_PROXY, PaperPipeConfig
from ...core.models import PaperRecord, canonicalize_doi
from ..oa.pdf_guard import check_pdf_bytes, write_validated_pdf
from .adapters_gxu import analyze_with_adapter
from .registry import PublisherRegistry, default_registry

logger = logging.getLogger(__name__)

CaptureStatus = Literal["archived", "no_entitlement", "needs_human_auth", "failed"]

CDP_PDF_URL_PATTERNS: tuple[str, ...] = (
    "*sciencedirectassets.com*",
    "*pdfft*",
    "*.pdf*",
    "*pmc.ncbi.nlm.nih.gov*/pdf/*",
    "*cdn.ncbi.nlm.nih.gov*",
    "*ieeexplore.ieee.org*/iel*",
    "*ieeexplore.ieee.org*/stampPDF/*",
    "*link.springer.com/content/pdf/*",
    "*spj.science.org*/doi/pdf/*",
    "*downloadpdf*",
    "*article-pdf*",
    "*/doi/pdf/*",
    "*/doi/pdfdirect/*",
)

_SUPP_URL_RE = re.compile(
    r"(?:mmc\d+|suppl(?:ement(?:ary)?)?|suppdata|suppl_file|supporting[-_ ]information|"
    r"appendix|datasheet|moesm\d*)",
    re.I,
)

_BOT_CHALLENGE_MARKERS: tuple[str, ...] = (
    "are you a robot",
    "please verify you are a human",
    "verify you are human",
    "just a moment",
    "attention required! | cloudflare",
    "cf-turnstile",
    "challenges.cloudflare.com",
    "bot verification",
    "human verification",
)

# MIT-adapted from PaperSearch-v0.6.1/school/adapters/elsevier/sciencedirect.py:
# Selects the article's own "View PDF" control (PII-matched, penalizing the right-hand
# recommended-articles column and skipping mmc/supplementary links) and rewrites
# target="_self" so the PDF stream stays inside the observed tab.
SCIENCEDIRECT_VIEW_PDF_JS = """
() => {
  const piiOf = (v) => {
    const m = /\\/pii\\/([0-9A-Za-z]+)/.exec(v || '');
    return m ? m[1].toUpperCase() : '';
  };
  const pagePii = piiOf(location.pathname);
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const hrefOf = (el) => {
    const raw = el.href || el.getAttribute('href') || el.getAttribute('formaction') || '';
    if (!raw) return '';
    try { return new URL(raw, location.href).href; } catch { return raw; }
  };
  const controls = [...document.querySelectorAll('a,button,[role="button"],input[type="button"],input[type="submit"]')]
    .filter(visible)
    .map((el) => {
      const r = el.getBoundingClientRect();
      const text = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '');
      const href = hrefOf(el);
      const hay = `${text} ${href} ${el.className || ''} ${el.id || ''}`.toLowerCase();
      const isPdf = /\\bview pdf\\b/.test(hay)
        || /\\bdownload pdf\\b/.test(hay)
        || hay.includes('/pdfft')
        || hay.includes('pdfreader');
      if (!isPdf) return null;
      const lp = piiOf(href);
      if (pagePii && lp && lp !== pagePii) return null;
      if (/mmc\\d+|supp|appendix|datasheet/.test(hay)) return null;
      const isRec = r.left > Math.max(900, window.innerWidth * 0.70);
      const score = (/^view pdf$/i.test(text) ? 120 : 0)
        + (r.top < 200 ? 60 : 0)
        + (href.includes('/pdfft') ? 30 : 0)
        - (isRec ? 150 : 0)
        - Math.max(0, r.top / 1000);
      return { el, text, href, score };
    })
    .filter(Boolean)
    .sort((a, b) => b.score - a.score);
  const t = controls[0];
  if (!t || t.score < 0) return null;
  if (t.el.tagName === 'A') t.el.setAttribute('target', '_self');
  t.el.click();
  return { text: t.text.slice(0, 120), href: t.href.slice(0, 500) };
}
"""

GENERIC_SAME_TAB_PDF_JS = """
() => {
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const hrefOf = (el) => {
    const raw = el.href || el.getAttribute('href') || '';
    if (!raw) return '';
    try { return new URL(raw, location.href).href; } catch { return raw; }
  };
  const badRe = /supp|mmc\\d+|appendix|datasheet|moesm|purchase|buy|rent|subscribe|login|signin|sign-in|shibboleth|epub/i;
  const goodTextRe = /^(?:download(?:\\s+chapter)?\\s+pdf|view\\s+pdf|full\\s+text\\s+pdf|pdf|全文下载|下载pdf|pdf下载)$/i;
  const goodHrefRe = /(?:\\/content\\/pdf\\/|\\/doi\\/pdf(?:direct)?\\/|\\/article-pdf\\/|\\/pdfft|downloadpdf|\\.pdf(?:\\?|$))/i;
  const controls = [...document.querySelectorAll('a,button,[role="button"]')]
    .filter(visible)
    .map((el) => {
      const r = el.getBoundingClientRect();
      const text = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
      const href = hrefOf(el);
      const hay = `${text} ${href}`;
      if (badRe.test(hay)) return null;
      const textMatch = goodTextRe.test(text);
      const hrefMatch = goodHrefRe.test(href);
      if (!textMatch && !hrefMatch) return null;
      const score = (textMatch ? 80 : 0) + (hrefMatch ? 40 : 0) + (r.top < 400 ? 20 : 0);
      return { el, text, href, score };
    })
    .filter(Boolean)
    .sort((a, b) => b.score - a.score);
  const t = controls[0];
  if (!t) return null;
  if (t.el.tagName === 'A') t.el.setAttribute('target', '_self');
  t.el.click();
  return { text: t.text.slice(0, 120), href: t.href.slice(0, 500) };
}
"""


@dataclass
class BrowserCaptureResult:
    """Structured outcome from a real-browser PDF capture attempt."""

    status: CaptureStatus
    detail: str = ""
    pdf_url: str = ""
    final_url: str = ""
    pdf_bytes: int = 0


def build_cdp_fetch_patterns(extra_patterns: Sequence[str] = ()) -> list[dict[str, str]]:
    """Build CDP ``Fetch.enable`` Response-stage patterns covering PDF endpoints."""
    merged = list(dict.fromkeys([*CDP_PDF_URL_PATTERNS, *extra_patterns]))
    return [{"urlPattern": pat, "requestStage": "Response"} for pat in merged if pat]


def is_supplementary_pdf_url(url: str) -> bool:
    """Return True if ``url`` points to a supplementary/appendix asset."""
    return bool(_SUPP_URL_RE.search(unquote(str(url or ""))))


def is_supplementary_pdf_bytes(pdf_bytes: bytes) -> bool:
    """Inspect page-1 text (via PyMuPDF) to reject standalone Supplementary Material PDFs."""
    try:
        import pymupdf
    except ImportError:
        return False
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            pages = len(doc)
            if pages <= 0 or pages > 12:
                return False
            p1 = re.sub(r"\s+", " ", doc[0].get_text("text"))[:600].lower()
        finally:
            doc.close()
    except Exception:
        return False
    if "abstract" in p1 or "research article" in p1 or "original article" in p1:
        return False
    return any(
        marker in p1[:400]
        for marker in (
            "supplementary material",
            "supplementary information",
            "supporting information",
            "supplementary appendix",
        )
    )


def decode_cdp_body(payload: dict[str, Any]) -> bytes:
    """Decode a CDP ``Fetch.getResponseBody`` response dict into raw bytes."""
    raw = str(payload.get("body") or "")
    if payload.get("base64Encoded"):
        return base64.b64decode(raw)
    return raw.encode("latin-1")


def should_intercept_cdp_response(
    url: str,
    status_code: int,
    headers: dict[str, str],
) -> bool:
    """Return True when a paused CDP Response is a main-article PDF candidate."""
    if not (200 <= int(status_code or 0) < 300):
        return False
    if is_supplementary_pdf_url(url):
        return False
    lower_headers = {str(k).lower(): str(v).lower() for k, v in headers.items()}
    ct = lower_headers.get("content-type", "")
    if "pdf" in ct:
        return True
    parsed_path = (urlparse(url).path or "").lower()
    if parsed_path.endswith(".pdf") and "html" not in ct:
        return True
    if "/pdfft" in parsed_path and ("octet-stream" in ct or not ct):
        return True
    return False


def is_bot_challenge_page(title: str, html_snippet: str, url: str = "") -> bool:
    """Detect Cloudflare Turnstile / human-verification challenges (never bypassed)."""
    hay = f"{title} {url} {html_snippet[:8000]}".lower()
    return any(marker in hay for marker in _BOT_CHALLENGE_MARKERS)


def extract_pmc_pdf_href(html: str, page_url: str) -> str:
    """Extract the primary article ``pdf/*.pdf`` URL from a PMC landing page."""
    matches = re.findall(r'href=["\']([^"\']*pdf/[^"\']+\.pdf[^"\']*)["\']', html or "", re.I)
    for raw in matches:
        resolved = urljoin(page_url, raw)
        if not is_supplementary_pdf_url(resolved):
            return resolved
    return ""


def extract_ieee_stamp_url(page_url: str) -> str:
    """Convert an IEEE Xplore ``/document/<id>`` URL into its PDF viewer ``stamp.jsp`` URL."""
    parsed = urlparse(page_url or "")
    if "ieeexplore.ieee.org" not in (parsed.hostname or "").lower():
        return ""
    m = re.search(r"/document/(\d+)", parsed.path)
    if not m:
        return ""
    return f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={m.group(1)}"


class CdpPdfInterceptor:
    """CDP ``Fetch.requestPaused`` (Response) PDF byte interceptor for Chromium tabs.

    Captures raw PDF bytes directly from Chromium's network layer before the
    built-in PDF viewer consumes the stream, fulfills captured PDFs with HTTP 204
    (preventing unwanted files in ``~/Downloads``), and always continues other
    responses (including 302 redirects) so navigation never stalls.
    """

    def __init__(
        self,
        context: Any,
        page: Any,
        *,
        extra_patterns: Sequence[str] = (),
        fulfill_captured_204: bool = True,
    ) -> None:
        self.context = context
        self.page = page
        self.patterns = build_cdp_fetch_patterns(extra_patterns)
        self.fulfill_captured_204 = fulfill_captured_204
        self.captured: list[tuple[bytes, str]] = []
        self._sessions: list[tuple[Any, Any]] = []
        self._popups: list[Any] = []
        self._popup_listener: Any = None
        self._attached = False

    def attach(self) -> CdpPdfInterceptor:
        if self._attached:
            return self
        self._attach_page(self.page)
        on_fn = getattr(self.context, "on", None)
        if callable(on_fn):
            def _on_popup(popup_page: Any) -> None:
                if popup_page is self.page:
                    return
                self._popups.append(popup_page)
                try:
                    self._attach_page(popup_page)
                except Exception:
                    pass

            self._popup_listener = _on_popup
            try:
                on_fn("page", _on_popup)
            except Exception:
                self._popup_listener = None
        self._attached = True
        return self

    def _attach_page(self, target_page: Any) -> None:
        new_cdp = getattr(self.context, "new_cdp_session", None)
        if not callable(new_cdp):
            return
        cdp = new_cdp(target_page)

        def _on_paused(event: dict[str, Any]) -> None:
            req_id = event.get("requestId", "")
            url = str((event.get("request") or {}).get("url") or "")
            status = int(event.get("responseStatusCode") or 0)
            headers = {
                str(h.get("name") or "").lower(): str(h.get("value") or "")
                for h in (event.get("responseHeaders") or [])
                if isinstance(h, dict)
            }
            completed = False
            try:
                if not self.captured and should_intercept_cdp_response(url, status, headers):
                    payload = cdp.send("Fetch.getResponseBody", {"requestId": req_id})
                    body = decode_cdp_body(payload if isinstance(payload, dict) else {})
                    if check_pdf_bytes(body) and not is_supplementary_pdf_bytes(body):
                        self.captured.append((body, url))
                        if self.fulfill_captured_204:
                            cdp.send(
                                "Fetch.fulfillRequest",
                                {
                                    "requestId": req_id,
                                    "responseCode": 204,
                                    "responseHeaders": [],
                                    "body": "",
                                },
                            )
                            completed = True
            except Exception as exc:
                logger.debug("cdp_pdf_intercept_error url=%s err=%s", url[:120], exc)
            finally:
                if not completed and req_id:
                    try:
                        cdp.send("Fetch.continueRequest", {"requestId": req_id})
                    except Exception:
                        pass

        cdp.on("Fetch.requestPaused", _on_paused)
        cdp.send("Fetch.enable", {"patterns": self.patterns})
        self._sessions.append((target_page, cdp))

    @property
    def best_capture(self) -> tuple[bytes, str] | None:
        return self.captured[0] if self.captured else None

    def close(self) -> None:
        if self._popup_listener is not None:
            rm = getattr(self.context, "remove_listener", None)
            if callable(rm):
                try:
                    rm("page", self._popup_listener)
                except Exception:
                    pass
            self._popup_listener = None
        for _, cdp in reversed(self._sessions):
            try:
                cdp.detach()
            except Exception:
                pass
        self._sessions.clear()
        for popup in reversed(self._popups):
            try:
                if not popup.is_closed():
                    popup.close()
            except Exception:
                pass
        self._popups.clear()
        self._attached = False

    def __enter__(self) -> CdpPdfInterceptor:
        return self.attach()

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class BrowserPdfCapturer:
    """End-to-end real-browser PDF capturer backed by ``IsolatedBrowserPool`` + CDP ``Fetch``."""

    def __init__(
        self,
        cfg: PaperPipeConfig,
        browser_pool: IsolatedBrowserPool,
        *,
        registry: PublisherRegistry | None = None,
        carsi_broker: Any | None = None,
        context_factory: Callable[..., AbstractContextManager[tuple[Any, Any]]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.browser_pool = browser_pool
        self.registry = registry or default_registry()
        self.carsi_broker = carsi_broker
        self._context_factory = context_factory

    def _open_context(
        self,
        channel: Literal["carsi", "webvpn"],
        *,
        proxy: dict[str, str] | None,
        headless: bool | None,
    ) -> AbstractContextManager[tuple[Any, Any]]:
        if self._context_factory is not None:
            return self._context_factory(channel, proxy=proxy, headless=headless)
        return self.browser_pool.open_channel_context(
            channel,
            headless=headless,
            proxy=proxy,
        )

    @staticmethod
    def _wait_for_capture(
        page: Any,
        interceptor: CdpPdfInterceptor,
        timeout_sec: float,
    ) -> bool:
        deadline = time.monotonic() + max(0.2, timeout_sec)
        while time.monotonic() < deadline:
            if interceptor.captured:
                return True
            wait_fn = getattr(page, "wait_for_timeout", None)
            if callable(wait_fn):
                wait_fn(500)
            else:
                time.sleep(0.2)
        return bool(interceptor.captured)

    def _sync_carsi_cookies_readonly(self, context: Any, channel: str) -> None:
        """Read cookies from the browser context and save valid CARSI cookies into JsonCookieStore."""
        if channel != "carsi" or self.carsi_broker is None:
            return
        try:
            cookies = context.cookies()
            if isinstance(cookies, list) and self.carsi_broker.has_carsi_auth_cookies(cookies):
                self.carsi_broker.save_session_cookies(cookies, publisher="carsi")
        except Exception:
            pass

    def capture(
        self,
        paper: PaperRecord,
        dest_pdf: Path,
        *,
        channel: Literal["carsi", "webvpn"] = "carsi",
        article_url: str = "",
        pub_id: str = "",
        headless: bool | None = None,
        wait_sec: float = 18.0,
        pow_wait_sec: float = 20.0,
        extra_cdp_patterns: Sequence[str] = (),
    ) -> BrowserCaptureResult:
        """Open the article in Chromium, handle site-specific PDF clickers, and intercept PDF bytes."""
        c_doi = canonicalize_doi(paper.doi)
        target_url = article_url or paper.url or (f"https://doi.org/{c_doi}" if c_doi else "")
        if not target_url:
            return BrowserCaptureResult(status="failed", detail="missing_article_url_and_doi")

        proxy = select_proxy_for_url(
            target_url,
            extra_no_proxy=self.cfg.cn_no_proxy or DEFAULT_CN_NO_PROXY,
        )
        proxy_cfg = {"server": proxy} if proxy else None
        nav_timeout_ms = max(15000, int(self.cfg.browser_timeout_sec * 1000))

        with self._open_context(channel, proxy=proxy_cfg, headless=headless) as (context, page):
            with CdpPdfInterceptor(context, page, extra_patterns=extra_cdp_patterns) as interceptor:
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                except Exception as exc:
                    if not interceptor.captured:
                        return BrowserCaptureResult(
                            status="failed",
                            detail=f"browser_nav_error:{type(exc).__name__}:{exc}",
                            final_url=str(getattr(page, "url", "") or target_url),
                        )

                if interceptor.captured:
                    return self._finalize_captured(interceptor, dest_pdf, context, channel, target_url)

                final_url = str(getattr(page, "url", "") or target_url)
                host = (urlparse(final_url).hostname or "").lower()

                # Wait for JS hydration (ScienceDirect renders #body & View PDF asynchronously)
                if "sciencedirect.com" in host:
                    wait_sel = getattr(page, "wait_for_selector", None)
                    if callable(wait_sel):
                        try:
                            wait_sel("#body", state="attached", timeout=8000)
                        except Exception:
                            pass
                    self._wait_for_capture(page, interceptor, min(2.5, wait_sec))
                else:
                    self._wait_for_capture(page, interceptor, min(2.5, wait_sec))

                if interceptor.captured:
                    return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                final_url = str(getattr(page, "url", "") or target_url)
                host = (urlparse(final_url).hostname or "").lower()
                title = str(page.title() or "") if callable(getattr(page, "title", None)) else ""
                html = str(page.content() or "") if callable(getattr(page, "content", None)) else ""

                if is_bot_challenge_page(title, html, final_url):
                    return BrowserCaptureResult(
                        status="needs_human_auth",
                        detail="cloudflare_or_bot_challenge",
                        final_url=final_url,
                    )

                analysis = analyze_with_adapter(
                    html,
                    final_url,
                    key=pub_id,
                    doi=c_doi,
                    journal=paper.journal,
                    http_status=200,
                    registry=self.registry,
                )

                # --- Strategy 1: ScienceDirect PII-bound same-tab "View PDF" clicker ---
                if "sciencedirect.com" in host:
                    clicked = None
                    try:
                        clicked = page.evaluate(SCIENCEDIRECT_VIEW_PDF_JS)
                    except Exception as exc:
                        logger.debug("sciencedirect_view_pdf_eval_error: %s", exc)
                    if isinstance(clicked, dict) and (clicked.get("text") or clicked.get("href")):
                        if self._wait_for_capture(page, interceptor, wait_sec):
                            return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
                        href = str(clicked.get("href") or "")
                        if href and not is_supplementary_pdf_url(href):
                            try:
                                page.goto(href, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                            except Exception:
                                pass
                            if self._wait_for_capture(page, interceptor, min(12.0, wait_sec)):
                                return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
                    if analysis.status == "no_entitlement":
                        return BrowserCaptureResult(
                            status="no_entitlement",
                            detail=analysis.reason or "sciencedirect_no_entitlement",
                            final_url=final_url,
                        )
                    if analysis.status == "needs_human_auth":
                        return BrowserCaptureResult(
                            status="needs_human_auth",
                            detail=analysis.reason or "sciencedirect_needs_human_auth",
                            final_url=final_url,
                        )

                # --- Strategy 2: PMC AWS JS Proof-of-Work wait ---
                if "pmc.ncbi.nlm.nih.gov" in host:
                    pmc_pdf = extract_pmc_pdf_href(html, final_url)
                    if pmc_pdf:
                        try:
                            page.goto(pmc_pdf, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                        except Exception:
                            pass
                        if self._wait_for_capture(page, interceptor, pow_wait_sec):
                            return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                # --- Honor rendered-DOM entitlement / auth verdicts before generic clicks ---
                lower_html = html.lower()
                is_chapter_paywall = (
                    any(m in lower_html for m in ("buy chapter", "buy this chapter", "buy book"))
                    and not any(m in lower_html for m in ("download chapter pdf", "download pdf", "download book pdf"))
                    and not analysis.pdf_urls
                )
                if analysis.status == "no_entitlement" or is_chapter_paywall:
                    return BrowserCaptureResult(
                        status="no_entitlement",
                        detail=analysis.reason or "browser_no_entitlement",
                        final_url=final_url,
                    )
                if analysis.status == "needs_human_auth":
                    return BrowserCaptureResult(
                        status="needs_human_auth",
                        detail=analysis.reason or "browser_needs_human_auth",
                        final_url=final_url,
                    )

                # --- Strategy 3: IEEE Xplore stamp.jsp PDF viewer iframe ---
                ieee_stamp = extract_ieee_stamp_url(final_url)
                if ieee_stamp:
                    try:
                        page.goto(ieee_stamp, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                    except Exception:
                        pass
                    if self._wait_for_capture(page, interceptor, wait_sec):
                        return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                # --- Strategy 4: Generic same-tab PDF button click ---
                try:
                    clicked = page.evaluate(GENERIC_SAME_TAB_PDF_JS)
                except Exception:
                    clicked = None
                if isinstance(clicked, dict) and (clicked.get("text") or clicked.get("href")):
                    if self._wait_for_capture(page, interceptor, min(12.0, wait_sec)):
                        return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                # --- Strategy 5: Direct same-tab navigation to extracted PDF links ---
                for raw_pdf in analysis.pdf_urls[:3]:
                    resolved = urljoin(final_url, raw_pdf)
                    if is_supplementary_pdf_url(resolved):
                        continue
                    try:
                        page.goto(resolved, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                    except Exception:
                        pass
                    if self._wait_for_capture(page, interceptor, min(12.0, wait_sec)):
                        return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                self._sync_carsi_cookies_readonly(context, channel)
                return BrowserCaptureResult(
                    status="failed",
                    detail=analysis.reason or "browser_no_valid_pdf",
                    final_url=str(getattr(page, "url", "") or final_url),
                )

    def _finalize_captured(
        self,
        interceptor: CdpPdfInterceptor,
        dest_pdf: Path,
        context: Any,
        channel: str,
        final_url: str,
    ) -> BrowserCaptureResult:
        cap = interceptor.best_capture
        if cap is None:
            return BrowserCaptureResult(status="failed", detail="empty_capture", final_url=final_url)
        pdf_bytes, pdf_url = cap
        vr = write_validated_pdf(pdf_bytes, dest_pdf)
        self._sync_carsi_cookies_readonly(context, channel)
        if not vr.valid:
            return BrowserCaptureResult(
                status="failed",
                detail=vr.reason or "invalid_captured_pdf",
                pdf_url=pdf_url,
                final_url=final_url,
            )
        return BrowserCaptureResult(
            status="archived",
            detail=f"browser_cdp:{pdf_url[:140]}",
            pdf_url=pdf_url,
            final_url=final_url,
            pdf_bytes=len(pdf_bytes),
        )


__all__ = [
    "BrowserCaptureResult",
    "BrowserPdfCapturer",
    "CDP_PDF_URL_PATTERNS",
    "CdpPdfInterceptor",
    "GENERIC_SAME_TAB_PDF_JS",
    "SCIENCEDIRECT_VIEW_PDF_JS",
    "build_cdp_fetch_patterns",
    "decode_cdp_body",
    "extract_ieee_stamp_url",
    "extract_pmc_pdf_href",
    "is_bot_challenge_page",
    "is_supplementary_pdf_bytes",
    "is_supplementary_pdf_url",
    "should_intercept_cdp_response",
]
