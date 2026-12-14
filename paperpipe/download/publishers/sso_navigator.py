"""Automated institutional SSO / WAYF navigator & platform PDF candidate rewriter.

Pure-Python MIT module (cleanly adapted from MIT PaperSearch-v0.6.1/school
``batch_institution.py`` / ``batch_login.py`` + Guangxi University CARSI rules):
1. Drives publisher institutional sign-in entries (Elsevier, Springer/Nature,
   Atypon, Silverchair/OUP, IEEE/SeamlessAccess, RSC, IOP, SAGE, ACM, Cambridge,
   ProQuest, EBSCOhost, JSTOR, SIAM, and CNKI/Wanfang/Chaoxing/CARSI DS).
2. Enforces strict safety guards: NEVER fills institution names into IdP login
   forms (e.g. ``idp.gxu.edu.cn``), NEVER touches password/2FA fields, and NEVER
   attempts to bypass CAPTCHAs or Cloudflare Turnstile.
3. In headed/attached-browser mode, waits boundedly in-place while the user
   completes 2FA or Cloudflare verification and resumes PDF capture in the exact
   same live tab. In headless mode, returns ``needs_human_auth`` immediately so
   automated background runs never stall.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

from ...core.config import PaperPipeConfig
from .model import PublisherProfile

logger = logging.getLogger(__name__)

MAX_CHOOSER_REPEATS = 3

_DEFAULT_SSO_TEXT_MARKERS: tuple[str, ...] = (
    "access through your institution",
    "sign in through your institution",
    "sign in via your institution",
    "log in via an institution",
    "login via institution",
    "log in through your institution",
    "institutional sign in",
    "institutional login",
    "institutional access",
    "access via your institution",
    "sign in with your institution",
    "shibboleth",
    "carsi",
    "carsi登录",
    "机构登录",
    "校外访问",
    "通过机构登录",
)

_FEDERATION_MARKERS: tuple[str, ...] = (
    "carsi",
    "china cernet",
    "cernet federation",
    "china academic",
    "carsi联盟",
    "中国教育和科研计算机网",
)

_MODAL_INSTITUTION_INPUT_SELECTORS: tuple[str, ...] = (
    "input.inst-typeahead-input",
    'input[aria-label="Search for your Institution"]',
    'input[aria-label*="Institution" i]',
    "#searchInstitution",
    "#bdd-email",
    "input#autocomplete-input",
    "#institution-search",
    "#idpSelectInput",
    "#schoolName",
    'input[name="institution"]',
    'input[id*="institution" i]',
    'input[placeholder*="institution" i]',
    'input[placeholder*="学校"]',
    'input[placeholder*="机构"]',
)

_GENERIC_INSTITUTION_INPUT_SELECTORS: tuple[str, ...] = (
    *_MODAL_INSTITUTION_INPUT_SELECTORS,
    "#university",
    "#orgName",
    'input[name="org"]',
    'input[name="school"]',
    'input[id*="school" i]',
    'input[placeholder*="university" i]',
    'input[placeholder*="organization" i]',
    'input[placeholder*="高校"]',
    'input[type="search"]',
)

_WAYF_URL_MARKERS: tuple[str, ...] = (
    "ds.carsi.edu.cn",
    "wayf.",
    "seamlessaccess.org",
    "fsso.cnki.net",
    "fsso.wanfangdata.com.cn",
    "fsso.zhizhen.com",
    "/user/institution/login",
    "/action/ssostart",
    "/shibboleth",
    "/wayf",
    "/institution-login",
    "/institutional-login",
    "carsioauth",
    "ssologin",
    "authtype=shib",
    "login.ebsco.com",
    "wayfinder.openathens.net",
)

_IDP_LOGIN_URL_MARKERS: tuple[str, ...] = (
    "/idp/profile/saml",
    "/idp/authn",
    "/authserver/login",
    "/cas/login",
    "login.openathens.net",
)

_CHINESE_UI_HOST_SUFFIXES: tuple[str, ...] = (
    ".cn",
    "carsi.edu.cn",
    "cnki.net",
    "wanfangdata.com.cn",
    "zhizhen.com",
    "rdfybk.com",
    "pishu.com.cn",
    "airitilibrary.cn",
    "cei.cn",
    "cqvip.com",
)

_ATYPON_HOSTS: tuple[str, ...] = (
    "pubs.acs.org",
    "onlinelibrary.wiley.com",
    "www.tandfonline.com",
    "tandfonline.com",
    "ascelibrary.org",
    "journals.asm.org",
    "www.icevirtuallibrary.com",
    "pubsonline.informs.org",
    "www.annualreviews.org",
    "www.science.org",
    "spj.science.org",
    "epubs.siam.org",
    "dl.acm.org",
    "journals.sagepub.com",
    "www.worldscientific.com",
    "www.emerald.com",
)

_DISMISS_COOKIE_JS = """
() => {
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const directSelectors = [
    '#onetrust-accept-btn-handler',
    'button#accept-recommended-btn-handler',
    'button[data-cc-action="accept"]',
    'button.cc-button--accept',
    'button.cc-btn',
    'a.cc-btn',
    'button[aria-label*="close" i][class*="cookie" i]',
  ];
  for (const sel of directSelectors) {
    const el = document.querySelector(sel);
    if (el && visible(el)) {
      el.click();
      return { clicked: sel };
    }
  }
  const btns = [...document.querySelectorAll('button,a[role="button"],a.cc-btn')].filter(visible);
  for (const el of btns) {
    const t = norm(el.innerText || el.textContent || '');
    if (/^(accept all cookies|accept cookies|accept & close|accept all|i accept|got it|同意并继续|接受并关闭|关闭此同意横幅)$/.test(t)) {
      el.click();
      return { clicked: t };
    }
  }
  return null;
}
"""

_ELSEVIER_LEAVE_EMAIL_STEP_JS = """
() => {
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const emailInput = document.querySelector('input[type="email"], input#bdd-email[type="email"]');
  if (!emailInput || !visible(emailInput)) return null;
  const controls = [...document.querySelectorAll('a,button')].filter(visible);
  for (const el of controls) {
    const t = norm(el.innerText || el.textContent || '');
    if (t.includes('sign in via your institution') || t.includes('access through your institution') || t.includes('other institution')) {
      if (el.tagName === 'A') el.setAttribute('target', '_self');
      el.click();
      return { text: t.slice(0, 100) };
    }
  }
  return null;
}
"""

_HAS_PASSWORD_OR_2FA_FORM_JS = """
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const pw = [...document.querySelectorAll('input[type="password"]')].some(visible);
  const body = (document.body ? document.body.innerText : '').toLowerCase();
  const has2fa = /短信验证码|动态口令|扫码登录|微信扫码|two-factor|duo security|verification code|enter password|统一身份认证/.test(body);
  return { hasPassword: pw, has2fa: has2fa };
}
"""

_CLICK_IDP_CONSENT_JS = """
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  if ([...document.querySelectorAll('input[type="password"]')].some(visible)) {
    return null;
  }
  const proceed = document.querySelector(
    'input[name="_eventId_proceed"], button[name="_eventId_proceed"]'
  );
  if (proceed && visible(proceed)) {
    proceed.click();
    return { clicked: '_eventId_proceed' };
  }
  const body = (document.body ? document.body.innerText : '').toLowerCase();
  const title = (document.title || '').toLowerCase();
  const isConsent = /information to be provided|release of information|attribute release|属性释放|授权以下信息|信息发布|将向.*提供以下信息/.test(body + ' ' + title);
  if (!isConsent) return null;
  for (const el of [...document.querySelectorAll('button,input[type="submit"]')].filter(visible)) {
    const t = (el.innerText || el.textContent || el.value || '').trim().toLowerCase();
    if (/^(accept|continue|agree|allow|确定|同意|接受|继续)$/.test(t)) {
      el.click();
      return { clicked: t };
    }
  }
  return null;
}
"""

_CLICK_SSO_ENTRY_JS = """
(payload) => {
  const markers = (payload && payload.markers) || [];
  const aliases = (payload && payload.aliases) || [];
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
  const badRe = /buy|purchase|rent|subscribe|recommend|cart|register|create account|forgot|logout|sign out|log out|退出|remote access/i;
  const controls = [...document.querySelectorAll('a,button,[role="button"],input[type="submit"],input[type="button"]')]
    .filter(visible)
    .map((el) => {
      const text = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '');
      const lower = text.toLowerCase();
      const href = hrefOf(el);
      const hrefLower = href.toLowerCase();
      if (!text && !href) return null;
      if (badRe.test(lower)) return null;
      let score = 0;
      for (const alias of aliases) {
        const a = alias.toLowerCase();
        if (a && lower.includes(a) && (lower.includes('access') || lower.includes('sign in') || lower.includes('log in') || lower.includes('通过'))) {
          score += 180;
          break;
        }
      }
      for (const m of markers) {
        if (m && lower.includes(m)) {
          score += (m.includes('carsi') ? 130 : 100);
          break;
        }
      }
      if (/shibboleth|wayf|ssostart|institution\\/login|carsioauth|carsilogin|authtype=shib|seamlessaccess/.test(hrefLower)) {
        score += 80;
      }
      if (score <= 0) return null;
      const r = el.getBoundingClientRect();
      score -= Math.min(40, Math.max(0, r.top / 100));
      return { el, text, href, score };
    })
    .filter(Boolean)
    .sort((a, b) => b.score - a.score);

  const best = controls[0];
  if (!best) return null;
  if (best.el.tagName === 'A') best.el.setAttribute('target', '_self');
  best.el.click();
  return { text: best.text.slice(0, 120), href: best.href.slice(0, 300), score: best.score };
}
"""

_CLICK_MATCHING_TEXT_JS = """
(payload) => {
  const targets = (payload && payload.targets) || [];
  const preferExact = Boolean(payload && payload.preferExact);
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const candidates = [...document.querySelectorAll(
    'a,button,[role="option"],[role="menuitem"],li,div[class*="option" i],div[class*="result" i],div[class*="item" i],span[class*="option" i]'
  )]
    .filter(visible)
    .map((el) => {
      const text = norm(el.innerText || el.textContent || '');
      if (!text || text.length > 180) return null;
      const lower = text.toLowerCase();
      let score = 0;
      for (const rawTarget of targets) {
        const t = (rawTarget || '').toLowerCase();
        if (!t) continue;
        if (lower === t) {
          score = Math.max(score, 200);
        } else if (lower.includes(t)) {
          score = Math.max(score, preferExact ? 110 : 140);
        }
      }
      if (score <= 0) return null;
      if (el.tagName === 'A' || el.tagName === 'BUTTON' || el.getAttribute('role') === 'option') {
        score += 30;
      }
      score -= Math.min(30, text.length / 6);
      return { el, text, score };
    })
    .filter(Boolean)
    .sort((a, b) => b.score - a.score);

  const best = candidates[0];
  if (!best) return null;
  if (best.el.tagName === 'A') best.el.setAttribute('target', '_self');
  best.el.click();
  return { text: best.text.slice(0, 120), score: best.score };
}
"""

_CLICK_CONTINUE_JS = """
() => {
  const norm = (v) => (v || '').toString().replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const controls = [...document.querySelectorAll('button,input[type="submit"],a[role="button"],a.btn,a.button')]
    .filter(visible);
  for (const el of controls) {
    const t = norm(el.innerText || el.textContent || el.value || '');
    if (/^(continue|go|proceed|access through.*|sign in|log in|前往|确定|进入|登录|立即登录)$/.test(t)) {
      if (el.tagName === 'A') el.setAttribute('target', '_self');
      el.click();
      return { text: t.slice(0, 80) };
    }
  }
  return null;
}
"""


@dataclass(frozen=True)
class InstitutionIdentity:
    """Resolved institutional SSO identity (default Guangxi University CARSI)."""

    code: str
    name: str
    english_name: str
    aliases: tuple[str, ...]
    idp_entity_id: str
    idp_hosts: tuple[str, ...]
    federation: str = "CARSI"


@dataclass
class SsoNavigationOutcome:
    """Outcome of automated institutional SSO/WAYF navigation."""

    state: Literal["ready", "needs_human_auth", "no_entitlement", "unchanged"]
    detail: str = ""
    final_url: str = ""
    events: tuple[str, ...] = ()


def resolve_institution_identity(cfg: PaperPipeConfig) -> InstitutionIdentity:
    """Build normalized institutional aliases & IdP host guardrails from config."""
    inst = cfg.institution
    name = (inst.name or "广西大学").strip()
    english = (inst.english_name or "Guangxi University").strip()
    eid = (inst.idp_entity_id or "https://idp.gxu.edu.cn/idp/shibboleth").strip()

    aliases: list[str] = []
    for candidate in (name, english):
        if candidate and candidate not in aliases:
            aliases.append(candidate)
    if "guangxi university" in english.lower() or "广西大学" in name:
        for extra in ("广西大学（GuangXi University）", "GuangXi University", "GXU"):
            if extra not in aliases:
                aliases.append(extra)
    elif inst.code:
        aliases.append(inst.code.upper())

    idp_hosts: list[str] = []
    parsed_eid = urlparse(eid)
    if parsed_eid.hostname:
        idp_hosts.append(parsed_eid.hostname.lower())
    if "gxu.edu.cn" in eid.lower() or inst.code.lower() == "gxu":
        for host in ("idp.gxu.edu.cn", "authserver.gxu.edu.cn"):
            if host not in idp_hosts:
                idp_hosts.append(host)

    return InstitutionIdentity(
        code=(inst.code or "gxu").strip().lower(),
        name=name,
        english_name=english,
        aliases=tuple(aliases),
        idp_entity_id=eid,
        idp_hosts=tuple(idp_hosts),
        federation=(inst.federation or "CARSI").strip().upper(),
    )


def is_idp_login_url(url: str, identity: InstitutionIdentity) -> bool:
    """Return True if ``url`` is the school's own IdP / CAS / OpenAthens credential host."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if host and any(host == ih or host.endswith(f".{ih}") for ih in identity.idp_hosts):
        return True
    if host == "login.openathens.net":
        return True
    if host.startswith(("idp.", "authserver.", "cas.", "sso.")) and host.endswith(".edu.cn"):
        return True
    return any(sig in f"{host}{path}" for sig in _IDP_LOGIN_URL_MARKERS)


def is_wayf_or_chooser_url(url: str, profile: PublisherProfile | None = None) -> bool:
    """Return True if ``url`` is an institutional WAYF, CARSI DS, or publisher SSO chooser."""
    low = (url or "").lower()
    if any(marker in low for marker in _WAYF_URL_MARKERS):
        return True
    if profile is not None:
        for marker in profile.auth_url_markers:
            m = marker.lower().strip()
            if m and m in low and "login.openathens.net" not in low:
                return True
    return False


def has_institution_session_banner(html: str, identity: InstitutionIdentity) -> bool:
    """Return True if rendered page already shows the configured institution signed in."""
    if not html:
        return False
    low = html[:32000].lower()
    positive_prefixes = (
        "brought to you by",
        "access provided by",
        "institution:",
        "authenticated via",
        "signed in via",
        "welcome,",
        "机构用户",
        "当前机构",
        "欢迎来自",
    )
    for alias in identity.aliases:
        a = alias.lower().strip()
        if not a or len(a) < 3:
            continue
        if a in low:
            for prefix in positive_prefixes:
                if prefix in low:
                    return True
            if f"access through {a}" not in low and (
                f"provided by {a}" in low
                or f"brought to you by {a}" in low
                or f"欢迎 {a}" in low
                or f"欢迎您，{a}" in low
                or ("at-institution" in low and a in low)
            ):
                return True
    return False


def pick_institution_query(url: str, html: str, identity: InstitutionIdentity) -> str:
    """Pick Chinese or English institution query string based on WAYF locale."""
    host = (urlparse(url or "").hostname or "").lower()
    if any(host.endswith(suffix) or suffix in host for suffix in _CHINESE_UI_HOST_SUFFIXES):
        return identity.name
    if re.search(r"[\u4e00-\u9fff]{3,}", (html or "")[:4000]):
        return identity.name
    return identity.english_name or identity.name


def rewrite_platform_pdf_candidates(
    article_url: str,
    doi: str = "",
    profile: PublisherProfile | None = None,
) -> list[str]:
    """Derive deterministic publisher/platform PDF URLs (articles, book chapters, newspapers)."""
    candidates: list[str] = []

    def _add(u: str) -> None:
        u = (u or "").strip()
        if u and u not in candidates:
            candidates.append(u)

    parsed = urlparse(article_url or "")
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    # 1. Profile pdf_source_path_templates & pdf_url_templates
    if profile is not None:
        if doi:
            for u in profile.pdf_urls(doi):
                _add(u)
        for tmpl in profile.pdf_source_path_templates:
            if tmpl.domain.lower() in host and path.startswith(tmpl.path_prefix):
                rendered = tmpl.path_template.replace("{source_path}", path.rstrip("/"))
                if doi:
                    rendered = rendered.replace("{doi}", doi)
                if "{" not in rendered:
                    _add(urljoin(article_url, rendered))

    # 2. Atypon family (ACS, Wiley, T&F, ASCE, ASM, ICE, INFORMS, Annual Reviews, SIAM, Science, ACM, SAGE)
    if any(host == h or host.endswith(f".{h}") for h in _ATYPON_HOSTS):
        m = re.search(r"/doi/(?:epdf|abs|full|book|pdf)/(.+?)(?:\?|$)", path)
        doi_part = m.group(1).rstrip("/") if m else doi
        if doi_part:
            scheme_host = f"{parsed.scheme or 'https'}://{host}"
            _add(f"{scheme_host}/doi/pdf/{doi_part}?download=true")
            _add(f"{scheme_host}/doi/pdf/{doi_part}")
            _add(f"{scheme_host}/doi/pdfdirect/{doi_part}?download=true")

    # 3. SpringerLink (articles, book chapters, full books) & Nature
    if "link.springer.com" in host:
        m = re.search(r"/(?:article|chapter|book|protocol)/(.+?)(?:\?|$)", path)
        target_doi = m.group(1).rstrip("/") if m else doi
        if target_doi:
            _add(f"https://link.springer.com/content/pdf/{target_doi}.pdf")
    elif "nature.com" in host and "/articles/" in path and not path.endswith(".pdf"):
        _add(f"{parsed.scheme or 'https'}://{host}{path.rstrip('/')}.pdf")

    # 4. IEEE Xplore (articles & IEL/IET e-books)
    if "ieeexplore.ieee.org" in host:
        m = re.search(r"/(?:document|book)/(\d+)", path)
        if m:
            _add(f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={m.group(1)}")

    # 5. RSC (articles & e-book chapters)
    if "pubs.rsc.org" in host:
        if "/articlelanding/" in path.lower():
            _add(re.sub(r"/articlelanding/", "/articlepdf/", article_url, flags=re.I))
        elif "/chapterlanding/" in path.lower():
            _add(re.sub(r"/chapterlanding/", "/chapterpdf/", article_url, flags=re.I))

    # 6. IOPscience
    if "iopscience.iop.org" in host and "/article/" in path and not path.rstrip("/").endswith("/pdf"):
        _add(f"{parsed.scheme or 'https'}://{host}{path.rstrip('/')}/pdf")

    # 7. JSTOR
    if "jstor.org" in host:
        m = re.search(r"/stable/([^/?#]+)", path)
        if m and not path.startswith("/stable/pdf/"):
            _add(f"https://www.jstor.org/stable/pdf/{m.group(1)}.pdf")

    return candidates


class SsoNavigator:
    """Stateful institutional SSO / WAYF navigator bound to a configured institution."""

    def __init__(
        self,
        cfg: PaperPipeConfig,
        *,
        bot_challenge_fn: Callable[[str, str, str], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.identity = resolve_institution_identity(cfg)
        self._is_bot_challenge = bot_challenge_fn

    def _safe_url(self, page: Any) -> str:
        return str(getattr(page, "url", "") or "")

    def _safe_title(self, page: Any) -> str:
        fn = getattr(page, "title", None)
        if not callable(fn):
            return ""
        try:
            return str(fn() or "")
        except Exception:
            return ""

    def _safe_html(self, page: Any) -> str:
        fn = getattr(page, "content", None)
        if not callable(fn):
            return ""
        try:
            return str(fn() or "")
        except Exception:
            return ""

    @staticmethod
    def _wait_ms(page: Any, ms: int) -> None:
        fn = getattr(page, "wait_for_timeout", None)
        if callable(fn):
            try:
                fn(ms)
                return
            except Exception:
                pass
        time.sleep(max(0.05, ms / 1000.0))

    def dismiss_cookie_banners(self, page: Any) -> bool:
        try:
            res = page.evaluate(_DISMISS_COOKIE_JS)
            return bool(res)
        except Exception:
            return False

    def has_password_or_2fa(self, page: Any) -> bool:
        try:
            res = page.evaluate(_HAS_PASSWORD_OR_2FA_FORM_JS)
            if isinstance(res, dict):
                return bool(res.get("hasPassword") or res.get("has2fa"))
        except Exception:
            pass
        html = self._safe_html(page)[:16000].lower()
        return 'type="password"' in html or "type='password'" in html or "统一身份认证" in html

    def try_auto_consent_idp(self, page: Any) -> bool:
        """Click Shibboleth attribute-release consent when already authenticated at IdP."""
        cur_url = self._safe_url(page)
        if not is_idp_login_url(cur_url, self.identity):
            return False
        if self.has_password_or_2fa(page):
            return False
        try:
            res = page.evaluate(_CLICK_IDP_CONSENT_JS)
            if res:
                self._wait_ms(page, 1800)
                return True
        except Exception:
            pass
        return False

    def _open_ieee_modal(self, page: Any) -> bool:
        """Open IEEE Xplore's Angular institutional sign-in modal (MIT PaperSearch-v0.6.1 adapted)."""
        cur_url = self._safe_url(page)
        if "ieeexplore.ieee.org" not in (urlparse(cur_url).hostname or "").lower():
            return False
        locator_fn = getattr(page, "locator", None)
        if not callable(locator_fn):
            return False
        try:
            search = locator_fn("input.inst-typeahead-input").first
            if search.is_visible(timeout=400):
                return False
        except Exception:
            pass
        try:
            entry = locator_fn("a.inst-sign-in").first
            if not entry.is_visible(timeout=1000):
                return False
            entry.click(timeout=4000)
            self._wait_ms(page, 1200)
        except Exception:
            return False
        # SeamlessAccess step inside the IEEE modal ("Access Through Your Institution")
        try:
            role_fn = getattr(page, "get_by_role", None)
            if callable(role_fn):
                seamless = role_fn("button", name="Access Through Your Institution").first
                if seamless.is_visible(timeout=2000):
                    seamless.click(timeout=4000)
                    self._wait_ms(page, 1200)
        except Exception:
            pass
        return True

    def click_sso_entry(self, page: Any, profile: PublisherProfile | None = None) -> dict[str, Any] | None:
        """Find and click the publisher's institutional login entry in the same tab."""
        cur_url = self._safe_url(page)
        if is_idp_login_url(cur_url, self.identity):
            return None
        html = self._safe_html(page)
        if has_institution_session_banner(html, self.identity):
            return None

        if self._open_ieee_modal(page):
            return {"text": "ieee-institutional-sign-in", "href": cur_url, "score": 200}

        markers = list(
            dict.fromkeys(
                [
                    *(m.lower() for m in (profile.sso_text_markers if profile else ()) if m),
                    *_DEFAULT_SSO_TEXT_MARKERS,
                ]
            )
        )
        try:
            res = page.evaluate(
                _CLICK_SSO_ENTRY_JS,
                {"markers": markers, "aliases": list(self.identity.aliases)},
            )
        except Exception as exc:
            logger.debug("click_sso_entry_error: %s", exc)
            return None
        if isinstance(res, dict) and (res.get("text") or res.get("href")):
            self._wait_ms(page, 1800)
            return res
        return None

    def _has_visible_institution_input(
        self,
        page: Any,
        profile: PublisherProfile | None = None,
    ) -> bool:
        """Return True if an explicit institutional WAYF/modal search input is currently visible."""
        locator_fn = getattr(page, "locator", None)
        if not callable(locator_fn):
            return False
        selectors = list(
            dict.fromkeys(
                [
                    *(profile.institution_input_selectors if profile else ()),
                    *_MODAL_INSTITUTION_INPUT_SELECTORS,
                ]
            )
        )
        for sel in selectors:
            if sel.strip() == 'input[type="search"]':
                continue
            try:
                if locator_fn(sel).first.is_visible(timeout=250):
                    return True
            except Exception:
                continue
        return False

    def _try_fill_institution_input(
        self,
        page: Any,
        query: str,
        profile: PublisherProfile | None = None,
        *,
        strict_modal_only: bool = False,
    ) -> bool:
        base_selectors = (
            _MODAL_INSTITUTION_INPUT_SELECTORS if strict_modal_only else _GENERIC_INSTITUTION_INPUT_SELECTORS
        )
        selectors = list(
            dict.fromkeys(
                [
                    *(profile.institution_input_selectors if profile else ()),
                    *base_selectors,
                ]
            )
        )
        locator_fn = getattr(page, "locator", None)
        if not callable(locator_fn):
            return False

        for sel in selectors:
            try:
                inp = locator_fn(sel).first
                if not inp.is_visible(timeout=500):
                    continue
                # Safety check: never fill password inputs on account forms
                itype = (inp.get_attribute("type") or "").lower()
                if itype == "password":
                    continue
                inp.fill("", timeout=2000)
                try:
                    # Keystroke typing triggers Angular/React typeahead widgets (IEEE, Springer, etc.)
                    inp.type(query, delay=30, timeout=5000)
                except Exception:
                    inp.fill(query, timeout=3000)
                self._wait_ms(page, 1300)

                # First try explicit profile result selectors, then text-matching click
                clicked_opt = False
                for res_sel in (profile.institution_result_selectors if profile else ()):
                    try:
                        opt = locator_fn(res_sel).first
                        if opt.is_visible(timeout=1200):
                            opt.click(timeout=2000)
                            clicked_opt = True
                            break
                    except Exception:
                        continue
                if not clicked_opt:
                    hit = page.evaluate(
                        _CLICK_MATCHING_TEXT_JS,
                        {"targets": list(self.identity.aliases), "preferExact": False},
                    )
                    clicked_opt = bool(hit)
                if not clicked_opt:
                    try:
                        inp.press("Enter", timeout=2000)
                    except Exception:
                        pass
                self._wait_ms(page, 1200)
                try:
                    page.evaluate(_CLICK_CONTINUE_JS)
                except Exception:
                    pass
                self._wait_ms(page, 1500)
                return True
            except Exception:
                continue
        return False

    def select_institution_on_wayf(
        self,
        page: Any,
        profile: PublisherProfile | None = None,
        *,
        strict_modal_only: bool = False,
    ) -> str:
        """Select CARSI / Guangxi University on a WAYF or publisher chooser page.

        Returns a short action tag when an interaction was made, or ``""`` otherwise.
        """
        cur_url = self._safe_url(page)
        if is_idp_login_url(cur_url, self.identity):
            return ""
        html = self._safe_html(page)
        if has_institution_session_banner(html, self.identity):
            return ""

        # 1. Escape Elsevier email-first account screen to institutional chooser
        try:
            escaped = page.evaluate(_ELSEVIER_LEAVE_EMAIL_STEP_JS)
            if escaped:
                self._wait_ms(page, 1500)
                return "escaped_email_step"
        except Exception:
            pass

        # 2. Direct click if remembered institution ("广西大学" / "Guangxi University") is visible
        try:
            direct = page.evaluate(
                _CLICK_MATCHING_TEXT_JS,
                {"targets": list(self.identity.aliases), "preferExact": True},
            )
            if direct:
                self._wait_ms(page, 1200)
                try:
                    page.evaluate(_CLICK_CONTINUE_JS)
                except Exception:
                    pass
                self._wait_ms(page, 1200)
                return "clicked_institution_direct"
        except Exception:
            pass

        # 3. Search input fill + dropdown click (WAYF / SeamlessAccess / CARSI DS / CNKI FSSO / IEEE modal)
        query = pick_institution_query(cur_url, html, self.identity)
        if self._try_fill_institution_input(page, query, profile, strict_modal_only=strict_modal_only):
            return f"filled_institution:{query}"

        # 4. Federation picker fallback (click CARSI / China CERNET Federation to reveal school list)
        try:
            fed = page.evaluate(
                _CLICK_MATCHING_TEXT_JS,
                {"targets": list(_FEDERATION_MARKERS), "preferExact": False},
            )
            if fed:
                self._wait_ms(page, 1500)
                return "clicked_federation_carsi"
        except Exception:
            pass

        return ""

    @staticmethod
    def _bring_to_front(page: Any) -> None:
        fn = getattr(page, "bring_to_front", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def drive_institutional_login(
        self,
        page: Any,
        *,
        article_url: str,
        profile: PublisherProfile | None = None,
        is_headed: bool = False,
        interactive_wait_sec: float = 0.0,
        is_ready_fn: Callable[[Any], bool] | None = None,
        max_steps: int = 8,
    ) -> SsoNavigationOutcome:
        """Drive automated SSO/WAYF selection, waiting in-place for user 2FA/Cloudflare if headed."""
        events: list[str] = []
        chooser_hits: dict[str, int] = {}
        returned_article = False
        human_deadline = time.monotonic() + max(0.0, interactive_wait_sec) if is_headed else 0.0

        for _ in range(max_steps):
            if is_ready_fn is not None and is_ready_fn(page):
                return SsoNavigationOutcome(
                    state="ready",
                    detail="pdf_or_session_ready",
                    final_url=self._safe_url(page),
                    events=tuple(events),
                )

            self.dismiss_cookie_banners(page)
            cur_url = self._safe_url(page)
            title = self._safe_title(page)
            html = self._safe_html(page)

            # 1. Bot challenge / Cloudflare Turnstile: bring tab to front & wait in headed mode, never bypass
            if self._is_bot_challenge is not None and self._is_bot_challenge(title, html, cur_url):
                if is_headed and time.monotonic() < human_deadline:
                    self._bring_to_front(page)
                    events.append("waiting_human_challenge")
                    if self._wait_for_human_transition(
                        page,
                        human_deadline,
                        is_ready_fn=is_ready_fn,
                        still_blocked_fn=lambda p: bool(
                            self._is_bot_challenge
                            and self._is_bot_challenge(
                                self._safe_title(p),
                                self._safe_html(p),
                                self._safe_url(p),
                            )
                        ),
                    ):
                        events.append("human_challenge_cleared")
                        continue
                return SsoNavigationOutcome(
                    state="needs_human_auth",
                    detail="cloudflare_or_bot_challenge",
                    final_url=cur_url,
                    events=tuple(events),
                )

            # 2. School IdP login host (e.g., idp.gxu.edu.cn)
            if is_idp_login_url(cur_url, self.identity):
                if self.try_auto_consent_idp(page):
                    events.append("auto_idp_consent")
                    continue
                if is_headed and time.monotonic() < human_deadline:
                    self._bring_to_front(page)
                    events.append("waiting_human_idp")
                    if self._wait_for_human_transition(
                        page,
                        human_deadline,
                        is_ready_fn=is_ready_fn,
                        still_blocked_fn=lambda p: is_idp_login_url(self._safe_url(p), self.identity)
                        and not self.try_auto_consent_idp(p),
                    ):
                        events.append("human_idp_completed")
                        continue
                return SsoNavigationOutcome(
                    state="needs_human_auth",
                    detail="idp_login_or_2fa_required",
                    final_url=cur_url,
                    events=tuple(events),
                )

            # 3. Already signed in as configured institution -> stop SSO and let capturer grab PDF
            if has_institution_session_banner(html, self.identity):
                events.append("institution_session_detected")
                return SsoNavigationOutcome(
                    state="ready",
                    detail="institution_session_active",
                    final_url=cur_url,
                    events=tuple(events),
                )

            # 4. WAYF / institutional chooser page
            if is_wayf_or_chooser_url(cur_url, profile):
                key = cur_url.split("?", 1)[0]
                chooser_hits[key] = chooser_hits.get(key, 0) + 1
                if chooser_hits[key] > MAX_CHOOSER_REPEATS:
                    if article_url and not returned_article:
                        returned_article = True
                        events.append("chooser_circuit_breaker_reload_article")
                        try:
                            page.goto(article_url, wait_until="domcontentloaded", timeout=45000)
                            self._wait_ms(page, 1500)
                            continue
                        except Exception:
                            pass
                    return SsoNavigationOutcome(
                        state="needs_human_auth",
                        detail="wayf_chooser_loop",
                        final_url=cur_url,
                        events=tuple(events),
                    )
                action = self.select_institution_on_wayf(page, profile)
                if action:
                    events.append(action)
                    continue
                if is_headed and time.monotonic() < human_deadline:
                    events.append("waiting_human_wayf")
                    if self._wait_for_human_transition(
                        page,
                        human_deadline,
                        is_ready_fn=is_ready_fn,
                        still_blocked_fn=lambda p: self._safe_url(p).split("?", 1)[0] == key,
                    ):
                        events.append("human_wayf_completed")
                        continue
                return SsoNavigationOutcome(
                    state="needs_human_auth",
                    detail="wayf_institution_selection_required",
                    final_url=cur_url,
                    events=tuple(events),
                )

            # 4.5 In-page institutional modal already open (e.g. IEEE Xplore input.inst-typeahead-input)
            if self._has_visible_institution_input(page, profile):
                modal_action = self.select_institution_on_wayf(page, profile, strict_modal_only=True)
                if modal_action:
                    events.append(modal_action)
                    continue

            # 5. Publisher landing page: try clicking institutional login CTA
            clicked = self.click_sso_entry(page, profile)
            if clicked is not None:
                events.append(f"clicked_sso:{clicked.get('text', '')[:40]}")
                continue

            # 6. Fallback: publisher page may inline a WAYF widget without changing URL
            inline_action = self.select_institution_on_wayf(page, profile, strict_modal_only=True)
            if inline_action:
                events.append(inline_action)
                continue

            break

        return SsoNavigationOutcome(
            state="unchanged",
            detail="no_further_sso_steps",
            final_url=self._safe_url(page),
            events=tuple(events),
        )

    def _wait_for_human_transition(
        self,
        page: Any,
        deadline: float,
        *,
        is_ready_fn: Callable[[Any], bool] | None,
        still_blocked_fn: Callable[[Any], bool],
    ) -> bool:
        while time.monotonic() < deadline:
            if is_ready_fn is not None and is_ready_fn(page):
                return True
            try:
                if not still_blocked_fn(page):
                    self._wait_ms(page, 1000)
                    return True
            except Exception:
                return True
            self._wait_ms(page, 1200)
        return False


__all__ = [
    "InstitutionIdentity",
    "MAX_CHOOSER_REPEATS",
    "SsoNavigationOutcome",
    "SsoNavigator",
    "has_institution_session_banner",
    "is_idp_login_url",
    "is_wayf_or_chooser_url",
    "pick_institution_query",
    "resolve_institution_identity",
    "rewrite_platform_pdf_candidates",
]
