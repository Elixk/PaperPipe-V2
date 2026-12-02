"""A1/A9 MIT compliance, pure-Python dependency, and anti-doxxing sanitization tests."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "paperpipe"

FORBIDDEN_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"lcming951\.com", re.I),
    re.compile(r"192\.168\.\d+\.\d+"),
    re.compile(r"(?:C:\\Users\\|d:\\user\\|/Users/[a-zA-Z0-9._-]+/)", re.I),
]

FORBIDDEN_EXTERNAL_CLI_PATTERNS = [
    re.compile(r"subprocess\.(?:run|Popen|check_output)\([^)]*(?:paper-search-school|scansci-pdf|node\b|npm\b|npx\b)", re.I),
    re.compile(r"shutil\.which\(\s*['\"](?:node|npm|npx|paper-search|paper-search-school|scansci-pdf)['\"]\s*\)", re.I),
]


def test_license_and_third_party_notices() -> None:
    lic = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in lic
    assert "Permission is hereby granted, free of charge" in lic

    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    required_sources = [
        "PaperSearch-v0.6.1/school",
        "PaperSearch-v0.6.1/src",
        "scansci-pdf-v1.21.0",
        "paper-feed-d1109",
        "academic-search-d1109",
        "AGPL-3.0-only",
    ]
    for marker in required_sources:
        assert marker in notices, f"Missing required provenance entry: {marker}"


def test_pure_python_dependencies_only() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [d.lower() for d in data["project"]["dependencies"]]
    pkg_names = [re.split(r"[<>=!~;\s\[]", d, maxsplit=1)[0].strip() for d in deps]
    for forbidden in ("node", "npm", "paper-search", "papersearch", "scansci", "tor", "torpy", "stem", "pysocks"):
        assert not any(
            name == forbidden or (len(forbidden) > 3 and forbidden in name) for name in pkg_names
        ), f"Forbidden dependency found: {forbidden}"
    assert any(d.startswith("httpx") for d in deps)
    assert any(d.startswith("patchright") for d in deps)
    assert any(d.startswith("pymupdf4llm") for d in deps)
    assert any(d.startswith("mcp") for d in deps)
    assert any(d.startswith("truststore") for d in deps)


def test_no_sensitive_leaks_or_external_cli_calls() -> None:
    scan_paths = list(PKG_DIR.rglob("*.py")) + list(PKG_DIR.rglob("*.json")) + [
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "README.md",
    ]
    for path in scan_paths:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pat in FORBIDDEN_SECRET_PATTERNS:
            m = pat.search(text)
            assert m is None, f"Sensitive pattern {pat.pattern!r} matched in {path}: {m.group(0)!r}"
        if path.suffix == ".py":
            for pat in FORBIDDEN_EXTERNAL_CLI_PATTERNS:
                m = pat.search(text)
                assert m is None, f"Forbidden external CLI pattern in {path}: {m.group(0)!r}"
            assert "AGPL" not in text, f"Unexpected AGPL reference in Python source: {path}"
