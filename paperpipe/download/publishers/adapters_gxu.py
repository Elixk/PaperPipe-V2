"""Dedicated adapters for the 12 GXU international gap libraries + single-journal rules."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup

from .extractor import PageAnalysisResult, PublisherPageAnalyzer, is_resolver_host
from .model import PublisherProfile, SingleJournalRule
from .registry import PublisherRegistry, default_registry


class GXUPublisherAdapter:
    """Base adapter pairing declarative profile/rule metadata with specialized extraction."""

    key: str = ""
    analyzer: PublisherPageAnalyzer = PublisherPageAnalyzer()

    def carsi_login_url(
        self,
        profile: PublisherProfile | None = None,
        *,
        entity_id: str = "https://idp.gxu.edu.cn/idp/shibboleth",
        target_url: str = "",
    ) -> str:
        _ = (entity_id, target_url)
        return profile.carsi_entry_url if profile and profile.carsi_entry_url else ""

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        _ = (doi, page_url, html_text)
        return []

    def analyze_page(
        self,
        html_text: str,
        page_url: str = "",
        *,
        profile: PublisherProfile | None = None,
        journal_rule: SingleJournalRule | None = None,
        target_doi: str = "",
        http_status: int = 200,
    ) -> PageAnalysisResult:
        res = self.analyzer.analyze(
            html_text,
            page_url,
            profile=profile,
            journal_rule=journal_rule,
            target_doi=target_doi,
            http_status=http_status,
        )
        if res.status in ("needs_human_auth", "no_entitlement"):
            return res

        # Never fabricate/derive PDF links or upgrade to pdf_available on HTTP error pages,
        # WAF/bot challenge pages, unresolved doi.org pages, or unentitled/SPA pages.
        if (
            http_status >= 400
            or "http_error_or_not_found" in res.matched_markers
            or "waf_or_bot_challenge" in res.matched_markers
            or is_resolver_host(page_url)
        ):
            return res

        if res.status == "unknown":
            html_lower = (html_text or "").lower()
            has_entitled_or_pdf_signal = bool(
                res.institution_banner
                or "citation_pdf_url" in html_lower
                or "application/pdf" in html_lower
                or any(
                    tok in html_lower
                    for tok in (
                        "you have full access",
                        "access provided by",
                        "brought to you by",
                        "full text access",
                        "creative commons",
                        "已授权",
                    )
                )
            )
            if not has_entitled_or_pdf_signal:
                return res

        extra_urls = self.derive_pdf_urls(
            doi=target_doi or res.citation_doi,
            page_url=page_url,
            html_text=html_text,
        )
        merged = list(res.pdf_urls)
        for u in extra_urls:
            if u and u not in merged:
                merged.append(u)

        if merged and res.status == "unknown":
            res.status = "pdf_available"
            res.reason = f"Derived PDF URL via {self.__class__.__name__}"
        res.pdf_urls = merged
        return res


class ProQuestPQDTAdapter(GXUPublisherAdapter):
    key = "proquest-pqdt"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if any(tok in href.lower() for tok in ("openview/", "media.proquest.com", "fulltextpdf")):
                    urls.append(urljoin(page_url or "https://www.proquest.com", href))
        doc_match = re.search(r"/(?:docview|dissertations-theses)/[^/]+/(\d+)|/docview/(\d+)", page_url or "")
        if doc_match and not urls:
            doc_id = doc_match.group(1) or doc_match.group(2)
            urls.append(f"https://www.proquest.com/docview/{doc_id}/fulltextPDF")
        return list(dict.fromkeys(urls))


class EmeraldAdapter(GXUPublisherAdapter):
    key = "emerald"

    def carsi_login_url(
        self,
        profile: PublisherProfile | None = None,
        *,
        entity_id: str = "https://idp.gxu.edu.cn/idp/shibboleth",
        target_url: str = "",
    ) -> str:
        # Fix Emerald WAYF/Shibboleth entry: pass explicit IdP entityID to Shibboleth.sso/Login
        dest = target_url or "https://www.emerald.com/insight"
        return (
            "https://www.emerald.com/insight/Shibboleth.sso/Login"
            f"?entityID={quote(entity_id, safe='')}&target={quote(dest, safe='')}"
        )

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if doi:
            urls.append(f"https://www.emerald.com/insight/content/doi/{doi}/full/pdf")
        if page_url and "/full/html" in page_url.lower():
            urls.append(re.sub(r"/full/html", "/full/pdf", page_url, flags=re.I))
        return list(dict.fromkeys(urls))


class EBSCOhostAdapter(GXUPublisherAdapter):
    key = "ebscohost"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for node in soup.find_all(["a", "iframe", "embed"], href=True) + soup.find_all("iframe", src=True):
                target = str(node.get("href") or node.get("src") or "").strip()
                if any(tok in target.lower() for tok in ("pdfviewer", "contentprovider", "epdf")):
                    urls.append(urljoin(page_url or "https://search.ebscohost.com", target))
        return list(dict.fromkeys(urls))


class WebOfScienceAdapter(GXUPublisherAdapter):
    key = "webofscience"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        # WoS is a citation index; return outbound full-text/DOI targets if embedded
        urls: list[str] = []
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                txt = " ".join(a.get_text(" ", strip=True).split()).lower()
                if ("full text at publisher" in txt or "free full text" in txt) and href.startswith("http"):
                    urls.append(href)
        return list(dict.fromkeys(urls))


class CambridgeCoreAdapter(GXUPublisherAdapter):
    key = "cambridge-core"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if "/core/services/aop-cambridge-core/content/view/" in href:
                    urls.append(urljoin(page_url or "https://www.cambridge.org", href))
        return list(dict.fromkeys(urls))


class ASMAdapter(GXUPublisherAdapter):
    key = "asm"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if page_url and "/doi/epub/" in page_url.lower():
            urls.append(re.sub(r"/doi/epub/", "/doi/pdf/", page_url, flags=re.I))
        if doi:
            urls.append(f"https://journals.asm.org/doi/pdf/{doi}")
        return list(dict.fromkeys(urls))


class ASMEAdapter(GXUPublisherAdapter):
    key = "asme"


class ICEVirtualLibraryAdapter(GXUPublisherAdapter):
    key = "ice-virtual-library"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        if doi:
            return [f"https://www.icevirtuallibrary.com/doi/pdf/{doi}"]
        return []


class JSTORAdapter(GXUPublisherAdapter):
    key = "jstor"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if page_url and "/stable/" in page_url and "/stable/pdf/" not in page_url:
            parsed = urlparse(page_url)
            stable_id = parsed.path.split("/stable/", 1)[-1].strip("/")
            if stable_id:
                urls.append(f"https://www.jstor.org/stable/pdf/{stable_id}.pdf")
        if doi and "/" in doi:
            urls.append(f"https://www.jstor.org/stable/pdf/{doi.split('/', 1)[1]}.pdf")
        return list(dict.fromkeys(urls))


class INFORMSAdapter(GXUPublisherAdapter):
    key = "informs"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        if doi:
            return [f"https://pubsonline.informs.org/doi/pdf/{doi}"]
        return []


class GlobalSciencePressAdapter(GXUPublisherAdapter):
    key = "global-science-press"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if any(tok in href.lower() for tok in ("getpdf", "/download/", ".pdf")):
                    urls.append(urljoin(page_url or "https://global-sci.com", href))
        return list(dict.fromkeys(urls))


class SciEngineAdapter(GXUPublisherAdapter):
    """SciEngine (10.1360) adapter parsing HTML metadata, JSON payloads, and PDF API URLs."""

    key = "sciengine"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        base = page_url or "https://www.sciengine.com"
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for tag in soup.find_all(attrs={"data-pdf-url": True}):
                urls.append(urljoin(base, str(tag["data-pdf-url"])))
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if any(tok in href.lower() for tok in ("downloadpdf", "/doi/pdf/", "pdfpreview", "getfile")):
                    urls.append(urljoin(base, href))
            # Parse embedded JSON script state if present
            for script in soup.find_all("script"):
                raw = script.string or ""
                for match in re.finditer(r'"(?:pdfUrl|downloadPdfUrl)"\s*:\s*"([^"]+)"', raw):
                    urls.append(urljoin(base, match.group(1).replace("\\/", "/")))
        if doi:
            urls.append(f"https://www.sciengine.com/doi/pdf/{doi}")
            urls.append(
                f"https://www.sciengine.com/publisher/scp/journal/downloadPdf?doi={quote(doi, safe='')}"
            )
        return list(dict.fromkeys(urls))

    @staticmethod
    def parse_article_route_response(payload: str | dict[str, Any]) -> dict[str, str]:
        """Parse SciEngine v2 ``/sci-open/api/v1/open/article/route?doi=...`` JSON response."""
        data = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(data, dict):
            return {}
        nested = data.get("data")
        if not isinstance(nested, dict):
            return {}
        return {
            "article_base_id": str(nested.get("articleBaseId") or "").strip(),
            "path": str(nested.get("path") or "").strip(),
            "fla": str(nested.get("fla") or "").strip(),
        }

    @staticmethod
    def parse_pdf_api_response(payload: str | dict[str, Any]) -> str:
        """Extract direct PDF URL from SciEngine JSON API payload (v1 & v2 ``articleBaseId``)."""
        data = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(data, dict):
            return ""
        for key in ("pdfUrl", "downloadUrl", "url"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        nested = data.get("data")
        if isinstance(nested, dict):
            for key in ("pdfUrl", "downloadUrl", "url"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            base_id = str(nested.get("articleBaseId") or "").strip()
            if base_id:
                return f"https://www.sciengine.com/doi/pdf/{base_id}"
        return ""


class SugarIndustryAbstractsAdapter(GXUPublisherAdapter):
    """Single-journal adapter for Sugar Industry Abstracts (ISSN 0957-5022)."""

    key = "sugar-industry-abstracts"

    def derive_pdf_urls(self, doi: str = "", page_url: str = "", html_text: str = "") -> list[str]:
        urls: list[str] = []
        base = page_url or "https://www.cabidigitallibrary.org"
        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if "/doi/pdf/" in href.lower() or "fulltext" in href.lower():
                    urls.append(urljoin(base, href))
        if doi:
            urls.append(f"https://www.cabidigitallibrary.org/doi/pdf/{doi}")
        return list(dict.fromkeys(urls))


GXU_ADAPTERS: dict[str, type[GXUPublisherAdapter]] = {
    "proquest-pqdt": ProQuestPQDTAdapter,
    "emerald": EmeraldAdapter,
    "ebscohost": EBSCOhostAdapter,
    "webofscience": WebOfScienceAdapter,
    "cambridge-core": CambridgeCoreAdapter,
    "asm": ASMAdapter,
    "asme": ASMEAdapter,
    "ice-virtual-library": ICEVirtualLibraryAdapter,
    "jstor": JSTORAdapter,
    "informs": INFORMSAdapter,
    "global-science-press": GlobalSciencePressAdapter,
    "sciengine": SciEngineAdapter,
    "sugar-industry-abstracts": SugarIndustryAbstractsAdapter,
}


def get_gxu_adapter(key: str) -> GXUPublisherAdapter:
    cls = GXU_ADAPTERS.get(str(key or "").strip().lower(), GXUPublisherAdapter)
    return cls()


def analyze_with_adapter(
    html_text: str,
    page_url: str = "",
    *,
    key: str = "",
    doi: str = "",
    journal: str = "",
    issn: str = "",
    http_status: int = 200,
    registry: PublisherRegistry | None = None,
) -> PageAnalysisResult:
    """Route target through ``PublisherRegistry`` and analyze page with matching GXU adapter."""
    reg = registry or default_registry()
    profile = None
    rule = None
    adapter_key = key.strip().lower()

    if adapter_key and adapter_key in reg.profiles:
        profile = reg.profiles[adapter_key]
    decision = reg.route(doi=doi, url=page_url, journal=journal, issn=issn)
    if profile is None:
        profile = decision.profile
    if decision.journal_rule is not None:
        rule = decision.journal_rule
    if not adapter_key:
        adapter_key = decision.adapter_key or (profile.key if profile else "")

    adapter = get_gxu_adapter(adapter_key)
    return adapter.analyze_page(
        html_text,
        page_url,
        profile=profile,
        journal_rule=rule,
        target_doi=doi,
        http_status=http_status,
    )


__all__ = [
    "ASMAdapter",
    "ASMEAdapter",
    "CambridgeCoreAdapter",
    "EBSCOhostAdapter",
    "EmeraldAdapter",
    "GXU_ADAPTERS",
    "GXUPublisherAdapter",
    "GlobalSciencePressAdapter",
    "ICEVirtualLibraryAdapter",
    "INFORMSAdapter",
    "JSTORAdapter",
    "ProQuestPQDTAdapter",
    "SciEngineAdapter",
    "SugarIndustryAbstractsAdapter",
    "WebOfScienceAdapter",
    "analyze_with_adapter",
    "get_gxu_adapter",
]
