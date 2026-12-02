"""Strict read-only system proxy detection and NO_PROXY routing for PaperPipe-V2.

This module NEVER writes OS proxy settings, registry keys, network adapters, or
proxy daemons. On macOS it reads ``scutil --proxy`` output; on Windows/Linux it
reads standard process environment variables only.
"""

from __future__ import annotations

import ipaddress
import os
import platform
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from paperpipe.core.config import DEFAULT_CN_NO_PROXY

_SCUTIL_KV_RE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$")
_SCUTIL_ARRAY_ITEM_RE = re.compile(r"^\s*\d+\s*:\s*(.+?)\s*$")


@dataclass(frozen=True)
class SystemProxyInfo:
    """Read-only snapshot of detected OS / environment proxy configuration."""

    http_proxy: str = ""
    https_proxy: str = ""
    socks_proxy: str = ""
    no_proxy: str = ""
    pac_url: str = ""
    source: str = "none"

    @property
    def has_proxy(self) -> bool:
        return bool(self.http_proxy or self.https_proxy or self.socks_proxy)

    @property
    def primary_proxy(self) -> str:
        return self.https_proxy or self.http_proxy or self.socks_proxy

    def effective_proxy_for_url(
        self,
        url: str,
        *,
        extra_no_proxy: str | Iterable[str] = "",
    ) -> str | None:
        """Return the proxy URL for ``url`` or ``None`` if bypassed by NO_PROXY."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip()
        if not host:
            return None
        combined_no_proxy = merge_no_proxy(self.no_proxy, extra_no_proxy)
        if should_bypass_proxy(host, combined_no_proxy):
            return None
        scheme = parsed.scheme.lower()
        if scheme == "https":
            return self.https_proxy or self.http_proxy or self.socks_proxy or None
        if scheme == "http":
            return self.http_proxy or self.https_proxy or self.socks_proxy or None
        return self.primary_proxy or None

    def to_httpx_proxy_map(
        self,
        *,
        extra_no_proxy: str | Iterable[str] = DEFAULT_CN_NO_PROXY,
    ) -> dict[str, str]:
        """Build httpx-compatible proxy mapping without touching global env."""
        mounts: dict[str, str] = {}
        if self.http_proxy:
            mounts["http://"] = self.http_proxy
        if self.https_proxy:
            mounts["https://"] = self.https_proxy
        elif self.http_proxy:
            mounts["https://"] = self.http_proxy
        elif self.socks_proxy:
            mounts["all://"] = self.socks_proxy
        # httpx handles per-domain bypass best when callers pass select_proxy_for_url,
        # while callers using mounts can pair it with cn_direct_env().
        _ = extra_no_proxy
        return mounts


def _format_proxy_url(scheme: str, host: str, port: str | int | None = None) -> str:
    clean_host = host.strip()
    if not clean_host:
        return ""
    if "://" in clean_host:
        return clean_host
    if ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    if port is not None and str(port).strip():
        return f"{scheme}://{clean_host}:{str(port).strip()}"
    return f"{scheme}://{clean_host}"


def parse_scutil_proxy_output(text: str) -> SystemProxyInfo:
    """Pure parser for macOS ``scutil --proxy`` text output."""
    if not text or not text.strip():
        return SystemProxyInfo(source="scutil")

    scalars: dict[str, str] = {}
    exceptions: list[str] = []
    in_exceptions = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if in_exceptions:
            if line.startswith("}"):
                in_exceptions = False
                continue
            item_match = _SCUTIL_ARRAY_ITEM_RE.match(line)
            if item_match:
                val = item_match.group(1).strip()
                if val:
                    exceptions.append(val)
            continue

        kv_match = _SCUTIL_KV_RE.match(line)
        if not kv_match:
            continue
        key, val = kv_match.group(1), kv_match.group(2).strip()
        if key == "ExceptionsList" and "<array>" in val:
            in_exceptions = True
            continue
        scalars[key] = val

    http_proxy = ""
    if scalars.get("HTTPEnable") == "1" and scalars.get("HTTPProxy"):
        http_proxy = _format_proxy_url("http", scalars["HTTPProxy"], scalars.get("HTTPPort"))

    https_proxy = ""
    if scalars.get("HTTPSEnable") == "1" and scalars.get("HTTPSProxy"):
        https_proxy = _format_proxy_url("http", scalars["HTTPSProxy"], scalars.get("HTTPSPort"))

    socks_proxy = ""
    if scalars.get("SOCKSEnable") == "1" and scalars.get("SOCKSProxy"):
        socks_proxy = _format_proxy_url("socks5", scalars["SOCKSProxy"], scalars.get("SOCKSPort"))

    pac_url = ""
    if scalars.get("ProxyAutoConfigEnable") == "1":
        pac_url = scalars.get("ProxyAutoConfigURLString", "").strip()

    return SystemProxyInfo(
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        socks_proxy=socks_proxy,
        no_proxy=",".join(exceptions),
        pac_url=pac_url,
        source="scutil",
    )


def _split_no_proxy(no_proxy: str | Iterable[str] | None) -> list[str]:
    if not no_proxy:
        return []
    if isinstance(no_proxy, str):
        raw_items = no_proxy.split(",")
    else:
        raw_items = []
        for item in no_proxy:
            raw_items.extend(str(item).split(","))
    return [item.strip() for item in raw_items if item and item.strip()]


def merge_no_proxy(*parts: str | Iterable[str] | None) -> str:
    """Merge multiple NO_PROXY values preserving order and removing duplicates."""
    seen: set[str] = set()
    ordered: list[str] = []
    for part in parts:
        for item in _split_no_proxy(part):
            folded = item.lower()
            if folded not in seen:
                seen.add(folded)
                ordered.append(item)
    return ",".join(ordered)


def _extract_host(host_or_url: str) -> str:
    raw = str(host_or_url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        host = (urlparse(raw).hostname or "").strip()
    else:
        # Strip optional path or port while respecting bracketed IPv6 literals.
        without_path = raw.split("/", 1)[0]
        if without_path.startswith("[") and "]" in without_path:
            host = without_path[1 : without_path.index("]")]
        elif without_path.count(":") == 1:
            host = without_path.split(":", 1)[0]
        else:
            host = without_path
    return host.lower().rstrip(".")


def _parse_network_pattern(pattern: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    if "/" not in pattern:
        return None
    addr_part, prefix_part = pattern.split("/", 1)
    if "." in addr_part and addr_part.count(".") < 3:
        octets = [o for o in addr_part.split(".") if o]
        if all(o.isdigit() for o in octets) and 1 <= len(octets) < 4:
            addr_part = ".".join([*octets, *(["0"] * (4 - len(octets)))])
    try:
        return ipaddress.ip_network(f"{addr_part}/{prefix_part}", strict=False)
    except ValueError:
        return None


def should_bypass_proxy(host: str, no_proxy: str | Iterable[str] = "") -> bool:
    """Return True if ``host`` (or URL) matches any rule in ``no_proxy``."""
    target_host = _extract_host(host)
    if not target_host:
        return False

    rules = _split_no_proxy(no_proxy)
    if not rules:
        return False

    target_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        target_ip = ipaddress.ip_address(target_host)
    except ValueError:
        target_ip = None

    for raw_rule in rules:
        rule = raw_rule.strip().lower()
        if not rule:
            continue
        if rule == "*":
            return True

        net = _parse_network_pattern(rule)
        if net is not None:
            if target_ip is not None and target_ip in net:
                return True
            continue

        # Strip optional :port from non-IPv6 hostname patterns
        if not rule.startswith("[") and rule.count(":") == 1:
            rule = rule.split(":", 1)[0]
        elif rule.startswith("[") and "]" in rule:
            rule = rule[1 : rule.index("]")]

        try:
            rule_ip = ipaddress.ip_address(rule)
            if target_ip is not None and target_ip == rule_ip:
                return True
            continue
        except ValueError:
            pass

        domain = rule.lstrip("*.")
        if not domain:
            continue
        if target_host == domain or target_host.endswith(f".{domain}"):
            return True

    return False


def _read_env_proxy(env: Mapping[str, str]) -> SystemProxyInfo:
    def _pick(*keys: str) -> str:
        for key in keys:
            val = str(env.get(key) or "").strip()
            if val:
                return val
        return ""

    http_proxy = _pick("HTTP_PROXY", "http_proxy")
    https_proxy = _pick("HTTPS_PROXY", "https_proxy")
    all_proxy = _pick("ALL_PROXY", "all_proxy")
    socks_proxy = _pick("SOCKS_PROXY", "socks_proxy")
    if not socks_proxy and all_proxy.lower().startswith("socks"):
        socks_proxy = all_proxy
    if not http_proxy and all_proxy and not all_proxy.lower().startswith("socks"):
        http_proxy = all_proxy
    if not https_proxy and all_proxy and not all_proxy.lower().startswith("socks"):
        https_proxy = all_proxy
    no_proxy = _pick("NO_PROXY", "no_proxy")
    source = "env" if (http_proxy or https_proxy or socks_proxy or no_proxy) else "none"
    return SystemProxyInfo(
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        socks_proxy=socks_proxy,
        no_proxy=no_proxy,
        source=source,
    )


def detect_system_proxy(
    env: Mapping[str, str] | None = None,
    *,
    system_name: str | None = None,
) -> SystemProxyInfo:
    """Strictly read-only proxy discovery.

    - macOS (``Darwin``): reads ``scutil --proxy`` (read-only) and merges env overrides.
    - Linux / Windows: reads environment variables only; never modifies OS/network state.
    """
    active_env = os.environ if env is None else env
    env_info = _read_env_proxy(active_env)
    sys_name = system_name or platform.system()

    if sys_name == "Darwin":
        scutil_info = SystemProxyInfo(source="scutil")
        try:
            proc = subprocess.run(
                ["scutil", "--proxy"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                scutil_info = parse_scutil_proxy_output(proc.stdout)
        except Exception:
            scutil_info = SystemProxyInfo(source="scutil")

        merged_no_proxy = merge_no_proxy(scutil_info.no_proxy, env_info.no_proxy)
        http_proxy = env_info.http_proxy or scutil_info.http_proxy
        https_proxy = env_info.https_proxy or scutil_info.https_proxy
        socks_proxy = env_info.socks_proxy or scutil_info.socks_proxy
        source = (
            "env+scutil"
            if (env_info.has_proxy and scutil_info.has_proxy)
            else ("env" if env_info.has_proxy else ("scutil" if scutil_info.has_proxy else "none"))
        )
        return SystemProxyInfo(
            http_proxy=http_proxy,
            https_proxy=https_proxy,
            socks_proxy=socks_proxy,
            no_proxy=merged_no_proxy,
            pac_url=scutil_info.pac_url,
            source=source,
        )

    return env_info


def select_proxy_for_url(
    url: str,
    *,
    proxy_info: SystemProxyInfo | None = None,
    extra_no_proxy: str | Iterable[str] = DEFAULT_CN_NO_PROXY,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve effective proxy for ``url``, keeping domestic academic domains direct."""
    info = proxy_info if proxy_info is not None else detect_system_proxy(env=env)
    return info.effective_proxy_for_url(url, extra_no_proxy=extra_no_proxy)


__all__ = [
    "SystemProxyInfo",
    "detect_system_proxy",
    "merge_no_proxy",
    "parse_scutil_proxy_output",
    "select_proxy_for_url",
    "should_bypass_proxy",
]
