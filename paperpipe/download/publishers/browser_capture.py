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
import os
import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlparse

from ...auth.browser_pool import AttachedContextProxy, IsolatedBrowserPool
from ...core.config import DEFAULT_CN_NO_PROXY, PaperPipeConfig
from ...core.models import PaperRecord, canonicalize_doi
from ..oa.pdf_guard import check_pdf_bytes, write_validated_pdf
from .adapters_gxu import analyze_with_adapter
from .registry import PublisherRegistry, default_registry
from .sso_navigator import (
    SsoNavigator,
    has_institution_session_banner,
    is_idp_login_url,
    is_wayf_or_chooser_url,
    rewrite_platform_pdf_candidates,
)

logger = logging.getLogger(__name__)

CaptureStatus = Literal["archived", "no_entitlement", "needs_human_auth", "failed"]

CDP_PDF_URL_PATTERNS: tuple[str, ...] = (
    "*pdf.sciencedirectassets.com*",
    "*pdfft*",
    "*.pdf*",
    "*pmc.ncbi.nlm.nih.gov*/pdf/*",
    "*cdn.ncbi.nlm.nih.gov*",
    "*ieeexplore.ieee.org*/iel*",
    "*ieeexplore.ieee.org*/stampPDF/*",
    "*link.springer.com/content/pdf/*",
    "*spj.science.org*/doi/pdf/*",
    "*pubs.acs.org*/article-pdf/*",
    "*pubs.rsc.org*/articlepdf/*",
    "*pubs.rsc.org*/chapterpdf/*",
    "*iopscience.iop.org*/pdf*",
    "*silverchair-cdn*pdf*",
    "*academic.oup.com*article-pdf*",
    "*dl.acm.org/doi/pdf/*",
    "*journals.sagepub.com/doi/pdf/*",
    "*cambridge.org*core*services*content/view*",
    "*proquest.com*pdf*",
    "*ebscohost.com*contentprovider*",
    "*ebscohost.com*pdf*",
    "*jstor.org/stable/pdf/*",
    "*epubs.siam.org/doi/pdf/*",
    "*downloadpdf*",
    "*article-pdf*",
    "*/doi/pdf/*",
    "*/doi/pdfdirect/*",
    "*/doi/epdf/*",
    "*cnki.net*download*",
    "*cnki.net*dflag=pdf*",
    "*wanfangdata.com.cn*download*",
    "*rdfybk.com*download*",
    "*pishu.com.cn*download*",
    "*zhizhen.com*download*",
    "*airitilibrary.cn*download*",
)

_SUPP_URL_RE = re.compile(
    r"(?:mmc\d+|suppl(?:ement(?:ary)?)?|suppdata|suppl_file|supporting[-_ ]information|"
    r"appendix|datasheet|moesm\d*)",
    re.I,
)

_BOT_CHALLENGE_MARKERS: tuple[str, ...] = (
    "are you a robot",
    "please verify you are a human",
    "please confirm you are a human",
    "verify you are human",
    "just a moment",
    "请稍候",
    "attention required! | cloudflare",
    "cf-turnstile",
    "cf-turnstile-response",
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
  const badRe = /supp|mmc\\d+|appendix|datasheet|moesm|purchase|buy|rent|subscribe|login|signin|sign-in|shibboleth|epub|caj下载/i;
  const goodTextRe = /^(?:download(?:\\s+(?:chapter|book|article|full\\s+text))?\\s+pdf|view\\s+pdf|pdf\\s+full\\s+text|full\\s+text\\s+pdf|get\\s+pdf|pdf|全文下载|下载pdf|pdf下载|整本下载|分章下载|下载全文|在线阅读pdf)$/i;
  const goodHrefRe = /(?:\\/content\\/pdf\\/|\\/doi\\/pdf(?:direct)?\\/|\\/article-pdf\\/|\\/articlepdf\\/|\\/chapterpdf\\/|\\/stable\\/pdf\\/|\\/pdfft|downloadpdf|contentprovider|dflag=pdf|\\.pdf(?:\\?|$))/i;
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


def extract_ieee_pdf_urls(page_url: str) -> list[str]:
    """Derive direct IEEE Xplore PDF stream & stamp viewer URLs from ``/document/<id>`` or ``/book/<id>``."""
    parsed = urlparse(page_url or "")
    if "ieeexplore.ieee.org" not in (parsed.hostname or "").lower():
        return []
    m = re.search(r"/(?:document|book)/(\d+)", parsed.path)
    if not m:
        qs_m = re.search(r"arnumber=(\d+)", parsed.query or "")
        if not qs_m:
            return []
        arnumber = qs_m.group(1)
    else:
        arnumber = m.group(1)
    return [
        f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=",
        f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={arnumber}",
    ]


def extract_ieee_stamp_url(page_url: str) -> str:
    """Convert an IEEE Xplore ``/document/<id>`` or ``/book/<id>`` URL into its PDF ``stamp.jsp`` URL."""
    parsed = urlparse(page_url or "")
    if "ieeexplore.ieee.org" not in (parsed.hostname or "").lower():
        return ""
    m = re.search(r"/(?:document|book)/(\d+)", parsed.path)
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
        sso_navigator: SsoNavigator | None = None,
    ) -> None:
        self.cfg = cfg
        self.browser_pool = browser_pool
        self.registry = registry or default_registry()
        self.carsi_broker = carsi_broker
        self._context_factory = context_factory
        self.sso_navigator = sso_navigator or SsoNavigator(
            cfg,
            bot_challenge_fn=is_bot_challenge_page,
        )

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

    @staticmethod
    def _resolve_interactive_wait_sec(is_headed: bool, interactive_wait_sec: float | None) -> float:
        if interactive_wait_sec is not None:
            return max(0.0, float(interactive_wait_sec))
        if not is_headed:
            return 0.0
        raw = os.environ.get("PAPERPIPE_INTERACTIVE_WAIT_SEC", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return 120.0

    def _try_context_request_pdf(
        self,
        context: Any,
        url: str,
        dest_pdf: Path,
        channel: str,
        final_url: str,
    ) -> BrowserCaptureResult | None:
        """Fetch a direct/iframe PDF URL using the authenticated browser context's cookie jar."""
        if not url or is_supplementary_pdf_url(url):
            return None
        req_api = getattr(context, "request", None)
        get_fn = getattr(req_api, "get", None) if req_api is not None else None
        if not callable(get_fn):
            return None
        headers = {"Referer": final_url} if final_url.startswith(("http://", "https://")) else {}
        try:
            resp = get_fn(url, headers=headers, timeout=30000) if headers else get_fn(url, timeout=30000)
            if not getattr(resp, "ok", False):
                return None
            body = resp.body()
            if not isinstance(body, (bytes, bytearray)):
                return None
            raw = bytes(body)
            if not check_pdf_bytes(raw) or is_supplementary_pdf_bytes(raw):
                return None
            vr = write_validated_pdf(raw, dest_pdf)
            self._sync_carsi_cookies_readonly(context, channel)
            if not vr.valid:
                return None
            return BrowserCaptureResult(
                status="archived",
                detail=f"browser_ctx_req:{url[:140]}",
                pdf_url=url,
                final_url=final_url,
                pdf_bytes=len(raw),
            )
        except Exception as exc:
            logger.debug("browser_ctx_request_pdf_error url=%s err=%s", url[:120], exc)
            return None

    def _try_embedded_iframe_pdf(
        self,
        page: Any,
        context: Any,
        dest_pdf: Path,
        channel: str,
        final_url: str,
    ) -> BrowserCaptureResult | None:
        """Extract embedded PDF ``<iframe src>`` / ``<embed src>`` (IEEE stamp, ProQuest, EBSCO, CN readers)."""
        try:
            srcs = page.evaluate(
                """() => [...document.querySelectorAll('iframe[src],embed[src],object[data]')]
                  .map(el => el.src || el.getAttribute('src') || el.getAttribute('data') || '')
                  .filter(u => /pdf|getpdf|contentprovider|download/i.test(u))
                  .slice(0, 4)"""
            )
        except Exception:
            return None
        if not isinstance(srcs, list):
            return None
        for raw_src in srcs:
            resolved = urljoin(final_url, str(raw_src or "").strip())
            hit = self._try_context_request_pdf(context, resolved, dest_pdf, channel, final_url)
            if hit is not None:
                return hit
        return None

    def _try_pdf_strategies(
        self,
        *,
        page: Any,
        context: Any,
        interceptor: CdpPdfInterceptor,
        dest_pdf: Path,
        channel: str,
        final_url: str,
        html: str,
        analysis: Any,
        profile: Any,
        c_doi: str,
        nav_timeout_ms: int,
        wait_sec: float,
        pow_wait_sec: float,
    ) -> BrowserCaptureResult | None:
        """Run site-specific & generic same-tab PDF capture strategies; return None if not captured."""
        host = (urlparse(final_url).hostname or "").lower()

        # --- Strategy 1: ScienceDirect PII-bound same-tab "View PDF" clicker (articles + book chapters) ---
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

        # --- Strategy 3: IEEE Xplore direct PDF stream + stamp.jsp iframe (articles & IEL/IET eBooks) ---
        for ieee_url in extract_ieee_pdf_urls(final_url):
            hit = self._try_context_request_pdf(context, ieee_url, dest_pdf, channel, final_url)
            if hit is not None:
                return hit
            try:
                page.goto(ieee_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            except Exception:
                pass
            if self._wait_for_capture(page, interceptor, min(10.0, wait_sec)):
                return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
            iframe_hit = self._try_embedded_iframe_pdf(page, context, dest_pdf, channel, str(getattr(page, "url", "") or final_url))
            if iframe_hit is not None:
                return iframe_hit

        # --- Strategy 4: Generic same-tab PDF button click (articles, books, newspapers, CN fulltext) ---
        try:
            clicked = page.evaluate(GENERIC_SAME_TAB_PDF_JS)
        except Exception:
            clicked = None
        if isinstance(clicked, dict) and (clicked.get("text") or clicked.get("href")):
            if self._wait_for_capture(page, interceptor, min(12.0, wait_sec)):
                return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
            iframe_hit = self._try_embedded_iframe_pdf(page, context, dest_pdf, channel, str(getattr(page, "url", "") or final_url))
            if iframe_hit is not None:
                return iframe_hit

        # --- Strategy 5: Direct navigation / authenticated context request to extracted + platform-rewritten PDF links ---
        meta_pdfs = re.findall(
            r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
            html or "",
            re.I,
        )
        candidate_urls: list[str] = []
        for raw_pdf in [
            *meta_pdfs[:2],
            *(analysis.pdf_urls[:4] if analysis else []),
            *rewrite_platform_pdf_candidates(final_url, c_doi, profile),
        ]:
            resolved = urljoin(final_url, raw_pdf)
            if resolved and resolved not in candidate_urls and not is_supplementary_pdf_url(resolved):
                candidate_urls.append(resolved)

        for resolved in candidate_urls[:4]:
            try:
                page.goto(resolved, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            except Exception:
                pass
            if self._wait_for_capture(page, interceptor, min(10.0, wait_sec)):
                return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
            cur_url = str(getattr(page, "url", "") or final_url)
            iframe_hit = self._try_embedded_iframe_pdf(page, context, dest_pdf, channel, cur_url)
            if iframe_hit is not None:
                return iframe_hit
            direct_hit = self._try_context_request_pdf(context, cur_url or resolved, dest_pdf, channel, final_url)
            if direct_hit is not None:
                return direct_hit

        return None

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
        auto_sso: bool = True,
        interactive_wait_sec: float | None = None,
    ) -> BrowserCaptureResult:
        """Open the article in Chromium, auto-drive CARSI SSO/WAYF if needed, and intercept PDF bytes."""
        c_doi = canonicalize_doi(paper.doi)
        target_url = article_url or paper.url or (f"https://doi.org/{c_doi}" if c_doi else "")
        if not target_url:
            return BrowserCaptureResult(status="failed", detail="missing_article_url_and_doi")

        decision = self.registry.route(
            doi=c_doi,
            url=target_url,
            journal=paper.journal,
            allow_site_fallback=True,
        )
        profile = decision.profile
        resolved_pub = pub_id or decision.adapter_key or (profile.key if profile and profile.key else "")

        # Inherit native OS/FlClash routing by default (matching MIT PaperSearch-v0.6.1/school)
        # so Chrome respects system PAC & CN direct bypass rules; honor explicit PAPERPIPE_BROWSER_PROXY.
        explicit_browser_proxy = os.environ.get("PAPERPIPE_BROWSER_PROXY", "").strip()
        proxy_cfg: dict[str, str] | None = None
        if explicit_browser_proxy and channel != "webvpn":
            proxy_cfg = {
                "server": explicit_browser_proxy,
                "bypass": self.cfg.cn_no_proxy or DEFAULT_CN_NO_PROXY,
            }
        nav_timeout_ms = max(15000, int(self.cfg.browser_timeout_sec * 1000))

        with self._open_context(channel, proxy=proxy_cfg, headless=headless) as (context, page):
            is_headed = (
                isinstance(context, AttachedContextProxy)
                or (headless is False)
                or (headless is None and not self.browser_pool.headless)
            )
            human_wait = self._resolve_interactive_wait_sec(is_headed, interactive_wait_sec)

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

                def _settle_and_read() -> tuple[str, str, str, str]:
                    cur = str(getattr(page, "url", "") or target_url)
                    h = (urlparse(cur).hostname or "").lower()
                    if "sciencedirect.com" in h:
                        wait_sel = getattr(page, "wait_for_selector", None)
                        if callable(wait_sel):
                            try:
                                wait_sel("#body", state="attached", timeout=8000)
                            except Exception:
                                pass
                    self._wait_for_capture(page, interceptor, min(2.5, wait_sec))
                    cur = str(getattr(page, "url", "") or target_url)
                    h = (urlparse(cur).hostname or "").lower()
                    t = str(page.title() or "") if callable(getattr(page, "title", None)) else ""
                    body_html = str(page.content() or "") if callable(getattr(page, "content", None)) else ""
                    return cur, h, t, body_html

                final_url, host, title, html = _settle_and_read()
                if interceptor.captured:
                    return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)

                sso_attempted = False

                def _run_sso_pass() -> BrowserCaptureResult | None:
                    nonlocal sso_attempted, final_url, host, title, html
                    sso_attempted = True
                    sso_out = self.sso_navigator.drive_institutional_login(
                        page,
                        article_url=target_url,
                        profile=profile,
                        is_headed=is_headed,
                        interactive_wait_sec=human_wait,
                        is_ready_fn=lambda _p: bool(interceptor.captured),
                    )
                    self._sync_carsi_cookies_readonly(context, channel)
                    if interceptor.captured:
                        return self._finalize_captured(interceptor, dest_pdf, context, channel, sso_out.final_url or final_url)
                    if sso_out.state == "needs_human_auth":
                        return BrowserCaptureResult(
                            status="needs_human_auth",
                            detail=sso_out.detail or "institutional_auth_required",
                            final_url=sso_out.final_url or final_url,
                        )
                    final_url, host, title, html = _settle_and_read()
                    if interceptor.captured:
                        return self._finalize_captured(interceptor, dest_pdf, context, channel, final_url)
                    return None

                # Gate 1: Immediate bot challenge / IdP login / WAYF chooser
                if (
                    is_bot_challenge_page(title, html, final_url)
                    or is_idp_login_url(final_url, self.sso_navigator.identity)
                    or is_wayf_or_chooser_url(final_url, profile)
                ):
                    if auto_sso:
                        early = _run_sso_pass()
                        if early is not None:
                            return early
                    elif is_bot_challenge_page(title, html, final_url):
                        return BrowserCaptureResult(
                            status="needs_human_auth",
                            detail="cloudflare_or_bot_challenge",
                            final_url=final_url,
                        )

                if is_bot_challenge_page(title, html, final_url):
                    return BrowserCaptureResult(
                        status="needs_human_auth",
                        detail="cloudflare_or_bot_challenge",
                        final_url=final_url,
                    )

                def _analyze(cur_html: str, cur_url: str) -> Any:
                    return analyze_with_adapter(
                        cur_html,
                        cur_url,
                        key=resolved_pub,
                        doi=c_doi,
                        journal=paper.journal,
                        http_status=200,
                        registry=self.registry,
                    )

                analysis = _analyze(html, final_url)

                # Gate 2: Rendered page explicitly asks for institutional sign-in (or IEEE modal needed) -> drive SSO
                needs_ieee_login = (
                    "ieeexplore.ieee.org" in host
                    and not has_institution_session_banner(html, self.sso_navigator.identity)
                    and ("institutional sign in" in html.lower() or "inst-sign-in" in html.lower())
                )
                if (
                    auto_sso
                    and not sso_attempted
                    and (analysis.status == "needs_human_auth" or needs_ieee_login)
                    and not has_institution_session_banner(html, self.sso_navigator.identity)
                ):
                    sso_res = _run_sso_pass()
                    if sso_res is not None:
                        return sso_res
                    analysis = _analyze(html, final_url)

                # Check no_entitlement / paywall BEFORE triggering unneeded clicks
                def _is_paywall(cur_html: str, cur_analysis: Any) -> bool:
                    low = cur_html.lower()
                    chapter_wall = (
                        any(m in low for m in ("buy chapter", "buy this chapter", "buy book", "purchase pdf"))
                        and not any(m in low for m in ("download chapter pdf", "download pdf", "download book pdf", "view pdf"))
                        and not cur_analysis.pdf_urls
                    )
                    return cur_analysis.status == "no_entitlement" or chapter_wall

                # ScienceDirect needs View PDF tried before failing on generic auth markers when entitled
                if "sciencedirect.com" in host:
                    sd_cap = self._try_pdf_strategies(
                        page=page,
                        context=context,
                        interceptor=interceptor,
                        dest_pdf=dest_pdf,
                        channel=channel,
                        final_url=final_url,
                        html=html,
                        analysis=analysis,
                        profile=profile,
                        c_doi=c_doi,
                        nav_timeout_ms=nav_timeout_ms,
                        wait_sec=wait_sec,
                        pow_wait_sec=pow_wait_sec,
                    )
                    if sd_cap is not None:
                        return sd_cap

                if _is_paywall(html, analysis):
                    # If not yet signed in as institution, try SSO once before declaring no_entitlement
                    if (
                        auto_sso
                        and not sso_attempted
                        and not has_institution_session_banner(html, self.sso_navigator.identity)
                    ):
                        sso_res = _run_sso_pass()
                        if sso_res is not None:
                            return sso_res
                        analysis = _analyze(html, final_url)
                    if _is_paywall(html, analysis):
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

                # Non-ScienceDirect (or post-SSO ScienceDirect) PDF extraction cascade
                if "sciencedirect.com" not in host or sso_attempted:
                    cap = self._try_pdf_strategies(
                        page=page,
                        context=context,
                        interceptor=interceptor,
                        dest_pdf=dest_pdf,
                        channel=channel,
                        final_url=final_url,
                        html=html,
                        analysis=analysis,
                        profile=profile,
                        c_doi=c_doi,
                        nav_timeout_ms=nav_timeout_ms,
                        wait_sec=wait_sec,
                        pow_wait_sec=pow_wait_sec,
                    )
                    if cap is not None:
                        return cap

                # Gate 3: PDF cascade failed on an unauthenticated landing page -> try SSO once & retry PDF
                if (
                    auto_sso
                    and not sso_attempted
                    and not has_institution_session_banner(html, self.sso_navigator.identity)
                ):
                    sso_res = _run_sso_pass()
                    if sso_res is not None:
                        return sso_res
                    analysis = _analyze(html, final_url)
                    if _is_paywall(html, analysis):
                        return BrowserCaptureResult(
                            status="no_entitlement",
                            detail=analysis.reason or "browser_no_entitlement",
                            final_url=final_url,
                        )
                    cap_retry = self._try_pdf_strategies(
                        page=page,
                        context=context,
                        interceptor=interceptor,
                        dest_pdf=dest_pdf,
                        channel=channel,
                        final_url=final_url,
                        html=html,
                        analysis=analysis,
                        profile=profile,
                        c_doi=c_doi,
                        nav_timeout_ms=nav_timeout_ms,
                        wait_sec=wait_sec,
                        pow_wait_sec=pow_wait_sec,
                    )
                    if cap_retry is not None:
                        return cap_retry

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
    "extract_ieee_pdf_urls",
    "extract_ieee_stamp_url",
    "extract_pmc_pdf_href",
    "is_bot_challenge_page",
    "is_supplementary_pdf_bytes",
    "is_supplementary_pdf_url",
    "should_intercept_cdp_response",
]
