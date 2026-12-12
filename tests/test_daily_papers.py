"""Rolling daily publication windows, provider isolation and queued downloads."""
import os
from datetime import UTC, datetime

import httpx
import pytest

from paperpipe.core.config import load_config
from paperpipe.core.models import TopicCreate
from paperpipe.pipeline import PaperPipeService

NOW = datetime(2026, 12, 11, 16, 5, tzinfo=UTC)  # Dec 12 in Shanghai


def subscription(svc, **kwargs):
    svc.db.upsert_topic(TopicCreate(
        slug="cane", name="Sugarcane", sources=["openalex", "crossref"],
        lookback_days=7, max_per_query=2, queries=["sugarcane"], **kwargs,
    ))
    return svc.db.get_topic("cane")


def test_window_respects_local_day_paginates_and_merges(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", "not-for-logs")
    pages = []
    def serve(req):
        qs = req.url.params
        if req.url.host == "api.openalex.org":
            assert qs["search.title_and_abstract"] == "sugarcane"
            assert "from_publication_date:2026-12-06,to_publication_date:2026-12-12" in qs["filter"]
            assert "api_key" not in qs
            assert req.headers["Authorization"] == "Bearer not-for-logs"
            page = int(qs["page"])
            pages.append(page)
            def work(n):
                return {"doi": f"10.5555/cane{n}", "title": f"Sugarcane study {n}", "type": "article",
                        "publication_date": "2026-12-12", "locations": [{"is_oa": True, "pdf_url": "https://oa.example/x.pdf"}]}
            results = ([work(1), dict(work(2), is_retracted=True)] if page == 1 else
                       [dict(work(3), type="dataset"), work(4)])
            return httpx.Response(200, json={"meta": {"count": 4}, "results": results})
        assert req.url.host == "api.crossref.org"
        assert "Authorization" not in req.headers
        assert qs["query.bibliographic"] == "sugarcane"
        assert "from-pub-date:2026-12-06,until-pub-date:2026-12-12" in qs["filter"]
        start = int(qs["offset"])
        papers = [{"DOI": f"10.5555/cane{n}", "title": [f"Sugarcane study {n}"],
                   "published-print": {"date-parts": [[2027]]}, "published": {"date-parts": [[2026, 12, 9]]}}
                  for n in (1, 5, 6)]
        return httpx.Response(200, json={"message": {"total-results": 3, "items": papers[start:start+2]}})
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        svc = PaperPipeService(load_config(tmp_path), client=client)
        topic = subscription(svc, max_pages=3)
        assert topic.lookback_days == 7 and topic.max_pages == 3
        results, warnings = svc.discovery.discover_topic(topic, now=NOW)
        assert pages == [1, 2] and warnings == []
        by_doi = {p.doi: p for p in results}
        assert set(by_doi) == {f"10.5555/cane{n}" for n in [1, 4, 5, 6]}
        assert by_doi["10.5555/cane4"].oa_url == "https://oa.example/x.pdf"
        assert by_doi["10.5555/cane6"].published_date == "2026-12-09"


def test_limited_source_keeps_first_page_and_other_sources(tmp_path):
    requests = []
    def serve(req):
        requests.append(req.url.host)
        if req.url.host == "api.openalex.org":
            if req.url.params["page"] == "2":
                return httpx.Response(429, headers={"Retry-After": "120"}, text="private")
            return httpx.Response(200, json={"meta": {"count": 5}, "results": [
                {"doi": "10.5555/fresh", "title": "cane research", "publication_date": "2026-12-09", "type": "article"},
                {"doi": "10.5555/old", "title": "old", "publication_date": "2025-12-09", "type": "article"},
            ]})
        return httpx.Response(200, json={"message": {"total-results": 1, "items": [
            {"DOI": "10.5555/more", "title": ["More cane"], "published": {"date-parts": [[2026, 12, 8]]}},
        ]}})
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        svc = PaperPipeService(load_config(tmp_path), client=client)
        topic = subscription(svc)
        topic.queries.append("sugar cane")
        results, warnings = svc.discovery.discover_topic(topic, now=NOW)
        assert {p.doi for p in results} == {"10.5555/fresh", "10.5555/more"}
        assert "429" in str(warnings) and "private" not in str(warnings)
        assert requests.count("api.openalex.org") == 2


def test_window_rejects_unsupported_sources():
    with pytest.raises(ValueError, match="lookback_days"):
        TopicCreate(slug="test", name="test", sources=["arxiv"], queries=["a"], lookback_days=7)


def test_openalex_private_file_keeps_key_out_of_urls(tmp_path, monkeypatch):
    from paperpipe.discovery.international.sources import OpenAlexSource

    key = tmp_path / "openalex.key"
    key.write_text("file-key\n")
    key.chmod(0o600)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENALEX_API_KEY_FILE", str(key))
    calls = []

    def serve(req):
        calls.append(req)
        assert "file-key" not in str(req.url)
        assert req.headers["Authorization"] == "Bearer file-key"
        return httpx.Response(200, json={"meta": {"count": 0}, "results": []})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        src = OpenAlexSource()
        src.publication_page("cane", "2026-12-01", "2026-12-02", 1, 10, client)
        src.search("cane", client=client)
        src.get_by_doi("10.5555/test", client=client)
    assert len(calls) == 3


@pytest.mark.skipif(os.name != "posix", reason="POSIX file mode checks")
def test_openalex_rejects_shared_or_linked_credentials(tmp_path, monkeypatch):
    from paperpipe.discovery.international.base import SourceConfigError
    from paperpipe.discovery.international.sources import OpenAlexSource

    key = tmp_path / "key"
    key.write_text("private-value")
    key.chmod(0o644)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENALEX_API_KEY_FILE", str(key))
    with pytest.raises(SourceConfigError):
        OpenAlexSource().resolve_api_key()
    key.chmod(0o600)
    link = tmp_path / "linked"
    link.symlink_to(key)
    monkeypatch.setenv("OPENALEX_API_KEY_FILE", str(link))
    with pytest.raises(SourceConfigError):
        OpenAlexSource().resolve_api_key()


def test_unreadable_openalex_key_is_not_anonymous_and_does_not_block_crossref(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENALEX_API_KEY_FILE", str(tmp_path / "absent.key"))

    def serve(req):
        assert req.url.host == "api.crossref.org"
        return httpx.Response(200, json={"message": {"total-results": 1, "items": [
            {"DOI": "10.5555/found", "title": ["Cane study"], "published": {"date-parts": [[2026, 12, 9]]}}
        ]}})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        svc = PaperPipeService(load_config(tmp_path), client=client)
        papers, warnings = svc.discovery.discover_topic(subscription(svc), now=NOW)
    assert [p.doi for p in papers] == ["10.5555/found"]
    assert warnings == ["openalex: SourceConfigError, window incomplete"]
