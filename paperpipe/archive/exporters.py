"""Multi-format bibliographic citation exporters (BibTeX, RIS, CSL-JSON, Zotero JSON)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from paperpipe.core.models import (
    CandidatePaper,
    PaperRecord,
    is_chinese_text,
    make_canonical_id,
    safe_path_token,
)

PaperInput = PaperRecord | CandidatePaper | dict[str, Any]


def _coerce_dict(item: PaperInput) -> dict[str, Any]:
    if isinstance(item, PaperRecord):
        d = item.model_dump()
        d["document_type"] = d.get("structured_meta", {}).get("document_type", "article")
        return d
    if isinstance(item, CandidatePaper):
        d = item.model_dump()
        d["canonical_id"] = item.canonical_id()
        d["tags"] = []
        return d
    d = dict(item)
    if not d.get("canonical_id"):
        if d.get("doi") or d.get("arxiv_id") or d.get("title"):
            d["canonical_id"] = make_canonical_id(
                d.get("doi"), d.get("arxiv_id"), d.get("title")
            )
        else:
            d["canonical_id"] = "unknown_item"
    return d


def _bib_escape(value: str) -> str:
    return value.replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def _parse_author_name(raw: str) -> dict[str, str]:
    name = raw.strip()
    if not name:
        return {}
    if is_chinese_text(name) and " " not in name:
        return {"literal": name}
    if "," in name:
        parts = [p.strip() for p in name.split(",", 1)]
        out: dict[str, str] = {"family": parts[0]}
        if parts[1]:
            out["given"] = parts[1]
        return out
    tokens = name.split()
    if len(tokens) == 1:
        return {"family": tokens[0]}
    return {"family": tokens[-1], "given": " ".join(tokens[:-1])}


def _cite_key(d: dict[str, Any], seen_keys: set[str]) -> str:
    authors = d.get("authors") or []
    first_author = "unknown"
    if authors:
        tokens = re.findall(r"[A-Za-z]+", str(authors[0]))
        if tokens:
            first_author = tokens[-1].lower()
    year_str = str(d.get("year") or "nd")
    tail = safe_path_token(str(d.get("canonical_id") or "item"), 18)
    base = f"{first_author}{year_str}_{tail}"
    key = base
    idx = 2
    while key in seen_keys:
        key = f"{base}_{idx}"
        idx += 1
    seen_keys.add(key)
    return key


def export_bibtex(papers: Sequence[PaperInput]) -> str:
    """Export papers to standard BibTeX text."""
    seen_keys: set[str] = set()
    entries: list[str] = []
    for raw in papers:
        d = _coerce_dict(raw)
        doc_type = str(d.get("document_type") or "article").lower()
        journal = str(d.get("journal") or "").strip()
        arxiv_id = str(d.get("arxiv_id") or "").strip()

        if doc_type == "conference":
            bib_type = "inproceedings"
        elif doc_type == "dissertation":
            bib_type = "phdthesis"
        elif doc_type == "report":
            bib_type = "techreport"
        elif arxiv_id and not journal:
            bib_type = "misc"
        else:
            bib_type = "article"

        key = _cite_key(d, seen_keys)
        authors = [str(a).strip() for a in (d.get("authors") or []) if str(a).strip()]
        authors_str = " and ".join(_bib_escape(a) for a in authors) if authors else "Unknown"
        lines = [
            f"@{bib_type}{{{key},",
            f"  title = {{{_bib_escape(str(d.get('title') or d['canonical_id']))}}},",
            f"  author = {{{authors_str}}},",
        ]
        if journal:
            venue_field = "booktitle" if bib_type == "inproceedings" else "journal"
            lines.append(f"  {venue_field} = {{{_bib_escape(journal)}}},")
        if d.get("year"):
            lines.append(f"  year = {{{d['year']}}},")
        if d.get("doi"):
            lines.append(f"  doi = {{{d['doi']}}},")
        if arxiv_id:
            lines.append(f"  eprint = {{{arxiv_id}}},")
            lines.append("  archivePrefix = {arXiv},")
        if d.get("url"):
            lines.append(f"  url = {{{d['url']}}},")
        if d.get("abstract"):
            lines.append(f"  abstract = {{{_bib_escape(str(d['abstract'])[:1500])}}},")
        lines.append("}")
        entries.append("\n".join(lines))
    return ("\n\n".join(entries) + "\n") if entries else ""


def export_ris(papers: Sequence[PaperInput]) -> str:
    """Export papers to standard RIS bibliographic format."""
    blocks: list[str] = []
    for raw in papers:
        d = _coerce_dict(raw)
        doc_type = str(d.get("document_type") or "article").lower()
        ris_type = {
            "article": "JOUR",
            "conference": "CONF",
            "dissertation": "THES",
            "report": "RPRT",
            "standard": "STAND",
        }.get(doc_type, "GEN")

        lines = [f"TY  - {ris_type}"]
        if d.get("canonical_id"):
            lines.append(f"ID  - {d['canonical_id']}")
        if d.get("title"):
            lines.append(f"TI  - {str(d['title']).replace(chr(10), ' ').strip()}")
        for author in d.get("authors") or []:
            a = str(author).strip()
            if a:
                lines.append(f"AU  - {a}")
        if d.get("year"):
            lines.append(f"PY  - {d['year']}")
        if d.get("published_date"):
            lines.append(f"DA  - {d['published_date']}")
        if d.get("journal"):
            lines.append(f"JO  - {d['journal']}")
        if d.get("doi"):
            lines.append(f"DO  - {d['doi']}")
        if d.get("url"):
            lines.append(f"UR  - {d['url']}")
        if d.get("abstract"):
            lines.append(f"AB  - {str(d['abstract']).replace(chr(10), ' ').strip()}")
        if d.get("language"):
            lines.append(f"LA  - {d['language']}")
        for tag in d.get("tags") or []:
            t = str(tag).strip()
            if t:
                lines.append(f"KW  - {t}")
        lines.append("ER  - ")
        blocks.append("\n".join(lines))
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def build_csl_items(papers: Sequence[PaperInput]) -> list[dict[str, Any]]:
    """Build CSL-JSON 1.0 compliant item dictionaries."""
    items: list[dict[str, Any]] = []
    for raw in papers:
        d = _coerce_dict(raw)
        doc_type = str(d.get("document_type") or "article").lower()
        csl_type = {
            "article": "article-journal",
            "conference": "paper-conference",
            "dissertation": "thesis",
            "report": "report",
            "standard": "standard",
        }.get(doc_type, "article")

        authors = [
            parsed
            for a in (d.get("authors") or [])
            if (parsed := _parse_author_name(str(a)))
        ]
        item: dict[str, Any] = {
            "id": str(d.get("canonical_id") or ""),
            "type": csl_type,
            "title": str(d.get("title") or ""),
        }
        if authors:
            item["author"] = authors
        if d.get("year"):
            item["issued"] = {"date-parts": [[int(d["year"])]]}
        if d.get("journal"):
            item["container-title"] = str(d["journal"])
        if d.get("doi"):
            item["DOI"] = str(d["doi"])
        if d.get("url"):
            item["URL"] = str(d["url"])
        if d.get("abstract"):
            item["abstract"] = str(d["abstract"])
        if d.get("language"):
            item["language"] = str(d["language"])
        if d.get("issn"):
            item["ISSN"] = str(d["issn"])
        items.append(item)
    return items


def export_csl_json(papers: Sequence[PaperInput]) -> str:
    """Export papers to formatted CSL-JSON string."""
    return json.dumps(build_csl_items(papers), ensure_ascii=False, indent=2)


def build_zotero_items(papers: Sequence[PaperInput]) -> list[dict[str, Any]]:
    """Build Zotero Web/Local API compatible JSON item dictionaries."""
    items: list[dict[str, Any]] = []
    for raw in papers:
        d = _coerce_dict(raw)
        doc_type = str(d.get("document_type") or "article").lower()
        zot_type = {
            "article": "journalArticle",
            "conference": "conferencePaper",
            "dissertation": "thesis",
            "report": "report",
            "standard": "standard",
        }.get(doc_type, "journalArticle")

        creators: list[dict[str, str]] = []
        for a in d.get("authors") or []:
            parsed = _parse_author_name(str(a))
            if not parsed:
                continue
            if "literal" in parsed:
                creators.append({"creatorType": "author", "name": parsed["literal"]})
            else:
                c: dict[str, str] = {
                    "creatorType": "author",
                    "lastName": parsed.get("family", ""),
                }
                if parsed.get("given"):
                    c["firstName"] = parsed["given"]
                creators.append(c)

        extra_lines = [f"canonical_id: {d.get('canonical_id', '')}"]
        if d.get("arxiv_id"):
            extra_lines.append(f"arXiv: {d['arxiv_id']}")

        item: dict[str, Any] = {
            "itemType": zot_type,
            "title": str(d.get("title") or ""),
            "creators": creators,
            "abstractNote": str(d.get("abstract") or ""),
            "date": str(d.get("published_date") or d.get("year") or ""),
            "DOI": str(d.get("doi") or ""),
            "url": str(d.get("url") or ""),
            "language": str(d.get("language") or "en"),
            "tags": [{"tag": str(t).strip()} for t in (d.get("tags") or []) if str(t).strip()],
            "extra": "\n".join(extra_lines),
        }
        if zot_type == "conferencePaper":
            item["proceedingsTitle"] = str(d.get("journal") or "")
        else:
            item["publicationTitle"] = str(d.get("journal") or "")
        if d.get("issn"):
            item["ISSN"] = str(d["issn"])
        items.append(item)
    return items


def export_zotero_json(papers: Sequence[PaperInput]) -> str:
    """Export papers to formatted Zotero JSON string."""
    return json.dumps(build_zotero_items(papers), ensure_ascii=False, indent=2)


__all__ = [
    "build_csl_items",
    "build_zotero_items",
    "export_bibtex",
    "export_csl_json",
    "export_ris",
    "export_zotero_json",
]
