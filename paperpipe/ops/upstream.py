"""Upstream reference repository tracker with a strict MIT-only license compliance gate.

Inspects the five upstream academic download repositories that inspired PaperPipe-V2,
compares their latest remote commits/releases against our frozen local MIT baselines,
and automatically blocks copyleft repositories (such as ``dr-dumpling/PaperSearch``
after ``v0.6.1``) from ever being approved for code absorption.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import httpx

LicenseGateStatus = Literal["ALLOWED_MIT", "BLOCKED_LICENSE", "REVIEW_LICENSE_REQUIRED"]

# Note: "GPL" matches GPL, LGPL, and strong-copyleft Affero-GPL SPDX identifiers as substrings.
_BLOCKED_SPDX_TOKENS: tuple[str, ...] = ("GPL", "SSPL", "BUSL", "EUPL", "CPAL")


@dataclass(frozen=True)
class UpstreamBaseline:
    """Frozen local MIT baseline record for a tracked upstream repository."""

    repo: str
    local_snapshot: str
    baseline_ref: str
    baseline_license: str
    scope_note: str
    hard_blocked_upstream: bool = False
    hard_block_reason: str = ""


UPSTREAM_BASELINES: tuple[UpstreamBaseline, ...] = (
    UpstreamBaseline(
        repo="Rimagination/scansci-pdf",
        local_snapshot="scansci-pdf-v1.21.0",
        baseline_ref="v1.21.0",
        baseline_license="MIT",
        scope_note="Legal OA racing heuristics, WebVPN directory, and CN identifier normalization.",
    ),
    UpstreamBaseline(
        repo="Rimagination/instsci",
        local_snapshot="instsci-v0.2.0",
        baseline_ref="v0.2.0",
        baseline_license="MIT",
        scope_note="Elsevier FULL XML->PDF route, OpenAIRE Graph v3, retry failure categories.",
    ),
    UpstreamBaseline(
        repo="dr-dumpling/PaperSearch",
        local_snapshot="PaperSearch-v0.6.1",
        baseline_ref="v0.6.1",
        baseline_license="MIT",
        scope_note="v0.6.1 MIT publisher profiles, federation registries, and WAYF/CDP patterns only.",
        hard_blocked_upstream=True,
        hard_block_reason="Upstream switched to strong-copyleft license after v0.6.1; strictly forbidden to read or absorb newer releases.",
    ),
    UpstreamBaseline(
        repo="ustc-ai4science/academic-search",
        local_snapshot="academic-search-d1109",
        baseline_ref="b9b692e",
        baseline_license="MIT",
        scope_note="Multidisciplinary source routing profiles and conservative deduplication.",
    ),
    UpstreamBaseline(
        repo="Jarvis-Towne/paper-feed",
        local_snapshot="paper-feed-d1109",
        baseline_ref="d1109",
        baseline_license="MIT",
        scope_note="RSS boolean filtering, journal mapping, and digest rendering.",
    ),
)


def evaluate_license_gate(
    spdx_id: str | None,
    *,
    hard_blocked: bool = False,
    hard_block_reason: str = "",
) -> tuple[LicenseGateStatus, str]:
    """Enforce PaperPipe-V2's strict MIT-only upstream absorption policy."""
    if hard_blocked:
        return (
            "BLOCKED_LICENSE",
            hard_block_reason or "Repository is permanently blocked from upstream absorption by MIT-only policy.",
        )
    norm = str(spdx_id or "").strip().upper()
    if norm == "MIT":
        return (
            "ALLOWED_MIT",
            "MIT license verified; eligible for clean-room absorption with THIRD_PARTY_NOTICES.md attribution.",
        )
    if norm and any(tok in norm for tok in _BLOCKED_SPDX_TOKENS):
        return (
            "BLOCKED_LICENSE",
            f"Upstream license '{norm}' is copyleft/restricted and strictly blocked by PaperPipe-V2 MIT-only policy.",
        )
    return (
        "REVIEW_LICENSE_REQUIRED",
        f"Upstream SPDX license is '{norm or 'NONE'}'; manually inspect LICENSE before reading or absorbing code.",
    )


def check_upstream_repos(
    *,
    baselines: tuple[UpstreamBaseline, ...] = UPSTREAM_BASELINES,
    client: httpx.Client | None = None,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Query GitHub metadata for tracked upstream repos and enforce the MIT license gate."""
    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout_sec,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "PaperPipe-V2-UpstreamAudit/2.0",
        },
    )
    entries: list[dict[str, Any]] = []
    try:
        for base in baselines:
            repo_url = f"https://api.github.com/repos/{base.repo}"
            rel_url = f"https://api.github.com/repos/{base.repo}/releases/latest"
            commit_url = f"https://api.github.com/repos/{base.repo}/commits?per_page=1"
            try:
                repo_resp = http.get(repo_url)
                if repo_resp.status_code != 200:
                    entries.append(
                        {
                            "repo": base.repo,
                            "local_snapshot": base.local_snapshot,
                            "baseline_ref": base.baseline_ref,
                            "fetch_ok": False,
                            "error": f"http_{repo_resp.status_code}",
                            "license_gate": "BLOCKED_LICENSE" if base.hard_blocked_upstream else "REVIEW_LICENSE_REQUIRED",
                            "gate_reason": base.hard_block_reason or "Could not verify remote license.",
                        }
                    )
                    continue
                repo_data = repo_resp.json() or {}
                spdx = ((repo_data.get("license") or {}).get("spdx_id")) if isinstance(repo_data.get("license"), dict) else None
                gate, gate_reason = evaluate_license_gate(
                    spdx,
                    hard_blocked=base.hard_blocked_upstream,
                    hard_block_reason=base.hard_block_reason,
                )

                latest_tag = ""
                try:
                    rel_resp = http.get(rel_url)
                    if rel_resp.status_code == 200:
                        latest_tag = str((rel_resp.json() or {}).get("tag_name") or "")
                except Exception:
                    pass

                latest_sha = ""
                latest_msg = ""
                try:
                    c_resp = http.get(commit_url)
                    if c_resp.status_code == 200:
                        c_list = c_resp.json() or []
                        if isinstance(c_list, list) and c_list:
                            latest_sha = str(c_list[0].get("sha") or "")[:8]
                            latest_msg = str(((c_list[0].get("commit") or {}).get("message") or "")).splitlines()[0][:120]
                except Exception:
                    pass

                up_to_date = bool(
                    (latest_tag and latest_tag == base.baseline_ref)
                    or (latest_sha and latest_sha.startswith(base.baseline_ref))
                )
                entries.append(
                    {
                        "repo": base.repo,
                        "local_snapshot": base.local_snapshot,
                        "baseline_ref": base.baseline_ref,
                        "remote_license": spdx or "NONE",
                        "license_gate": gate,
                        "gate_reason": gate_reason,
                        "latest_release": latest_tag,
                        "latest_commit": latest_sha,
                        "latest_commit_subject": latest_msg,
                        "pushed_at": str(repo_data.get("pushed_at") or ""),
                        "up_to_date": up_to_date,
                        "fetch_ok": True,
                        "scope_note": base.scope_note,
                    }
                )
            except httpx.HTTPError as exc:
                entries.append(
                    {
                        "repo": base.repo,
                        "local_snapshot": base.local_snapshot,
                        "baseline_ref": base.baseline_ref,
                        "fetch_ok": False,
                        "error": f"request_error:{type(exc).__name__}",
                        "license_gate": "BLOCKED_LICENSE" if base.hard_blocked_upstream else "REVIEW_LICENSE_REQUIRED",
                        "gate_reason": base.hard_block_reason or "Network error during upstream check.",
                    }
                )
    finally:
        if own_client:
            http.close()

    return {
        "policy": "MIT_ONLY_STRICT",
        "total_tracked": len(entries),
        "allowed_count": sum(1 for e in entries if e["license_gate"] == "ALLOWED_MIT"),
        "blocked_count": sum(1 for e in entries if e["license_gate"] == "BLOCKED_LICENSE"),
        "review_required_count": sum(1 for e in entries if e["license_gate"] == "REVIEW_LICENSE_REQUIRED"),
        "repositories": entries,
    }


__all__ = [
    "LicenseGateStatus",
    "UPSTREAM_BASELINES",
    "UpstreamBaseline",
    "check_upstream_repos",
    "evaluate_license_gate",
]
