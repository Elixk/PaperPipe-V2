"""Journal metrics lookup (EasyScholar API + SQLite cache + curated offline table) and discipline routing."""

from __future__ import annotations

import os
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import CandidatePaper, JournalMetrics, PaperRecord

_EASYSCHOLAR_ENDPOINT = "https://www.easyscholar.cn/open/getPublicationRank"
_CAS_TIER_RE = re.compile(r"([1-4])")
_NORM_JOURNAL_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def normalize_journal_key(name: str) -> str:
    """Normalize a journal title into a canonical lookup key."""
    cleaned = name.strip().lower().replace("&", " and ")
    cleaned = cleaned.removeprefix("the ")
    return _NORM_JOURNAL_RE.sub(" ", cleaned).strip()


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"(\d+(?:\.\d+)?)", str(value))
    return float(m.group(1)) if m else None


def _parse_cas_tier(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value if 1 <= value <= 4 else None
    m = _CAS_TIER_RE.search(str(value))
    return int(m.group(1)) if m else None


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value or "").strip().lower()
    return s in ("1", "true", "yes", "是", "top", "ei", "cssci", "北大核心")


def _build_builtin_table() -> tuple[dict[str, JournalMetrics], dict[str, str]]:
    """Curated offline journal metrics reference table (agronomy/sugarcane, remote sensing, AI, general)."""
    entries: list[tuple[JournalMetrics, list[str]]] = [
        # ---- Agronomy / Sugarcane / Crop Science / Agricultural Engineering ----
        (
            JournalMetrics(
                journal="Field Crops Research",
                issn="0378-4290",
                impact_factor=5.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["field crops res"],
        ),
        (
            JournalMetrics(
                journal="Computers and Electronics in Agriculture",
                issn="0168-1699",
                impact_factor=7.7,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ei_indexed=True,
                source="builtin_table",
            ),
            ["comput electron agric", "compag"],
        ),
        (
            JournalMetrics(
                journal="European Journal of Agronomy",
                issn="1161-0301",
                impact_factor=4.5,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["eur j agron"],
        ),
        (
            JournalMetrics(
                journal="Agricultural and Forest Meteorology",
                issn="0168-1923",
                impact_factor=5.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["agric for meteorol"],
        ),
        (
            JournalMetrics(
                journal="Industrial Crops and Products",
                issn="0926-6690",
                impact_factor=5.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["ind crops prod"],
        ),
        (
            JournalMetrics(
                journal="Precision Agriculture",
                issn="1385-2256",
                impact_factor=5.1,
                jcr_quartile="Q1",
                cas_tier=2,
                source="builtin_table",
            ),
            ["precis agric"],
        ),
        (
            JournalMetrics(
                journal="Plant Physiology",
                issn="0032-0889",
                impact_factor=6.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["plant physiol"],
        ),
        (
            JournalMetrics(
                journal="Theoretical and Applied Genetics",
                issn="0040-5752",
                impact_factor=5.4,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["theor appl genet", "tag"],
        ),
        (
            JournalMetrics(
                journal="Crop Science",
                issn="0011-183X",
                impact_factor=2.3,
                jcr_quartile="Q2",
                cas_tier=3,
                source="builtin_table",
            ),
            ["crop sci"],
        ),
        (
            JournalMetrics(
                journal="Sugar Tech",
                issn="0972-1525",
                impact_factor=2.1,
                jcr_quartile="Q2",
                cas_tier=4,
                source="builtin_table",
            ),
            ["sugar tech an international journal of sugar crops and related industries"],
        ),
        (
            JournalMetrics(
                journal="Sugar Industry Abstracts",
                issn="0039-4734",
                impact_factor=0.8,
                jcr_quartile="Q4",
                cas_tier=4,
                source="builtin_table",
            ),
            [],
        ),
        (
            JournalMetrics(
                journal="农业工程学报",
                issn="1002-6819",
                impact_factor=None,
                ei_indexed=True,
                pku_core=True,
                source="builtin_table",
            ),
            ["transactions of the chinese society of agricultural engineering", "transactions of the csae"],
        ),
        (
            JournalMetrics(
                journal="中国农业科学",
                issn="0578-1752",
                impact_factor=None,
                pku_core=True,
                source="builtin_table",
            ),
            ["scientia agricultura sinica"],
        ),
        (
            JournalMetrics(
                journal="作物学报",
                issn="0496-3490",
                impact_factor=None,
                pku_core=True,
                source="builtin_table",
            ),
            ["acta agronomica sinica"],
        ),
        # ---- Remote Sensing & Earth Observation ----
        (
            JournalMetrics(
                journal="Remote Sensing of Environment",
                issn="0034-4257",
                impact_factor=11.1,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ei_indexed=True,
                source="builtin_table",
            ),
            ["rse", "remote sens environ"],
        ),
        (
            JournalMetrics(
                journal="ISPRS Journal of Photogrammetry and Remote Sensing",
                issn="0924-2716",
                impact_factor=10.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ei_indexed=True,
                source="builtin_table",
            ),
            ["isprs", "isprs j photogramm remote sens"],
        ),
        (
            JournalMetrics(
                journal="IEEE Transactions on Geoscience and Remote Sensing",
                issn="0196-2892",
                impact_factor=7.5,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ccf_rank="B",
                ei_indexed=True,
                source="builtin_table",
            ),
            ["ieee tgrs", "tgrs", "ieee trans geosci remote sens"],
        ),
        (
            JournalMetrics(
                journal="International Journal of Applied Earth Observation and Geoinformation",
                issn="1569-8432",
                impact_factor=7.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ei_indexed=True,
                source="builtin_table",
            ),
            ["jag", "int j appl earth obs geoinf"],
        ),
        (
            JournalMetrics(
                journal="Remote Sensing",
                issn="2072-4292",
                impact_factor=4.2,
                jcr_quartile="Q1",
                cas_tier=2,
                source="builtin_table",
            ),
            ["remote sens"],
        ),
        (
            JournalMetrics(
                journal="遥感学报",
                issn="1007-4619",
                ei_indexed=True,
                pku_core=True,
                source="builtin_table",
            ),
            ["national remote sensing bulletin", "journal of remote sensing"],
        ),
        # ---- AI / Computer Science ----
        (
            JournalMetrics(
                journal="Nature Machine Intelligence",
                issn="2522-5839",
                impact_factor=18.8,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["nat mach intell"],
        ),
        (
            JournalMetrics(
                journal="IEEE Transactions on Pattern Analysis and Machine Intelligence",
                issn="0162-8828",
                impact_factor=20.8,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ccf_rank="A",
                ei_indexed=True,
                source="builtin_table",
            ),
            ["ieee tpami", "tpami", "ieee trans pattern anal mach intell"],
        ),
        (
            JournalMetrics(
                journal="Journal of Machine Learning Research",
                issn="1532-4435",
                impact_factor=4.3,
                jcr_quartile="Q2",
                cas_tier=3,
                ccf_rank="A",
                source="builtin_table",
            ),
            ["jmlr"],
        ),
        (
            JournalMetrics(
                journal="Artificial Intelligence",
                issn="0004-3702",
                impact_factor=5.1,
                jcr_quartile="Q1",
                cas_tier=2,
                ccf_rank="A",
                ei_indexed=True,
                source="builtin_table",
            ),
            ["artif intell"],
        ),
        (
            JournalMetrics(
                journal="Information Fusion",
                issn="1566-2535",
                impact_factor=14.7,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ccf_rank="B",
                ei_indexed=True,
                source="builtin_table",
            ),
            ["inf fusion"],
        ),
        (
            JournalMetrics(
                journal="Expert Systems with Applications",
                issn="0957-4174",
                impact_factor=7.5,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                ccf_rank="C",
                ei_indexed=True,
                source="builtin_table",
            ),
            ["expert syst appl"],
        ),
        (
            JournalMetrics(
                journal="计算机学报",
                issn="0254-4164",
                ei_indexed=True,
                pku_core=True,
                source="builtin_table",
            ),
            ["chinese journal of computers"],
        ),
        # ---- Multidisciplinary Top Journals ----
        (
            JournalMetrics(
                journal="Nature",
                issn="0028-0836",
                impact_factor=50.5,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            [],
        ),
        (
            JournalMetrics(
                journal="Science",
                issn="0036-8075",
                impact_factor=44.7,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            [],
        ),
        (
            JournalMetrics(
                journal="Cell",
                issn="0092-8674",
                impact_factor=45.5,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            [],
        ),
        (
            JournalMetrics(
                journal="Proceedings of the National Academy of Sciences",
                issn="0027-8424",
                impact_factor=9.4,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["pnas", "proceedings of the national academy of sciences of the united states of america"],
        ),
        (
            JournalMetrics(
                journal="Nature Communications",
                issn="2041-1723",
                impact_factor=14.7,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["nat commun"],
        ),
        (
            JournalMetrics(
                journal="Science Advances",
                issn="2375-2548",
                impact_factor=11.7,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["sci adv"],
        ),
        (
            JournalMetrics(
                journal="Nature Plants",
                issn="2055-0278",
                impact_factor=15.8,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["nat plants"],
        ),
        (
            JournalMetrics(
                journal="Nature Food",
                issn="2662-1355",
                impact_factor=23.6,
                jcr_quartile="Q1",
                cas_tier=1,
                cas_top=True,
                source="builtin_table",
            ),
            ["nat food"],
        ),
    ]

    table: dict[str, JournalMetrics] = {}
    aliases: dict[str, str] = {}
    for metrics, alt_names in entries:
        canonical_key = normalize_journal_key(metrics.journal)
        table[canonical_key] = metrics
        if metrics.issn:
            aliases[f"issn:{metrics.issn.strip().lower()}"] = canonical_key
        for alt in alt_names:
            aliases[normalize_journal_key(alt)] = canonical_key
    return table, aliases


BUILTIN_JOURNAL_METRICS, _JOURNAL_ALIASES = _build_builtin_table()


class DisciplineProfile(BaseModel):
    """Discipline-specific source routing and search strategy profile."""

    key: str
    name: str
    description: str
    preferred_sources: list[str] = Field(default_factory=list)
    preprint_sources: list[str] = Field(default_factory=list)
    oa_sources: list[str] = Field(default_factory=list)
    domestic_cn_sources: list[str] = Field(default_factory=list)
    query_expansion_tips: list[str] = Field(default_factory=list)
    ranking_notes: list[str] = Field(default_factory=list)
    recommended_output_fields: list[str] = Field(default_factory=list)

    @property
    def all_sources(self) -> list[str]:
        seen: list[str] = []
        for s in [*self.preferred_sources, *self.preprint_sources, *self.oa_sources]:
            if s not in seen:
                seen.append(s)
        return seen


# Adapted from MIT-licensed academic-search-d1109 discipline routing profiles.
DISCIPLINE_PROFILES: dict[str, DisciplineProfile] = {
    "biomedicine": DisciplineProfile(
        key="biomedicine",
        name="Biomedicine & Life Sciences",
        description="Medicine, clinical research, genomics, neuroscience, pharmacology, and public health.",
        preferred_sources=["pubmed", "europepmc", "pmc", "crossref", "openalex", "semantic_scholar"],
        preprint_sources=["biorxiv", "medrxiv"],
        oa_sources=["pmc_oa", "europepmc_oa", "unpaywall", "biorxiv_oa", "medrxiv_oa", "plos_oa"],
        domestic_cn_sources=["cnki", "wanfang", "vip"],
        query_expansion_tips=[
            "Use MeSH terms and generic drug/disease synonyms.",
            "Expand PICO elements (Population, Intervention, Comparator, Outcome) for clinical tasks.",
            "Keep preprints separate from peer-reviewed clinical evidence.",
        ],
        ranking_notes=[
            "Prioritize systematic reviews, meta-analyses, RCTs, and clinical guidelines.",
        ],
        recommended_output_fields=[
            "pmid",
            "pmcid",
            "doi",
            "study_type",
            "sample_size",
            "mesh_terms",
            "open_access_status",
        ],
    ),
    "chemistry_materials": DisciplineProfile(
        key="chemistry_materials",
        name="Chemistry & Materials Science",
        description="Chemistry, chemical engineering, catalysis, polymers, batteries, and materials characterization.",
        preferred_sources=["crossref", "openalex", "sciencedirect", "scopus", "springer", "semantic_scholar"],
        preprint_sources=["arxiv"],
        oa_sources=["unpaywall", "openalex_oa", "crossref_links", "publisher_html_meta"],
        domestic_cn_sources=["cnki", "wanfang", "chaoxing"],
        query_expansion_tips=[
            "Include compound synonyms, chemical formulas, reaction names, and CAS numbers.",
            "Add characterization/method terms such as DFT, XRD, SEM, TEM, NMR, GC-MS.",
        ],
        ranking_notes=[
            "Prioritize exact compound/material matches, reproducibility, and SI availability.",
        ],
        recommended_output_fields=[
            "doi",
            "journal",
            "cas_tier",
            "impact_factor",
            "supplements",
        ],
    ),
    "computer_science": DisciplineProfile(
        key="computer_science",
        name="Computer Science & AI",
        description="AI, ML, NLP, CV, systems, software engineering, databases, security, and IR.",
        preferred_sources=["semantic_scholar", "openalex", "dblp", "acm", "ieee", "openreview", "crossref"],
        preprint_sources=["arxiv", "usenix", "iacr"],
        oa_sources=["arxiv_pdf", "semantic_scholar_oa", "openalex_oa", "openaire_oa", "unpaywall"],
        domestic_cn_sources=["cnki", "wanfang", "vip"],
        query_expansion_tips=[
            "Expand abbreviations and full names (e.g., LLM / large language model, GNN / graph neural network).",
            "Include benchmark, dataset, and ACM CCS terms when applicable.",
            "Do not filter out low-citation recent preprints from the last 6 months.",
        ],
        ranking_notes=[
            "Check CCF venue rank (A/B/C), recent preprints, and code/dataset availability.",
        ],
        recommended_output_fields=[
            "title",
            "authors",
            "year",
            "venue",
            "citation_count",
            "doi",
            "arxiv_id",
            "ccf_rank",
        ],
    ),
    "agriculture_earth": DisciplineProfile(
        key="agriculture_earth",
        name="Agriculture, Agronomy & Earth Observation",
        description="Agronomy, sugarcane & crop breeding, precision agriculture, remote sensing, soil & water engineering.",
        preferred_sources=["openalex", "crossref", "sciencedirect", "springer", "wos", "semantic_scholar"],
        preprint_sources=["biorxiv", "arxiv"],
        oa_sources=["unpaywall", "openalex_oa", "copernicus_oa", "mdpi_oa", "frontiers_oa", "chndoi_oa"],
        domestic_cn_sources=["cnki", "wanfang", "vip", "chaoxing"],
        query_expansion_tips=[
            "Include crop scientific names (e.g., Saccharum officinarum) alongside common names.",
            "Combine agronomic traits (yield, brix, drought tolerance) with sensing/modeling terms (UAV, hyperspectral, Sentinel-2).",
            "Include Chinese core journals (农业工程学报, 作物学报, 中国农业科学) for regional trials.",
        ],
        ranking_notes=[
            "Prioritize CAS tier 1/2 agronomy and remote sensing journals and field-validated experiments.",
        ],
        recommended_output_fields=[
            "doi",
            "journal",
            "year",
            "cas_tier",
            "jcr_quartile",
            "impact_factor",
            "datasets",
        ],
    ),
    "economics_social": DisciplineProfile(
        key="economics_social",
        name="Economics & Social Sciences",
        description="Economics, management, sociology, psychology, political science, education, and public policy.",
        preferred_sources=["openalex", "crossref", "scopus", "wos", "semantic_scholar", "google_scholar"],
        preprint_sources=["core", "openaire"],
        oa_sources=["unpaywall", "openaire_oa", "core_oa", "hal_oa", "doaj_oa", "ncpssd_oa"],
        domestic_cn_sources=["cnki", "rdfybk", "pishu", "cei", "airiti"],
        query_expansion_tips=[
            "Use JEL codes and causal inference method terms (RCT, DID, RDD, IV, panel survey).",
            "Include geography, population, and policy period constraints.",
        ],
        ranking_notes=[
            "Prefer peer-reviewed empirical studies for settled claims; keep working papers for frontier policy.",
        ],
        recommended_output_fields=[
            "doi",
            "journal",
            "year",
            "cssci",
            "pku_core",
            "methods",
        ],
    ),
    "physics_math": DisciplineProfile(
        key="physics_math",
        name="Physics & Mathematics",
        description="Physics, astronomy, applied mathematics, statistics, and theoretical sciences.",
        preferred_sources=["openalex", "crossref", "semantic_scholar", "springer", "iop"],
        preprint_sources=["arxiv"],
        oa_sources=["arxiv_pdf", "hal_oa", "openaire_oa", "unpaywall", "zenodo_oa"],
        domestic_cn_sources=["cnki", "wanfang"],
        query_expansion_tips=[
            "Include arXiv categories (e.g., math.AG, stat.ML, physics.flu-dyn) and MSC classification terms.",
            "Include theorem, operator, and model notation variants.",
        ],
        ranking_notes=[
            "Match exact subfield before weighting citation counts.",
        ],
        recommended_output_fields=["arxiv_id", "doi", "journal", "year", "citation_count"],
    ),
}

_DISCIPLINE_ALIASES: dict[str, str] = {
    "biomedicine": "biomedicine",
    "bio": "biomedicine",
    "medicine": "biomedicine",
    "life_sciences": "biomedicine",
    "chemistry_materials": "chemistry_materials",
    "chemistry-materials": "chemistry_materials",
    "chemistry": "chemistry_materials",
    "materials": "chemistry_materials",
    "computer_science": "computer_science",
    "computer-science": "computer_science",
    "cs": "computer_science",
    "ai": "computer_science",
    "agriculture_earth": "agriculture_earth",
    "agriculture": "agriculture_earth",
    "agronomy": "agriculture_earth",
    "sugarcane": "agriculture_earth",
    "remote_sensing": "agriculture_earth",
    "earth_science": "agriculture_earth",
    "economics_social": "economics_social",
    "economics-social-science": "economics_social",
    "economics": "economics_social",
    "social_science": "economics_social",
    "physics_math": "physics_math",
    "physics-math": "physics_math",
    "physics": "physics_math",
    "math": "physics_math",
}


def recommend_sources_for_discipline(
    profile: str,
    *,
    fallback_general: bool = False,
) -> DisciplineProfile:
    """Return the structured source routing profile for a discipline."""
    norm = profile.strip().lower().replace(" ", "_")
    canonical = _DISCIPLINE_ALIASES.get(norm)
    if canonical and canonical in DISCIPLINE_PROFILES:
        return DISCIPLINE_PROFILES[canonical]
    if norm in DISCIPLINE_PROFILES:
        return DISCIPLINE_PROFILES[norm]
    if fallback_general:
        return DisciplineProfile(
            key="general",
            name="General Multidisciplinary",
            description="Balanced multidisciplinary discovery profile.",
            preferred_sources=["openalex", "crossref", "semantic_scholar", "arxiv"],
            preprint_sources=["arxiv", "biorxiv"],
            oa_sources=["unpaywall", "openalex_oa", "arxiv_pdf", "openaire_oa"],
            domestic_cn_sources=["cnki", "wanfang"],
        )
    raise ValueError(
        f"Unknown discipline profile {profile!r}. Available: {sorted(DISCIPLINE_PROFILES.keys())}"
    )


class JournalMetricsEngine:
    """Resolve journal quality metrics via SQLite cache, EasyScholar API, and built-in reference table."""

    def __init__(
        self,
        *,
        db: PaperPipeDB | None = None,
        cfg: PaperPipeConfig | None = None,
        easyscholar_key: str = "",
        timeout_sec: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self._explicit_key = easyscholar_key.strip()
        self.timeout_sec = timeout_sec
        self._client = client

    def _resolve_secret_key(self) -> str:
        if self._explicit_key:
            return self._explicit_key
        if self.cfg is not None:
            k = self.cfg.resolve_easyscholar_key()
            if k:
                return k
        return os.environ.get("EASYSCHOLAR_SECRET_KEY", "").strip()

    def lookup(
        self,
        journal: str,
        *,
        issn: str = "",
        use_cache: bool = True,
        allow_remote: bool = True,
        client: httpx.Client | None = None,
    ) -> JournalMetrics | None:
        """Look up metrics from SQLite cache -> EasyScholar API -> offline built-in table."""
        clean_name = journal.strip()
        norm_key = normalize_journal_key(clean_name) if clean_name else ""
        issn_key = f"issn:{issn.strip().lower()}" if issn.strip() else ""

        if self.db is not None and use_cache:
            for cache_k in (norm_key, issn_key):
                if cache_k:
                    cached = self.db.get_cached_journal_metrics(cache_k)
                    if cached is not None:
                        return cached

        secret_key = self._resolve_secret_key()
        if allow_remote and secret_key and clean_name:
            remote_metrics = self.query_easyscholar(
                clean_name,
                secret_key=secret_key,
                issn=issn,
                client=client,
            )
            if remote_metrics is not None:
                if self.db is not None:
                    if norm_key:
                        self.db.cache_journal_metrics(norm_key, remote_metrics)
                    if issn_key:
                        self.db.cache_journal_metrics(issn_key, remote_metrics)
                return remote_metrics

        builtin = self.lookup_builtin(clean_name, issn=issn)
        if builtin is not None:
            if self.db is not None and use_cache and norm_key:
                self.db.cache_journal_metrics(norm_key, builtin)
            return builtin
        return None

    def lookup_builtin(self, journal: str, *, issn: str = "") -> JournalMetrics | None:
        """Look up metrics from the curated offline journal table."""
        if journal.strip():
            norm = normalize_journal_key(journal)
            resolved = _JOURNAL_ALIASES.get(norm, norm)
            hit = BUILTIN_JOURNAL_METRICS.get(resolved)
            if hit is not None:
                return hit.model_copy(deep=True)
        if issn.strip():
            issn_k = f"issn:{issn.strip().lower()}"
            resolved = _JOURNAL_ALIASES.get(issn_k)
            if resolved and resolved in BUILTIN_JOURNAL_METRICS:
                return BUILTIN_JOURNAL_METRICS[resolved].model_copy(deep=True)
        return None

    def query_easyscholar(
        self,
        journal_name: str,
        *,
        secret_key: str | None = None,
        issn: str = "",
        client: httpx.Client | None = None,
    ) -> JournalMetrics | None:
        """Query the EasyScholar open publication rank endpoint."""
        key = (secret_key or self._resolve_secret_key()).strip()
        if not key or not journal_name.strip():
            return None

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.get(
                _EASYSCHOLAR_ENDPOINT,
                params={"secretKey": key, "publicationName": journal_name.strip()},
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
        finally:
            if owns_client:
                active_client.close()

        return self.parse_easyscholar_response(payload, journal_name=journal_name, issn=issn)

    @staticmethod
    def parse_easyscholar_response(
        payload: dict[str, Any], *, journal_name: str, issn: str = ""
    ) -> JournalMetrics | None:
        if not isinstance(payload, dict):
            return None
        code = payload.get("code")
        if code is not None and code not in (200, 0, "200", "0"):
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None

        official = data.get("officialRank")
        rank_map: dict[str, Any] = {}
        if isinstance(official, dict):
            all_ranks = official.get("all")
            select_ranks = official.get("select")
            if isinstance(all_ranks, dict):
                rank_map.update(all_ranks)
            if isinstance(select_ranks, dict):
                for k, v in select_ranks.items():
                    rank_map.setdefault(k, v)
        else:
            rank_map = data

        if not rank_map:
            return None

        impact_factor = _parse_float(
            rank_map.get("sciif") or rank_map.get("impact_factor") or rank_map.get("if")
        )
        raw_jcr = str(rank_map.get("sci") or rank_map.get("jcr_quartile") or "").strip().upper()
        jcr_match = re.search(r"Q[1-4]", raw_jcr)
        jcr_quartile = jcr_match.group(0) if jcr_match else ""

        cas_tier = _parse_cas_tier(
            rank_map.get("sciUp") or rank_map.get("sciBase") or rank_map.get("cas_tier")
        )
        cas_top = _parse_bool_flag(rank_map.get("sciUpTop") or rank_map.get("cas_top"))

        raw_ccf = str(rank_map.get("ccf") or rank_map.get("ccf_rank") or "").strip().upper()
        ccf_match = re.search(r"[ABC]", raw_ccf)
        ccf_rank = ccf_match.group(0) if ccf_match else ""

        ei_indexed = _parse_bool_flag(rank_map.get("eii") or rank_map.get("ei") or rank_map.get("ei_indexed"))
        cssci = _parse_bool_flag(rank_map.get("cssci"))
        pku_core = _parse_bool_flag(rank_map.get("pku") or rank_map.get("pku_core"))

        if (
            impact_factor is None
            and not jcr_quartile
            and cas_tier is None
            and not ccf_rank
            and not ei_indexed
            and not cssci
            and not pku_core
        ):
            return None

        return JournalMetrics(
            journal=journal_name.strip(),
            issn=issn.strip(),
            impact_factor=impact_factor,
            jcr_quartile=jcr_quartile,
            cas_tier=cas_tier,
            cas_top=cas_top,
            ccf_rank=ccf_rank,
            ei_indexed=ei_indexed,
            cssci=cssci,
            pku_core=pku_core,
            source="easyscholar",
        )

    def enrich_candidate(
        self,
        candidate: CandidatePaper,
        *,
        allow_remote: bool = True,
        client: httpx.Client | None = None,
    ) -> CandidatePaper:
        if not candidate.journal and not candidate.issn:
            return candidate
        if candidate.metrics is not None:
            return candidate
        metrics = self.lookup(
            candidate.journal,
            issn=candidate.issn,
            allow_remote=allow_remote,
            client=client,
        )
        if metrics is not None:
            candidate.metrics = metrics
        return candidate

    def enrich_paper(
        self,
        paper: PaperRecord,
        *,
        allow_remote: bool = True,
        client: httpx.Client | None = None,
    ) -> PaperRecord:
        if not paper.journal:
            return paper
        metrics = self.lookup(paper.journal, allow_remote=allow_remote, client=client)
        if metrics is not None:
            if paper.impact_factor is None and metrics.impact_factor is not None:
                paper.impact_factor = metrics.impact_factor
            if not paper.jcr_quartile and metrics.jcr_quartile:
                paper.jcr_quartile = metrics.jcr_quartile
            if paper.cas_tier is None and metrics.cas_tier is not None:
                paper.cas_tier = metrics.cas_tier
        return paper

    @staticmethod
    def recommend_sources_for_discipline(
        profile: str, *, fallback_general: bool = False
    ) -> DisciplineProfile:
        return recommend_sources_for_discipline(profile, fallback_general=fallback_general)


__all__ = [
    "BUILTIN_JOURNAL_METRICS",
    "DISCIPLINE_PROFILES",
    "DisciplineProfile",
    "JournalMetricsEngine",
    "normalize_journal_key",
    "recommend_sources_for_discipline",
]
