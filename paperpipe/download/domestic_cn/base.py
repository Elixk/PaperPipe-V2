"""Shared base classes, encoding, TLS, PDF/CAJ validation, and WebVPN URL utilities for domestic CN adapters."""

from __future__ import annotations

import binascii
import html as _html
import re
import ssl
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:
    from cryptography.hazmat.decrepit.ciphers.modes import CFB as _AES_CFB
except ImportError:  # pragma: no cover - older cryptography fallback
    from cryptography.hazmat.primitives.ciphers.modes import CFB as _AES_CFB

from pydantic import BaseModel, Field

from paperpipe.core.config import PaperPipeConfig, load_config
from paperpipe.core.models import (
    CandidatePaper,
    DownloadOutcome,
    PaperStatus,
    canonicalize_doi,
    is_chinese_doi,
    is_chinese_text,
)

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MIN_CN_PDF_BYTES = 512

_CAJ_MAGIC = (b"CAJ", b"KDH", b"NH", b"TEB")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2028-\u202f\ufeff]")
_CHARSET_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.I)

_FULLWIDTH_PUNCT = {
    "（": "(",
    "）": ")",
    "［": "[",
    "］": "]",
    "｛": "{",
    "｝": "}",
    "，": ",",
    "：": ":",
    "；": ";",
    "？": "?",
    "！": "!",
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "、": ",",
    "【": "[",
    "】": "]",
    "《": "<",
    "》": ">",
    "——": "-",
    "–": "-",
    "—": "-",
    "～": "~",
    "　": " ",
}

_SITE_TITLE_SUFFIX_RE = re.compile(
    r"\s*[-_|—]\s*(?:期刊-)?(?:万方数据知识服务平台|万方数据|中国知网|中国知网CNKI|"
    r"维普期刊官网.*|维普网.*|超星发现.*|百链云图书馆.*|读秀.*|"
    r"華藝線上圖書館.*|华艺线上图书馆.*|人大复印报刊资料.*|皮书数据库.*|中经网.*|"
    r"国家哲学社会科学文献中心.*)\s*$",
    re.I,
)

# Compact Traditional -> Simplified mapping covering common academic & Taiwanese/HK terms (Airiti, etc.).
_TRAD_TO_SIMP = str.maketrans(
    {
        "學": "学",
        "術": "术",
        "論": "论",
        "研": "研",
        "發": "发",
        "展": "展",
        "國": "国",
        "際": "际",
        "網": "网",
        "絡": "络",
        "資": "资",
        "庫": "库",
        "機": "机",
        "構": "构",
        "製": "制",
        "體": "体",
        "經": "经",
        "濟": "济",
        "農": "农",
        "業": "业",
        "種": "种",
        "傳": "传",
        "統": "统",
        "臺": "台",
        "灣": "湾",
        "語": "语",
        "實": "实",
        "驗": "验",
        "評": "评",
        "數": "数",
        "據": "据",
        "計": "计",
        "軟": "软",
        "電": "电",
        "腦": "脑",
        "圖": "图",
        "書": "书",
        "館": "馆",
        "報": "报",
        "誌": "志",
        "專": "专",
        "題": "题",
        "綜": "综",
        "應": "应",
        "設": "设",
        "分": "分",
        "係": "系",
        "模": "模",
        "優": "优",
        "問": "问",
        "結": "结",
        "討": "讨",
        "參": "参",
        "獻": "献",
        "與": "与",
        "對": "对",
        "於": "于",
        "為": "为",
        "從": "从",
        "這": "这",
        "個": "个",
        "們": "们",
        "會": "会",
        "時": "时",
        "間": "间",
        "過": "过",
        "進": "进",
        "動": "动",
        "態": "态",
        "變": "变",
        "響": "响",
        "關": "关",
        "比": "比",
        "較": "较",
        "區": "区",
        "環": "环",
        "氣": "气",
        "遺": "遗",
        "組": "组",
        "質": "质",
        "細": "细",
        "轉": "转",
        "錄": "录",
        "調": "调",
        "產": "产",
        "華": "华",
        "藝": "艺",
        "線": "线",
        "廣": "广",
        "東": "东",
        "亞": "亚",
        "導": "导",
        "檢": "检",
        "測": "测",
        "識": "识",
        "別": "别",
        "類": "类",
        "預": "预",
        "驅": "驱",
        "強": "强",
        "長": "长",
        "開": "开",
        "放": "放",
        "標": "标",
        "準": "准",
        "選": "选",
        "擇": "择",
        "現": "现",
        "代": "代",
        "歷": "历",
        "史": "史",
        "文": "文",
        "化": "化",
        "社": "社",
        "政": "政",
        "治": "治",
        "法": "法",
        "律": "律",
        "醫": "医",
        "藥": "药",
        "衛": "卫",
        "生": "生",
        "物": "物",
        "理": "理",
        "工": "工",
        "程": "程",
        "材": "材",
        "能": "能",
        "源": "源",
        "礦": "矿",
        "葉": "叶",
        "雜": "杂",
        "交": "交",
        "育": "育",
        "植": "植",
        "蟲": "虫",
        "病": "病",
        "菌": "菌",
        "抗": "抗",
        "旱": "旱",
        "鹽": "盐",
        "鹼": "碱",
        "土": "土",
        "壤": "壤",
        "肥": "肥",
        "複": "复",
        "訊": "讯",
        "息": "息",
        "處": "处",
        "節": "节",
        "點": "点",
        "視": "视",
        "覺": "觉",
        "義": "义",
        "雙": "双",
        "向": "向",
        "價": "价",
        "證": "证",
        "明": "明",
        "總": "总",
    }
)

_LOGIN_URL_MARKERS = (
    "login.cnki.net",
    "fsso.cnki.net",
    "fsso.wanfangdata.com.cn",
    "fsso.cqvip.com",
    "fsso.zhizhen.com",
    "idp.gxu.edu.cn",
    "ds.carsi.edu.cn",
    "shibboleth",
    "wayf",
    "/saml/",
    "/cas/login",
    "/sso/",
    "registlogin",
)

_LOGIN_HTML_MARKERS = (
    "请登录",
    "登录后",
    "机构登录",
    "校外访问",
    "统一身份认证",
    "carsi",
    "shibboleth",
    "选择您的学校",
    "選擇您的學校",
    "請登入",
    "個人登入",
    "機構登入",
    "账号登录",
    "扫码登录",
    "短信验证码",
)

_CARSI_WAYF_MARKERS = (
    "ds.carsi.edu.cn",
    "idp.gxu.edu.cn",
    "carsi",
    "shibboleth",
    "中国教育和科研计算机网统一认证",
    "选择所属机构",
    "请选择学校",
    "机构认证",
)

_NO_ENTITLEMENT_MARKERS = (
    "无下载权限",
    "暂无权限",
    "未购买",
    "未订购",
    "不在订购范围",
    "机构未订阅",
    "需要购买",
    "付费阅读",
    "余额不足",
    "no entitlement",
    "purchase pdf",
    "buy this article",
)


def create_legacy_tls_context() -> ssl.SSLContext:
    """Create a TLS SSLContext compatible with older Chinese academic servers (e.g., VIP/cqvip).

    Lowers OpenSSL cipher security level to ``@SECLEVEL=1`` (falling back gracefully
    where unsupported) and enables ``OP_LEGACY_SERVER_CONNECT`` for older TLS peers
    without disabling certificate validation.
    """
    ctx = ssl.create_default_context()
    for cipher_spec in ("DEFAULT:@SECLEVEL=1", "DEFAULT:@SECLEVEL=0", "ALL:!aNULL:!eNULL"):
        try:
            ctx.set_ciphers(cipher_spec)
            break
        except ssl.SSLError:
            continue
    legacy_flag = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    if legacy_flag:
        ctx.options |= legacy_flag
    if hasattr(ssl, "TLSVersion"):
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except (ValueError, ssl.SSLError):
            pass
    return ctx


def decode_cn_bytes(data: bytes, declared_encoding: str | None = None) -> str:
    """Safely decode Chinese HTTP payload bytes (UTF-8 / GB18030 / GBK) without mojibake."""
    if not data:
        return ""
    enc = (declared_encoding or "").strip().lower()
    if enc in ("gb2312", "gbk", "gb18030", "cp936"):
        try:
            return data.decode("gb18030")
        except UnicodeDecodeError:
            pass
    elif enc and enc not in ("iso-8859-1", "latin-1", "latin1", "ascii"):
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass

    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")

    for candidate in ("utf-8", "gb18030"):
        try:
            return data.decode(candidate)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def decode_cn_response(resp: httpx.Response) -> str:
    """Decode an ``httpx.Response`` handling mislabeled GBK/GB18030/UTF-8 Chinese pages."""
    ctype = resp.headers.get("content-type", "")
    match = _CHARSET_RE.search(ctype)
    declared = match.group(1) if match else (resp.encoding or "")
    if not declared:
        head_snippet = resp.content[:1024].decode("ascii", errors="ignore")
        meta_match = _CHARSET_RE.search(head_snippet)
        if meta_match:
            declared = meta_match.group(1)
    return decode_cn_bytes(resp.content, declared)


def to_halfwidth(text: str) -> str:
    """Convert full-width ASCII and Chinese punctuation variants to normalized half-width."""
    if not text:
        return ""
    out = unicodedata.normalize("NFKC", text)
    for src, dst in _FULLWIDTH_PUNCT.items():
        out = out.replace(src, dst)
    return out


def traditional_to_simplified(text: str) -> str:
    """Normalize common Traditional Chinese academic characters to Simplified Chinese."""
    if not text:
        return ""
    return text.translate(_TRAD_TO_SIMP)


def normalize_cn_text(text: str | None) -> str:
    """Strip HTML tags/entities/zero-width chars and normalize Chinese whitespace & punctuation."""
    if not text:
        return ""
    cleaned = _html.unescape(str(text))
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = to_halfwidth(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned)
    return cleaned.strip()


def normalize_cn_title(title: str | None, *, convert_traditional: bool = False) -> str:
    """Normalize a Chinese academic title, stripping platform suffixes and noisy punctuation."""
    cleaned = normalize_cn_text(title)
    cleaned = _SITE_TITLE_SUFFIX_RE.sub("", cleaned).strip()
    if convert_traditional:
        cleaned = traditional_to_simplified(cleaned)
    return cleaned


def title_match_key(title: str | None) -> str:
    """Aggressive normalized key (simplified CJK + alnum) for cross-source deduplication."""
    norm = traditional_to_simplified(normalize_cn_title(title)).lower()
    return "".join(ch for ch in norm if ch.isalnum() or _CJK_RE.match(ch))


def title_similarity(left: str, right: str) -> float:
    """Compute similarity in [0, 1] for Chinese/bilingual titles."""
    a = title_match_key(left)
    b = title_match_key(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 6 and shorter in longer:
        return 0.95
    return SequenceMatcher(None, a, b).ratio()


def is_caj_bytes(data: bytes) -> bool:
    """Return True if *data* starts with a CAJ/KDH/NH/TEB container signature."""
    return bool(data) and any(data.startswith(magic) for magic in _CAJ_MAGIC)


def detect_binary_format(
    data: bytes,
    content_type: str = "",
    content_disposition: str = "",
) -> str:
    """Classify response bytes as ``pdf``, ``caj``, ``html``, or ``unknown``."""
    stripped = (data or b"").lstrip()
    if stripped.startswith(b"%PDF-"):
        return "pdf"
    if is_caj_bytes(data or b""):
        return "caj"
    lowered_head = stripped[:512].lower()
    if lowered_head.startswith((b"<html", b"<!doctype", b"<head", b"<body", b"<script")):
        return "html"
    ctype = (content_type or "").lower()
    disp = (content_disposition or "").lower()
    if "html" in ctype or "xhtml" in ctype:
        return "html"
    if "caj" in ctype or any(ext in disp for ext in (".caj", ".kdh", ".nh", ".teb")):
        return "caj"
    if "pdf" in ctype or ".pdf" in disp:
        # Never treat HTML masquerading with application/pdf header as PDF unless %PDF- magic matches
        if b"<html" in lowered_head or b"<!doctype" in lowered_head:
            return "html"
    return "unknown"


def is_valid_pdf_bytes(
    data: bytes,
    *,
    min_bytes: int = MIN_CN_PDF_BYTES,
    verify_with_pymupdf: bool = True,
) -> tuple[bool, str]:
    """Strictly validate PDF bytes (magic header, size, anti-HTML guard, and PyMuPDF readability)."""
    if not data or len(data) < min_bytes:
        return False, f"pdf_too_small ({len(data) if data else 0} < {min_bytes})"
    stripped = data.lstrip()
    if not stripped.startswith(b"%PDF-"):
        head_lower = stripped[:256].lower()
        if any(tag in head_lower for tag in (b"<html", b"<!doctype", b"<head", b"<body", b"<?xml")):
            return False, "html_or_xml_not_pdf"
        return False, "missing_pdf_magic"
    head_sample = stripped[:1024].lower()
    if b"<html" in head_sample or b"<!doctype html" in head_sample:
        return False, "html_disguised_as_pdf"

    if verify_with_pymupdf:
        try:
            import pymupdf

            with pymupdf.open(stream=data, filetype="pdf") as doc:
                if doc.page_count <= 0:
                    return False, "empty_pdf_pages"
        except Exception as exc:
            return False, f"pymupdf_invalid_pdf: {exc}"
    elif b"%%EOF" not in data[-2048:]:
        return False, "missing_pdf_eof"

    return True, "ok"


def validate_pdf_bytes(data: bytes, *, min_bytes: int = MIN_CN_PDF_BYTES) -> bool:
    """Boolean convenience wrapper around :func:`is_valid_pdf_bytes`."""
    ok, _ = is_valid_pdf_bytes(data, min_bytes=min_bytes)
    return ok


def is_valid_pdf_file(path: Path | str, *, min_bytes: int = MIN_CN_PDF_BYTES) -> bool:
    """Validate an on-disk PDF file by magic header, size, and PyMuPDF integrity."""
    p = Path(path)
    if not p.is_file():
        return False
    try:
        data = p.read_bytes()
    except OSError:
        return False
    return validate_pdf_bytes(data, min_bytes=min_bytes)


def looks_like_login_page(html_text: str, url: str = "") -> bool:
    """Detect institutional login / CARSI / CAS / Shibboleth HTML pages."""
    url_lower = (url or "").lower()
    if any(marker in url_lower for marker in _LOGIN_URL_MARKERS):
        return True
    snippet = (html_text or "")[:8000].lower()
    return any(marker in snippet for marker in _LOGIN_HTML_MARKERS)


def looks_like_carsi_wayf(html_text: str, url: str = "") -> bool:
    """Detect CARSI WAYF / IdP selection pages."""
    combined = f"{url}\n{(html_text or '')[:6000]}".lower()
    return any(marker in combined for marker in _CARSI_WAYF_MARKERS)


def looks_like_no_entitlement(html_text: str) -> bool:
    """Detect explicit institutional no-entitlement / paywall HTML pages."""
    snippet = (html_text or "")[:8000].lower()
    return any(marker in snippet for marker in _NO_ENTITLEMENT_MARKERS)


def extract_citation_meta(html_text: str) -> dict[str, Any]:
    """Extract normalized ``citation_*`` and ``dc.*`` metadata from Chinese HTML pages."""
    if not html_text:
        return {}
    soup = BeautifulSoup(html_text, "html.parser")
    metas: dict[str, list[str]] = {}
    for tag in soup.find_all("meta"):
        key = (tag.get("name") or tag.get("property") or "").strip().lower()
        val = (tag.get("content") or "").strip()
        if key and val:
            metas.setdefault(key, []).append(_html.unescape(val))

    def _first(*names: str) -> str:
        for name in names:
            vals = metas.get(name)
            if vals:
                return vals[0]
        return ""

    title = normalize_cn_title(_first("citation_title", "dc.title", "og:title"))
    authors: list[str] = []
    for key in ("citation_author", "citation_authors", "dc.creator", "dc.creator.personalname"):
        for raw_val in metas.get(key, []):
            for part in re.split(r"[;；,]", raw_val):
                cleaned = normalize_cn_text(part)
                if cleaned and cleaned not in authors:
                    authors.append(cleaned)

    journal = normalize_cn_text(_first("citation_journal_title", "dc.source", "dc.relation.is"))
    date_raw = _first("citation_publication_date", "citation_date", "dc.date")
    year_match = re.search(r"(19|20)\d{2}", date_raw)
    doi = canonicalize_doi(_first("citation_doi", "dc.identifier"))
    pdf_url = _first("citation_pdf_url")
    abstract = normalize_cn_text(_first("citation_abstract", "dc.description", "description"))
    issn = _first("citation_issn", "issn")

    return {
        "title": title,
        "authors": authors,
        "journal": journal,
        "year": int(year_match.group(0)) if year_match else None,
        "published_date": date_raw,
        "doi": doi,
        "pdf_url": pdf_url,
        "abstract": abstract,
        "issn": issn,
    }


def caj_conversion_hints(path: Path | str | None = None) -> dict[str, Any]:
    """Provide actionable guidance when CNKI/VIP only returns a CAJ-family container."""
    hints: dict[str, Any] = {
        "format": "caj",
        "reason": "该文献仅提供 CAJ/KDH 专有格式，非标准 PDF",
        "how_to_open": [
            "使用知网官方 CAJViewer 打开并另存为 PDF",
            "或使用开源工具 caj2pdf 转换为标准 PDF",
        ],
        "cajviewer_url": "https://cajviewer.cnki.net/",
        "caj2pdf_url": "https://github.com/caj2pdf/caj2pdf",
    }
    if path is not None:
        hints["file"] = str(path)
    return hints


def _normalize_webvpn_base(webvpn_host: str) -> str:
    host = (webvpn_host or "vpn.gxu.edu.cn").strip().rstrip("/")
    if not host:
        host = "vpn.gxu.edu.cn"
    if not host.startswith(("http://", "https://")):
        host = f"https://{host}"
    return host


def rewrite_webvpn_url(
    url: str,
    webvpn_host: str = "vpn.gxu.edu.cn",
    *,
    key: bytes = b"wrdvpnisthebest!",
    iv: bytes = b"wrdvpnisthebest!",
) -> str:
    """Rewrite a target URL into a WRDVPN AES-128-CFB encrypted URL (compatible with GXU WebVPN)."""
    if not url:
        return ""
    base = _normalize_webvpn_base(webvpn_host)
    base_host = (urlparse(base).hostname or "").lower()
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname or not parsed.scheme:
        return url
    if hostname.lower() == base_host:
        return url

    try:
        from paperpipe.auth.webvpn import encrypt_webvpn_url  # type: ignore[import-not-found]

        return encrypt_webvpn_url(url, webvpn_host=base, key=key, iv=iv)
    except Exception:
        pass

    cipher = Cipher(algorithms.AES(key), _AES_CFB(iv))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(hostname.encode("utf-8")) + encryptor.finalize()
    encrypted_hex = binascii.hexlify(iv).decode("ascii") + binascii.hexlify(encrypted).decode("ascii")

    scheme_part = f"{parsed.scheme.lower()}-{parsed.port}" if parsed.port else parsed.scheme.lower()
    path = parsed.path or "/"
    rewritten = f"{base}/{scheme_part}/{encrypted_hex}{path}"
    if parsed.query:
        rewritten += f"?{parsed.query}"
    if parsed.fragment:
        rewritten += f"#{parsed.fragment}"
    return rewritten


def unrewrite_webvpn_url(
    webvpn_url: str,
    *,
    key: bytes = b"wrdvpnisthebest!",
    iv: bytes = b"wrdvpnisthebest!",
) -> str:
    """Decode a WRDVPN AES-128-CFB URL back to its original target URL."""
    if not webvpn_url:
        return ""
    try:
        from paperpipe.auth.webvpn import decrypt_webvpn_url  # type: ignore[import-not-found]

        return decrypt_webvpn_url(webvpn_url, key=key, iv=iv)
    except Exception:
        pass

    parsed = urlparse(webvpn_url)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return webvpn_url
    scheme_port, hex_blob = parts[0], parts[1]
    if len(hex_blob) <= 32:
        return webvpn_url
    try:
        blob_iv = binascii.unhexlify(hex_blob[:32])
        cipher_bytes = binascii.unhexlify(hex_blob[32:])
        cipher = Cipher(algorithms.AES(key), _AES_CFB(blob_iv or iv))
        decryptor = cipher.decryptor()
        hostname = (decryptor.update(cipher_bytes) + decryptor.finalize()).decode("utf-8")
    except Exception:
        return webvpn_url

    if "-" in scheme_port:
        scheme, port = scheme_port.split("-", 1)
        netloc = f"{hostname}:{port}"
    else:
        scheme = scheme_port
        netloc = hostname

    rest_path = "/" + "/".join(parts[2:]) if len(parts) > 2 else "/"
    result = f"{scheme}://{netloc}{rest_path}"
    if parsed.query:
        result += f"?{parsed.query}"
    if parsed.fragment:
        result += f"#{parsed.fragment}"
    return result


class CNDownloadResult(BaseModel):
    """Structured download result for domestic Chinese academic databases and editorial platforms."""

    success: bool
    status: PaperStatus
    source: str
    channel: str = ""
    file_path: str = ""
    format: str = "pdf"  # pdf | caj | html | none
    caj_only: bool = False
    caj_hint: dict[str, Any] = Field(default_factory=dict)
    literature_delivery: bool = False
    trial_preview_only: bool = False
    title: str = ""
    doi: str = ""
    url: str = ""
    error_code: str = ""
    error_detail: str = ""
    next_window_at: str = ""
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)

    def to_outcome(self) -> DownloadOutcome:
        """Convert to core :class:`DownloadOutcome`."""
        return DownloadOutcome(
            success=self.success,
            status=self.status,
            channel=self.channel or self.source,
            pdf_path=self.file_path if (self.success and self.format == "pdf") else "",
            error_code=self.error_code,
            error_detail=self.error_detail,
            next_window_at=self.next_window_at,
            attempts=list(self.attempts),
        )


class BaseCNAdapter:
    """Common HTTP/decoding/validation scaffolding for Chinese academic adapters."""

    source_id: str = "cn_base"
    display_name: str = "中文学术数据库"
    domains: tuple[str, ...] = ()
    uses_legacy_tls: bool = False

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
        timeout: float | None = None,
    ) -> None:
        self.config = config or load_config()
        self._injected_client = client
        self.timeout = float(timeout or min(self.config.download_timeout_sec, 30))
        self.ssl_context = create_legacy_tls_context() if self.uses_legacy_tls else None

    def _build_client(self, *, legacy_tls: bool | None = None) -> httpx.Client:
        use_legacy = self.uses_legacy_tls if legacy_tls is None else legacy_tls
        verify: bool | ssl.SSLContext = (
            (self.ssl_context or create_legacy_tls_context()) if use_legacy else True
        )
        return httpx.Client(
            headers={
                "User-Agent": CHROME_UA,
                "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
            timeout=self.timeout,
            trust_env=False,
            verify=verify,
        )

    def _resolve_client(
        self,
        client: httpx.Client | None = None,
        *,
        legacy_tls: bool | None = None,
    ) -> tuple[httpx.Client, bool]:
        if client is not None:
            return client, False
        if self._injected_client is not None:
            return self._injected_client, False
        return self._build_client(legacy_tls=legacy_tls), True

    @staticmethod
    def _unpack_target(
        target: CandidatePaper | str,
        *,
        doi: str = "",
        title: str = "",
        url: str = "",
    ) -> tuple[str, str, str, dict[str, Any]]:
        if isinstance(target, CandidatePaper):
            resolved_doi = canonicalize_doi(doi or target.doi)
            resolved_title = normalize_cn_title(title or target.title)
            resolved_url = url or target.oa_url or target.url
            return resolved_doi, resolved_title, resolved_url, dict(target.extra)
        raw = str(target or "").strip()
        if raw.startswith(("http://", "https://")):
            return canonicalize_doi(doi), normalize_cn_title(title), url or raw, {}
        if raw.lower().startswith("10.") or is_chinese_doi(raw):
            return canonicalize_doi(doi or raw), normalize_cn_title(title), url, {}
        return canonicalize_doi(doi), normalize_cn_title(title or raw), url, {}

    @staticmethod
    def _make_absolute(href: str, base_url: str) -> str:
        cleaned = _html.unescape((href or "").strip())
        if not cleaned:
            return ""
        if cleaned.startswith("//"):
            return f"https:{cleaned}"
        return urljoin(base_url, cleaned)

    def _save_validated_binary(
        self,
        data: bytes,
        output_path: Path,
        *,
        content_type: str = "",
        content_disposition: str = "",
        final_url: str = "",
    ) -> tuple[str, Path | None, str]:
        """Validate response bytes and save PDF or CAJ atomically; never save HTML as PDF."""
        fmt = detect_binary_format(data, content_type=content_type, content_disposition=content_disposition)
        if fmt == "html" or (fmt == "unknown" and b"<html" in (data[:512] or b"").lower()):
            text = decode_cn_bytes(data)
            if looks_like_login_page(text, final_url):
                return "html", None, "needs_human_auth"
            if looks_like_no_entitlement(text):
                return "html", None, "no_entitlement"
            return "html", None, "html_not_pdf"

        if fmt == "caj" or is_caj_bytes(data):
            caj_path = output_path.with_suffix(".caj")
            caj_path.parent.mkdir(parents=True, exist_ok=True)
            part = caj_path.with_suffix(".caj.part")
            part.write_bytes(data)
            part.replace(caj_path)
            return "caj", caj_path, "caj_only"

        ok, reason = is_valid_pdf_bytes(data)
        if not ok:
            return fmt, None, reason

        output_path.parent.mkdir(parents=True, exist_ok=True)
        part = output_path.with_suffix(output_path.suffix + ".part")
        part.write_bytes(data)
        part.replace(output_path)
        return "pdf", output_path, "ok"

    @staticmethod
    def _merge_headers(
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> dict[str, str]:
        merged = dict(headers or {})
        if cookies:
            cookie_pair = "; ".join(f"{k}={v}" for k, v in cookies.items() if k)
            if cookie_pair:
                existing = merged.get("Cookie", "")
                merged["Cookie"] = f"{existing}; {cookie_pair}" if existing else cookie_pair
        return merged

    def _http_get(
        self,
        client: httpx.Client,
        url: str,
        *,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        req_headers = self._merge_headers(headers, cookies)
        return client.get(url, headers=req_headers or None)

    def _http_post(
        self,
        client: httpx.Client,
        url: str,
        *,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        data: dict[str, Any] | None = None,
    ) -> httpx.Response:
        req_headers = self._merge_headers(headers, cookies)
        return client.post(url, headers=req_headers or None, content=content, data=data)

    def _download_pdf_url(
        self,
        client: httpx.Client,
        pdf_url: str,
        output_path: Path,
        *,
        referer: str = "",
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[str, Path | None, str, int]:
        """Download a candidate PDF/CAJ URL and validate magic bytes."""
        req_headers = {"Accept": "application/pdf,*/*"}
        if referer:
            req_headers["Referer"] = referer
        if headers:
            req_headers.update(headers)
        resp = self._http_get(client, pdf_url, cookies=cookies, headers=req_headers)
        if resp.status_code >= 400:
            return "http_error", None, f"http_{resp.status_code}", resp.status_code
        fmt, saved_path, reason = self._save_validated_binary(
            resp.content,
            output_path,
            content_type=resp.headers.get("content-type", ""),
            content_disposition=resp.headers.get("content-disposition", ""),
            final_url=str(resp.url),
        )
        return fmt, saved_path, reason, resp.status_code


__all__ = [
    "CHROME_UA",
    "MIN_CN_PDF_BYTES",
    "BaseCNAdapter",
    "CNDownloadResult",
    "caj_conversion_hints",
    "create_legacy_tls_context",
    "decode_cn_bytes",
    "decode_cn_response",
    "detect_binary_format",
    "extract_citation_meta",
    "is_caj_bytes",
    "is_chinese_doi",
    "is_chinese_text",
    "is_valid_pdf_bytes",
    "is_valid_pdf_file",
    "looks_like_carsi_wayf",
    "looks_like_login_page",
    "looks_like_no_entitlement",
    "normalize_cn_text",
    "normalize_cn_title",
    "rewrite_webvpn_url",
    "title_match_key",
    "title_similarity",
    "to_halfwidth",
    "traditional_to_simplified",
    "unrewrite_webvpn_url",
    "validate_pdf_bytes",
]
