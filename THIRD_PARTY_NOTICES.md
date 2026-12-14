# Third-Party Notices & MIT Provenance Manifest

`PaperPipe-V2` is licensed under the **MIT License** (see [`LICENSE`](LICENSE)).

All incorporated schemas, publisher profiles, federation registries, WebVPN catalogs, and adapted algorithms in this repository are strictly derived from **MIT-licensed** upstream snapshots listed below.

> **Strict AGPL Exclusion Statement**: No source code, profile, script, or derivative from `papersearch@0.8.1/school` (`AGPL-3.0-only`) is copied into or linked by `PaperPipe-V2`.

---

## Incorporated MIT-Licensed Reference Projects

### 1. `PaperSearch-v0.6.1/school` (MIT License)
- **Copyright**: Copyright (c) 2024-2026 scansci-pdf contributors
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/download/publishers/schema.json` — declarative publisher profile JSON Schema (extended with backward-compatible optional fields for V2).
  - `paperpipe/download/publishers/builtin/*.json` — 34 baseline international publisher profiles (`acm`, `acs`, `aha-journals`, `aip`, `ams`, `annual-reviews`, `aps`, `asce`, `bmj`, `copernicus`, `dovepress`, `elsevier`, `frontiers`, `ieee`, `iop`, `jama`, `karger`, `lww`, `mdpi`, `nejm`, `neurology`, `optica`, `oxfordacademic`, `plos`, `pnas`, `royalsocietypublishing`, `rsc`, `sage`, `science`, `springer`, `taylor-francis`, `thieme`, `wiley`, `world-scientific`).
  - `paperpipe/download/publishers/site.py` — generic runtime `SiteProfile` fallback pattern for unconfigured publisher domains.
  - `paperpipe/auth/federations/builtin/*.json` — 7 global academic federation descriptors (`carsi`, `openathens`, `gakunin`, `hkaf`, `kafe`, `sgaf`, `sifulan`).
  - `paperpipe/auth/browser_pool.py` — `DevToolsActivePort` warm browser discovery, session-cookie snapshot survival across Chromium restarts, and non-destructive CDP attach proxy concepts.
  - `paperpipe/download/publishers/browser_capture.py` & `sso_navigator.py` — CDP `Fetch.getResponseBody` Response-stage interception, same-tab `target="_self"` PDF clicking, and institutional SSO/WAYF guardrails.

### 2. `PaperSearch-v0.6.1/src` (MIT License)
- **Copyright**: Copyright (c) 2026 dr-dumpling
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/discovery/international/` — pure-Python re-implementation of multi-source international academic search connectors (OpenAlex, arXiv, Crossref, Semantic Scholar, PubMed, EuropePMC, PMC, bioRxiv/medRxiv, CORE, OpenAIRE, DBLP, ACM, IEEE, ScienceDirect, Scopus, Springer, Web of Science, Unpaywall, OpenReview, USENIX, IACR, Google Scholar).

### 3. `scansci-pdf-v1.21.0` (MIT License)
- **Copyright**: Copyright (c) 2024-2026 scansci-pdf contributors
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/download/oa/` — legal-only multi-source OA PDF racing strategies and PDF integrity/deduplication heuristics (zero Tor / zero grey-source default).
  - `paperpipe/auth/data/webvpn.json` & `paperpipe/auth/webvpn.py` — 146 university WebVPN directory (extended in V2 to 147+ with Guangxi University `vpn.gxu.edu.cn`) and WRDVPN AES-128-CFB URL rewriting / EZProxy logic.
  - `paperpipe/download/domestic_cn/` — foundational Chinese identifier normalization, `chndoi.org`, and CNKI/Wanfang/VIP access patterns (extended in V2 with CNKI 3-channel fallback, additional CARSI CN libraries, and Chinese journal editorial templates).

### 4. `paper-feed-d1109` (MIT License)
- **Copyright**: Copyright (c) Jarvis-Towne / paper-feed contributors
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/discovery/rss.py` — journal RSS monitoring, illegal XML character sanitization, boolean keyword filtering (`AND`/`OR`/`NOT`), journal title mapping, and daily digest rendering.

### 5. `academic-search-d1109` (MIT License)
- **Copyright**: Copyright (c) academic-search contributors
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/discovery/metrics.py` — multidisciplinary source routing profiles (biomedicine, chemistry/materials, computer science, agriculture/earth science, economics/social science, physics/math) and conservative deduplication methodology.

### 6. `instsci-v0.2.0` (MIT License)
- **Copyright**: Copyright (c) 2024-2026 Rimagination / instsci contributors
- **License**: MIT
- **Adapted Assets in `PaperPipe-V2`**:
  - `paperpipe/download/publishers/elsevier_api.py` — Elsevier Retrieval API `FULL XML -> object-eid -> MAIN PDF` route with supplementary and 1-page preview rejection.
  - `paperpipe/download/oa/racing.py` — OpenAIRE Graph v3 (`https://api.openaire.eu/graph/v3/research-products`) strict DOI + instance-level `accessRight` extraction.
  - `paperpipe/download/retry_policy.py` — failure-category classification separating transient errors from human-action and no-entitlement states.

---

## Standard MIT License Text (Applies to All Six Upstream MIT Projects)

```text
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
