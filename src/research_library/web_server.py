"""Local-only information website; separate from the authenticated MCP transport."""

import argparse
from collections import Counter
from contextlib import closing, nullcontext
import csv
from datetime import date
from functools import lru_cache
import hmac
from html import escape
from importlib.metadata import version
from importlib.resources import files
import json
import re
import secrets
import shlex
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlsplit

from jsonschema import ValidationError
from flask import Flask, Response, current_app, g, has_request_context, jsonify, redirect, request, send_file
from markdown_it import MarkdownIt

from . import __version__, catalog, collections, contracts, library_api, literature, quality, releases, retrieval
from .http_auth import resource_url
from .server import DESCRIPTIONS, diagnostic


NAVIGATION = (
    ("Research", (("/", "Overview"), ("/search", "Search evidence"),
                  ("/connect", "Connect your AI"))),
    ("Library", (("/library", "Library"), ("/sources", "Sources available to AI"),
                 ("/publications", "Publication metadata"), ("/coverage", "Literature coverage"))),
    ("Manage", (("/discovery", "Manage library"), ("/quality", "Data quality"), ("/settings", "Project settings"))),
)

DISCOVERY_LABELS = {"background": "Find references", "impact": "Find citing papers"}


def discovery_label(job):
    return DISCOVERY_LABELS.get(job.get("direction"), job["label"])


def help_note(label, body):
    """Disclosure for trusted explanatory HTML, with a native no-script fallback."""
    return (f'<details class="help"><summary aria-label="Help: {escape(label, quote=True)}">?</summary>'
            f'<div class="help-content"><strong>{escape(label)}</strong>{body}</div></details>')


def clear_text_html(text, *, figure_prefix=None, figure_prefixes=(), crop_prefixes=()):
    renderer = MarkdownIt("commonmark", {"html": False, "breaks": True})
    renderer.enable("table")

    def render_image(tokens, index, options, env):
        token = tokens[index]
        src = token.attrGet("src") or ""
        if (any(re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,8}", src)
                for prefix in (*figure_prefixes, *([figure_prefix] if figure_prefix else [])))
                or any(re.fullmatch(re.escape(prefix) + r"[0-9]{1,5}(?:,[0-9]{1,5}){3}", src)
                       for prefix in crop_prefixes)):
            token.attrSet("class", "paper-pdf-page")
            return renderer.renderer.image(tokens, index, options, env)
        return escape(renderer.renderer.renderInlineAsText(token.children or [], options, env))

    renderer.renderer.rules["image"] = render_image
    rendered = renderer.render(text)
    return re.sub(
        r"<table>(.*?)</table>",
        r'<div class="table-scroll markdown-table-scroll" role="region" '
        r'aria-label="Scrollable table" tabindex="0"><table>\1</table></div>',
        rendered,
        flags=re.DOTALL,
    )


def page(title, body, *, reader_script=False, settings_script=False, library_script=False, editor_script=False):
    current = request.path if has_request_context() else ""
    experimental = has_request_context() and current_app.config.get("CURRENT_STATE_EDITOR", False)
    navigation = (("Library", (("/library", "All papers"), ("/search", "Search evidence"),
                               ("/sources", "Sources available to AI"),
                               ("/publications", "Publication metadata"), ("/coverage", "Literature coverage"))),
                  ("Manage", (("/discovery", "Manage library"), ("/settings", "Project settings"),
                              ("/connect", "Connect your AI")))) if experimental else NAVIGATION
    groups = "".join(
        f'<p class="nav-group">{group}</p>' + "".join(
            f'<a href="{href}"' + (' aria-current="page"' if href == current else "") + f">{label}</a>"
            for href, label in links)
        for group, links in navigation)
    quick_search = ("" if current == "/search" else
                    '<form class="quick-search" method="get" action="/search" role="search">'
                    '<label class="visually-hidden" for="quick-query">Search evidence</label>'
                    '<input id="quick-query" name="query" type="search" placeholder="Search papers" required>'
                    '<button type="submit" class="secondary">Go</button></form>')
    return Response(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<script src="/appearance.js"></script>'
        '<link rel="stylesheet" href="/style.css">'
        '<script src="/help.js" defer></script>'
        + ('<script src="/reader.js" defer></script>' if reader_script else "")
        + ('<script src="/settings.js" defer></script>' if settings_script else "")
        + ('<script src="/library.js" defer></script>' if library_script else "")
        + ('<script src="/paper-editor.js" defer></script>' if editor_script else "")
        + f'<title>{escape(title)} | Evidence</title>'
        '<body><a class="skip-link" href="#main">Skip to content</a>'
        '<div class="shell"><header class="rail">'
        '<h1 class="brand"><a href="/">Research Evidence</a></h1>'
        + quick_search + f'<nav class="sidenav" aria-label="Main">{groups}</nav>'
        '<details class="appearance"><summary>Appearance</summary>'
        '<label for="appearance-theme">Color theme</label>'
        '<select id="appearance-theme" disabled><option value="system">Use device setting</option>'
        '<option value="light">Light</option><option value="dark">Dark</option></select>'
        '<label for="appearance-contrast">Contrast</label>'
        '<select id="appearance-contrast" disabled><option value="system">Use device setting</option>'
        '<option value="more">Increased contrast</option></select>'
        '<p>Saved in this browser. Reduced motion and system high-contrast colors are respected.</p>'
        '<p id="appearance-status" role="status" aria-live="polite"></p>'
        '<noscript>Appearance controls need JavaScript. Device color and contrast settings still apply.</noscript>'
        '</details></header>'
        f'<div class="content"><main id="main"'
        + (' class="library-page"' if library_script else ' class="paper-editor-page"' if editor_script else "")
        + f'><h2>{escape(title)}</h2>'
        + ('<p role="status">Experimental separate current-state store. Changes do not update the normal project. '
           'PDFs and saved discovery data are read from the selected project; do not edit both stores in parallel.</p>'
           if experimental else "")
        + f'{body}</main>'
        '<footer class="site-footer">Private research library '
        + help_note("About this library", "<p>Original files remain private; "
                    "machine extraction is not scientific validation.</p>")
        + '</footer></div></div></body></html>', mimetype="text/html")


def status_tone(label):
    """Visual tone for a status label; the label text itself is always shown."""
    text = label.casefold()
    if text == "published for retrieval":
        return "ok"
    if text in {"awaiting pdf", "metadata only — doi unresolved"}:
        return "bad"
    if text in {
        "extracted", "clear-text draft", "draft revision (published text remains active)",
        "needs visual review", "extracted with ocr (not human verified)",
    }:
        return "warn"
    if any(word in text for word in ("fail", "no licensed", "no native", "unsupported", "could not", "removed")):
        return "bad"
    if any(word in text for word in ("awaiting", "partial", "incomplete", "ocr", "review", "not extracted", "being added",
                                      "waiting", "required")):
        return "warn"
    if any(word in text for word in ("extracted", "downloaded", "provided", "original", "added")):
        return "ok"
    return "neutral"


def badge(label):
    """Status pill around already-escaped label HTML."""
    return f'<span class="badge {status_tone(label)}">{label}</span>'


def library_pagination():
    limit = int(request.args.get("limit", "50"))
    if limit not in {10, 25, 50, 100}:
        raise ValueError("Invalid Library rows per page")
    offset = int(request.args.get("offset", "0"))
    if "page" in request.args:
        number = int(request.args["page"])
        if number < 1 or "offset" in request.args:
            raise ValueError("Invalid Library page")
        offset = (number - 1) * limit
    if not 0 <= offset <= 1000000:
        raise ValueError("Invalid Library offset")
    return offset, limit


def library_pager(total, offset, limit):
    number = offset // limit + 1
    count = max(1, (total + limit - 1) // limit)
    if number > count:
        raise ValueError("Library page exceeds the matching results")
    params = {name: value for name, value in request.args.items() if name not in {"page", "offset", "limit"}}
    hidden = "".join(f'<input type="hidden" name="{escape(name, quote=True)}" '
                     f'value="{escape(value, quote=True)}">' for name, value in params.items())
    links = []
    for target, label in ((number - 1, "Previous"), (number + 1, "Next")):
        if 1 <= target <= count:
            url = "/library?" + urlencode({**params, "limit": limit, "page": target})
            links.append(f'<a href="{escape(url, quote=True)}">{label}</a>')
    return (
        '<nav class="pager library-pagination" aria-label="Library pagination">'
        f'<span>Page {number} of {count}</span>' + "".join(links)
        + '<form method="get" action="/library">' + hidden
        + '<label for="library-page-size">Rows per page</label>'
        + '<select id="library-page-size" name="limit">'
        + "".join(f'<option value="{size}"' + (' selected' if size == limit else '') + f'>{size}</option>'
                  for size in (10, 25, 50, 100))
        + '</select><button type="submit" class="secondary">Update</button></form>'
        + '<form method="get" action="/library">' + hidden
        + f'<input type="hidden" name="limit" value="{limit}">'
        + '<label for="library-page-number">Go to page</label>'
        + f'<input id="library-page-number" name="page" type="number" min="1" max="{count}" '
        + f'value="{number}" required><button type="submit" class="secondary">Go to page</button>'
        + '</form></nav>')


def metadata_value(value, *, project_scope=False):
    if value is None:
        return '<span class="metadata-empty">Unknown / not recorded</span>'
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, dict):
        if project_scope and isinstance(value.get("runs"), list):
            reasons = [reason.strip() for reason in value.get("scope", "").split("Incomplete coverage:")[1:]
                       if reason.strip()]
            runs = []
            for run in value["runs"]:
                if run.get("policy_version") == "project-first-tier-1" and run.get("status") == "incomplete":
                    explained = {}
                    for key, item in run.items():
                        explained[key] = item
                        if key == "status":
                            explained["why_incomplete"] = reasons or [
                                "This saved catalog does not include a detailed reason. Inspect the saved discovery searches."]
                            explained["next_steps"] = (
                                "Inspect Find related papers for unresolved identifiers and provider errors. "
                                "A completed search can still have incomplete coverage. Retry affected searches if appropriate, "
                                "then update the catalog; provider records may remain unresolved.")
                    run = explained
                runs.append(run)
            value = {**value, "runs": runs}
        if project_scope and value.get("policy_version") == "project-first-tier-1":
            value = {key: item for key, item in value.items() if key not in {"from_date", "through_date"}}
            value["publication_date_range"] = "Unrestricted (no publication-date filter)"
        if not value:
            return '<span class="metadata-empty">None recorded</span>'
        return '<dl class="metadata-fields">' + "".join(
            f"<dt>{escape(('core_library_overlap' if project_scope and key == 'istopmm_overlap' else key).replace('_', ' ').capitalize())}</dt>"
            f"<dd>{metadata_value(item, project_scope=project_scope)}</dd>"
            for key, item in value.items()
            if not (project_scope and key in {"disease", "diseases"})) + "</dl>"
    if isinstance(value, list):
        if not value:
            return '<span class="metadata-empty">None recorded</span>'
        return '<ul class="metadata-list">' + "".join(
            f"<li>{metadata_value(item, project_scope=project_scope)}</li>" for item in value) + "</ul>"
    text = str(value)
    if project_scope and text.startswith("Inspect Find related papers for unresolved identifiers"):
        return (
            '<ol><li><a href="/discovery?direction=background#coverage-issues">Review unresolved outgoing references</a> '
            'or <a href="/discovery?direction=impact#coverage-issues">review incoming-citation provider errors</a>.</li>'
            '<li>Use the retry button on the affected search if you want to check the provider again. '
            'Unresolved or removed provider records may still be missing after a retry.</li>'
            '<li>After the search finishes, <a href="/discovery#metadata-catalog">update the metadata catalog</a>. '
            'You can also keep using the retrieved results without retrying; core PDFs are unaffected.</li></ol>')
    if not text:
        return '<span class="metadata-empty">Not recorded</span>'
    try:
        parsed = urlsplit(text)
    except ValueError:
        return escape(text)
    if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
        return f'<a href="{escape(text, quote=True)}">Open link ({escape(parsed.hostname)})</a>'
    return escape(text)


def discovery_titles(graph):
    from .build.project_index import discovery_titles as titles
    return titles(graph)


def literature_coverage(item, *, project_scope=False):
    def count_table(title, rows):
        return (f'<section><h4>{escape(title)}</h4><table><thead><tr>'
                '<th scope="col">Category</th><th scope="col">Count</th></tr></thead><tbody>'
                + "".join(f'<tr><th scope="row">{escape(label)}</th><td>{value:,}</td></tr>'
                          for label, value in rows)
                + '</tbody></table></section>')

    metrics = (("publication_count", "Publications"), ("observation_count", "Metadata observations"),
               ("duplicates_collapsed", "Duplicate provider records merged"),
               ("full_text_not_reported_count", "Full-text availability unknown"))
    body = ('<article class="literature-coverage"><h3>Discovery catalog</h3>'
            f'<p>As of {escape(item["as_of"])} · '
            + badge("Searches complete" if item["complete_discovery"] else "Incomplete coverage")
            + '</p>'
            + help_note("Search completeness", "<p>A completed search is not exhaustive literature coverage. "
                        "Provider indexing and unresolved records can leave gaps. "
                        "Catalog counts describe metadata, not project-wide PDF availability.</p>")
            + '<dl class="coverage-metrics">'
            + "".join(f'<div><dt>{label}</dt><dd>{item[key]:,}</dd></div>' for key, label in metrics)
            + '</dl><div class="coverage-grid">'
            + count_table("Metadata quality", [
                ("Identity issues", item["identity_issues"]),
                ("Metadata conflicts", item["metadata_conflicts"]),
                ("Unresolved links", item["unresolved_links"]),
                ("Not researcher-reviewed", item["unreviewed_count"])])
            + '</div><details><summary>Publication breakdown</summary><div class="coverage-grid">')
    groups = [("Publication types", "publication_types"), ("Review eligibility", "eligibility"),
              ("Core papers overlap" if project_scope else "iStopMM overlap", "istopmm_overlap")]
    if not project_scope:
        groups.append(("Diseases", "diseases"))
    for title, key in groups:
        rows = [(label.replace("_", " ").capitalize(), value) for label, value in item[key].items()]
        if rows:
            body += count_table(title, rows)
    body += ('</div></details><details><summary>Additional catalog counts</summary>'
             + count_table("Catalog records", [
                 ("Provider records", item["provider_record_count"]),
                 ("Metadata-only publications", item["metadata_only_count"]),
                 ("Full text acquired within this catalog", item["full_text_acquired_count"])])
             + help_note("Catalog acquisition counts", "<p>These counts exclude separately attached Core papers "
                         "and discovered-paper PDFs. See Library for project PDF and extraction statuses.</p>")
             + '</details><details><summary>Search history and provenance</summary>'
             + metadata_value({key: item[key] for key in ("runs", "scope", "catalog_id")},
                              project_scope=project_scope) + '</details></article>')
    return body


def discovery_coverage(graph):
    states = {
        "complete_indexed_neighborhood": "Complete within provider index",
        "complete_deposited_references": "Complete deposited references",
        "partial_deposited_references": "Partial deposited references",
        "failed": "Failed",
    }
    body = '<details><summary>Coverage and limitations</summary><h4>Limitations</h4>'
    limitations = [text.replace("Requested directions: background, impact.", "Searched: References and Citing papers.")
                   .replace("Requested directions: background.", "Searched: References.")
                   .replace("Requested directions: impact.", "Searched: Citing papers.")
                   for text in graph["limitations"]]
    body += metadata_value(limitations)
    body += '<h4>Coverage by core paper</h4>'
    for seed in graph["seeds"]:
        body += '<section><h5>' + escape(seed.get("title") or seed["seed_doi"]) + '</h5>'
        body += f'<p>DOI: {escape(seed["seed_doi"])}</p>'
        for provider, result in seed["providers"].items():
            state = result["status"]
            body += f'<h6>{escape(provider.title())} — {badge(escape(states.get(state, state.replace("_", " ").capitalize())))}</h6>'
            fields = {}
            for kind, label in (("references", "References"), ("citations", "Citing papers")):
                for suffix, term in (("retrieved", "retrieved"), ("reported", "reported by provider")):
                    key = f"{kind}_{suffix}"
                    if key in result:
                        fields[f"{label} {term}"] = result[key]
            if result.get("requested_directions"):
                fields["Searched"] = [{"background": "References", "impact": "Citing papers"}.get(value, value)
                                      for value in result["requested_directions"]]
            if result.get("error"):
                fields["Provider error"] = result["error"]
            body += metadata_value(fields)
            provenance = {key: value for key, value in result.items()
                          if key not in {"status", "requested_directions", "error",
                                         "references_retrieved", "references_reported",
                                         "citations_retrieved", "citations_reported"}}
            if provenance:
                body += ('<details><summary>Provider details</summary>'
                         + metadata_value(provenance) + '</details>')
        body += '</section>'
    return body + '</details>'


def highlight(text, query):
    """Escape text and mark whole query words without touching HTML entities."""
    words = sorted({word for word in query.split() if len(word) > 1}, key=len, reverse=True)
    if not words:
        return escape(text)
    pattern = re.compile("|".join(re.escape(word) for word in words), re.IGNORECASE)
    parts, last = [], 0
    for match in pattern.finditer(text):
        parts.append(escape(text[last:match.start()]) + "<mark>" + escape(match.group()) + "</mark>")
        last = match.end()
    return "".join(parts) + escape(text[last:])


def copy_field(key, label, value, *, rows=5):
    return (f'<div class="copy-field"><div class="copy-head"><label for="{key}">{label}</label>'
            f'<button type="button" class="secondary" data-copy="{key}">Copy {label.lower()}</button></div>'
            f'<textarea id="{key}" readonly rows="{rows}">{escape(value)}</textarea></div>')


def publication_titles(current, identifiers):
    titles = {}
    if isinstance(current, collections.CollectionSnapshot):
        for cid, snapshot in current.snapshots.items():
            if not collections.is_catalog(snapshot):
                continue
            for key in collections.publication_keys(snapshot):
                identifier = current._aliases[cid, key]
                if identifier in identifiers and identifier not in titles:
                    title = snapshot.get(key)["title"]
                    if title and title.strip():
                        titles[identifier] = title
    return titles


def successful_supplement_links(data_root):
    """Use actual acquisitions, not the first discovered candidate URL."""
    if data_root is None:
        return {}
    path = data_root / "papers/supplements/inventory.json"
    if not path.exists():
        return {}
    inventory = releases.read_json(path.read_bytes())
    links = {}
    for publication in inventory:
        for document in publication["files"]:
            url = document.get("downloaded_from")
            if document["status"] != "acquired" or not url:
                continue
            if urlsplit(url).scheme not in {"https", "http"}:
                raise releases.ReleaseError("Invalid successful acquisition URL")
            key = (collections.publication(publication["doi"]), document["sha256"])
            links[key] = url
    return links


def downloaded_pdf_metadata(pdf_data_root):
    from .build import project_library
    return project_library.downloaded_pdf_metadata(pdf_data_root)


QUALITY_LABELS = {
    "coverage_review": "Document completeness review",
    "inventory_missing": "Original locations not inventoried",
    "missing_text": "No text extracted",
    "missing_unit": "Original location omitted",
    "ocr_review": "OCR transcription needs checking",
    "extraction_review": "Extraction warning needs checking",
    "truncated_text": "Extracted text is incomplete",
    "locator_mismatch": "Unexpected or duplicate location",
    "reported_defect": "Operator reported incorrect text",
    "original_included": "Original files included in candidate",
}
PROJECT_AUTHORIZATION_DEFAULT = "I am authorized to extract and retrieve these PDFs privately."
PROJECT_UPLOAD_MAX_BYTES = 4 * 1024 * 1024


def quality_location(locator):
    if locator is None:
        return "Whole document"
    kind = locator["kind"]
    if kind == "pdf":
        return f"PDF page {locator['pdf_page']}"
    if kind == "pdf_document":
        return "Paper"
    if kind in {"word_paragraph", "word_table"}:
        return f"Word body element {locator['body_element']} ({'table' if kind == 'word_table' else 'paragraph/figure'})"
    if kind == "worksheet":
        return f"Worksheet {locator['worksheet']} — row {locator['row']}"
    return "Word package part: " + locator["package_member"]


def passage_location(citation, metadata=None):
    spans = (metadata or {}).get("source_spans", [])
    pages = list(dict.fromkeys(span["citation"]["locator"]["pdf_page"] for span in spans
                               if span["citation"]["locator"]["kind"] == "pdf"))
    if len(pages) > 1:
        return "PDF pages " + ", ".join(map(str, pages))
    return quality_location(citation["locator"])


def quality_order(unit):
    locator = unit["citation"]["locator"]
    return (locator["kind"] not in {"pdf", "word_paragraph", "word_table", "worksheet"},
            locator.get("worksheet", ""), locator.get("pdf_page", locator.get("body_element", locator.get("row", 0))),
            locator.get("package_member", ""), unit["id"])


def quality_document(role):
    if role == "main":
        return "Main paper"
    if role.startswith("supplement-") and role[11:].isdigit():
        return "Supplement " + str(int(role[11:]))
    return "Source document"


def publication_url(identifier):
    identifier = collections.publication(identifier)
    if identifier.startswith("doi:10."):
        return "https://doi.org/" + quote(identifier[4:], safe="/")
    if identifier.startswith("pmid:") and identifier[5:].isascii() and identifier[5:].isdigit():
        return "https://pubmed.ncbi.nlm.nih.gov/" + identifier[5:] + "/"
    return None


def quality_guidance(finding):
    code = finding["code"]
    if code == "coverage_review":
        return ("Required review — not a detected extraction error.",
                "Every source gets this task because matching page counts cannot prove that text, numbers, "
                "tables and reading order were extracted correctly. "
                + ("The document-level comparison is recorded below." if finding["resolved"] else
                   "No document-level comparison has been recorded."),
                "Compare the original with the retained locations below, in order. Check that meaningful text, "
                "figure labels, table values and notes are present. Word body elements count paragraphs AND tables "
                "in the file, not printed pages or just visible paragraphs. Gaps in element numbers can be empty layout elements.")
    if code in {"missing_text", "missing_unit"}:
        return ("Detected gap — the original still needs inspection.",
                ("A retained location exists, but its text is empty." if code == "missing_text" else
                 "The inventory includes this original location, but the release has no text unit for it.")
                + " This does not tell us whether the original is blank, contains a figure, or has text that extraction missed.",
                "Open the original at the location shown. For a Word element, use the neighbouring text below to "
                "find it; it may be a figure anchored between paragraphs. If it has words, labels or numbers, "
                "transcribe/correct those into a new candidate. Only verify blank/non-text when there is genuinely "
                "no transcribable content; do not dismiss an image-only scientific page as blank.")
    if code == "ocr_review":
        return ("Required comparison of machine-recognized text.",
                "This location uses OCR. OCR can confuse digits, letters, decimal points and symbols even with a high confidence score.",
                "Compare the displayed transcription with this original page, especially numbers, units, formulas "
                "and table cells. If correct, record verification. If not, edit the extracted data, then compare again.")
    if code == "inventory_missing":
        return ("Completeness cannot yet be checked.",
                "We have no independent list of the original document's expected locations; retained units alone cannot reveal an omitted final page.",
                "Build the location inventory below from a checksum-matched original. This does not approve its text.")
    return ("Detected problem or extraction warning.",
            finding["message"],
            "Compare this location and its extraction warnings with the original. "
            + ("Record verification only if the extraction is correct; otherwise repair it."
               if code == "extraction_review" else
               "Correct the extracted data; verification cannot waive this problem."))


UPDATE_EXTRACTED = {"extracted", "partial", "ocr_required", "no_native_text"}
PROVIDABLE = {"no_explicitly_licensed_pdf", "licensed_locations_failed"}
PROVIDED_LABELS = {"received": "Provided; waiting to be added", "processing": "Provided; being added (OCR can take minutes)",
                   "failed": "Provided copy could not be added", "rolled_back": "Provided copy was removed (rolled back)"}


def provided_items(data_root):
    """Latest operator-provided PDF/link per publication, read from the local ledger."""
    path = data_root / "releases/provided-sources/ledger.json"
    if not path.exists():
        return {}
    items = {}
    for item in sorted(releases.read_json(path.read_bytes())["items"].values(), key=lambda value: value["received_at"]):
        items[item["publication_id"]] = item
    return items


@lru_cache(maxsize=1)
def library_citations(path, modified_ns, size):
    """Retain only compact metrics from the saved discovery snapshot."""
    snapshot = releases.read_json(path.read_bytes())
    captured = snapshot["acquired_at"][:10]
    metrics = {}
    for node in snapshot["nodes"].values():
        work = node.get("work")
        if not work:
            continue
        count = work.get("cited_by_count")
        if count is not None and (type(count) is not int or count < 0):
            raise releases.ReleaseError("Invalid saved OpenAlex citation count")
        retrieved = max((source["retrieved_at"] for source in node["sources"]), default=captured)[:10]
        published = work.get("publication_date")
        annual = None
        if count is not None and published:
            age = (date.fromisoformat(retrieved) - date.fromisoformat(published)).days / 365.25
            annual = count / max(1, age)
        metric = {"citations": count, "citations_per_year": annual,
                  "citation_date": retrieved, "citation_source": work["id"]}
        for kind, value in node["record"]["identifiers"].items():
            if kind in {"doi", "pmid"}:
                identifier = catalog.alias(kind, value)
                if identifier not in metrics or retrieved > metrics[identifier]["citation_date"]:
                    metrics[identifier] = metric
    return metrics


def library_rows(data_root):
    inventory = data_root / "releases/istopmm-first-tier-20261019/bibliography.csv"
    with inventory.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        required = {"id", "title", "acquisition_status", "pdf_sha256", "background_of", "impact_on", "citation_url"}
        if not required.issubset(reader.fieldnames or []):
            raise releases.ReleaseError("Invalid source inventory columns")
        rows = {}
        for row in reader:
            if not row["id"] or row["id"] in rows:
                raise releases.ReleaseError("Missing or duplicate source inventory identity")
            rows[row["id"]] = {**row, "extraction": "not_extracted", "pages": 0, "versions": {}}
    original_rows = [row for row in rows.values()
                     if row["acquisition_status"] == "existing_seed_collection"]
    if original_rows:
        index = data_root / "evidence/index.sqlite"
        with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            originals = {}
            for doi, digest, pages, nonempty in connection.execute(
                    "SELECT p.doi, g.source_pdf_sha256, COUNT(*), "
                    "SUM(CASE WHEN LENGTH(TRIM(g.text)) > 0 THEN 1 ELSE 0 END) "
                    "FROM papers p JOIN pages g ON p.paper_id = g.paper_id "
                    "WHERE g.document_id = 'main' GROUP BY p.doi, g.source_pdf_sha256"):
                identifier = catalog.alias("doi", doi)
                originals.setdefault(identifier, {})[digest] = {
                    "status": "extracted" if pages == nonempty else "partial", "pages": pages}
        for row in original_rows:
            versions = originals.get(row["id"])
            if not versions:
                raise releases.ReleaseError("Original iStopMM source has no main-paper extraction record")
            row["versions"].update(versions)
            row.update(extraction="extracted" if all(
                version["status"] == "extracted" for version in versions.values()) else "partial",
                       pages=sum(version["pages"] for version in versions.values()))
    extraction_root = data_root / "releases/m9-ingestion-001"
    extraction = releases.read_json((extraction_root / "extraction.json").read_bytes())
    manifest = releases.read_json((extraction_root / "pilot.json").read_bytes())
    source_hashes = {source["publication_id"]: source["sha256"] for source in manifest["sources"]}
    for identifier, item in extraction["items"].items():
        if identifier in rows and rows[identifier]["pdf_sha256"] == source_hashes.get(identifier):
            rows[identifier].update(extraction=item["status"], pages=item["pages"])
            rows[identifier]["versions"][source_hashes[identifier]] = {
                "status": item["status"], "pages": item["pages"]}
    ocr_root = data_root / "releases/literature-ocr-001"
    if (ocr_root / "index.json").exists():
        ocr = releases.read_json((ocr_root / "index.json").read_bytes())
        if ocr["manifest_sha256"] != extraction["manifest_sha256"]:
            raise releases.ReleaseError("OCR source manifest differs")
        for identifier, item in ocr["items"].items():
            if identifier not in rows or item["source_sha256"] != rows[identifier]["pdf_sha256"]:
                raise releases.ReleaseError("OCR source version differs from inventory")
            if item["native_sha256"] != extraction["items"][identifier]["sha256"]:
                raise releases.ReleaseError("OCR native extraction identity differs")
            path = releases.safe_file(ocr_root, item["file"])
            if catalog.file_digest(path) != item["sha256"]:
                raise releases.ReleaseError("OCR checkpoint checksum differs")
            rows[identifier].update(extraction=item["status"],
                                    ocr_review_pages=item.get("low_confidence_pages", []))
            rows[identifier]["versions"][item["source_sha256"]]["status"] = item["status"]
    updates = []
    for name in ("m10-updates-001", "source-updates"):
        for path in (data_root / "releases" / name / "runs").glob("*/state.json"):
            state = releases.read_json(path.read_bytes())
            updates.append(state)
    for state in sorted(updates, key=lambda value: (value["started_at"], value["name"])):
        for identifier, item in state["ingestion"].items():
            if item["status"] not in UPDATE_EXTRACTED:
                continue
            source = item["source"]
            row = rows.setdefault(identifier, {
                "id": identifier, "title": source["title"], "authors": "", "publication_date": source["publication_date"],
                "journal": "", "citation_url": "", "background_of": "", "impact_on": "",
                "versions": {},
            })
            previous = row["versions"].get(source["sha256"], {})
            status = (previous["status"] if previous.get("status") in {
                "extracted_with_ocr", "needs_visual_review"} else item.get("ocr", {}).get("status", item["status"]))
            if row.get("pdf_sha256") != source["sha256"]:
                row.pop("ocr_review_pages", None)
            row.update(acquisition_status="downloaded", pdf_sha256=source["sha256"],
                       extraction=status, pages=item["pages"])
            row["versions"][source["sha256"]] = {"status": status, "pages": item["pages"]}
    for item in provided_items(data_root).values():
        row = rows.get(item["publication_id"])
        if row is None:
            continue
        row["provided"] = item
        if item["status"] == "added":
            row["versions"][item["sha256"]] = {"status": item["extraction"], "pages": item["pages"]}
            if row["acquisition_status"] in PROVIDABLE:
                row.update(acquisition_status="provided", pdf_sha256=item["sha256"],
                           extraction=item["extraction"], pages=item["pages"])
                if item.get("ocr"):
                    row["ocr_review_pages"] = item["ocr"]["low_confidence_pages"]
    neighborhood = data_root / "releases/istopmm-first-tier-20261019/neighborhood.json"
    metrics = {}
    if neighborhood.exists():
        stat = neighborhood.stat()
        metrics = library_citations(neighborhood, stat.st_mtime_ns, stat.st_size)
    for row in rows.values():
        row.update(metrics.get(row["id"], {
            "citations": None, "citations_per_year": None, "citation_date": "", "citation_source": ""}))
        row["seed_connections"] = len({
            seed.strip() for field in ("background_of", "impact_on")
            for seed in row[field].split(";") if seed.strip()})
    return sorted(rows.values(), key=lambda row: (
        not row["title"].strip(), row["title"].strip().casefold(), row["id"]))


STYLESHEET = """
/* Adapted USWDS documentation template and public-domain system color tokens.
   https://designsystem.digital.gov/templates/documentation-page/ */
:root{
  color-scheme:light;
  --paper:#fff;--canvas:#eff6fb;--rail:#112f4e;--raised:#f7f9fa;--ink:#1c1d1f;--muted:#565c65;--line:#c6cace;--line-strong:#71767a;
  --rail-ink:#fff;--rail-muted:#d9e8f6;--rail-hover:#274863;--rail-active:#005ea2;--rail-edge:#5dc0d1;--heading:#112f4e;
  --accent:#00687d;--accent-hover:#0e4f5c;--accent-ink:#fff;--accent-soft:#e7f6f8;--focus:#005ea2;
  --ok:#2e6b36;--ok-soft:#e6f1e6;--warn:#8a5600;--warn-soft:#fbf0d6;--bad:#a8291c;--bad-soft:#fbe6e3;
  --bad-ink:#fff;
  --mark:#fde68a;--mark-ink:#1c232b;--code:#1e2630;--code-ink:#e6ebf0;
  --sans:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
  --serif:Charter,"Bitstream Charter","Sitka Text",Cambria,Georgia,serif;
  --mono:ui-monospace,"SF Mono","Cascadia Mono",Menlo,Consolas,monospace;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  color-scheme:dark;
  --paper:#1f303e;--canvas:#11181d;--rail:#112f4e;--raised:#274863;--ink:#f1f3f6;--muted:#c6cace;--line:#565c65;--line-strong:#a9aeb1;
  --rail-ink:#fff;--rail-muted:#d9e8f6;--rail-hover:#274863;--rail-active:#005ea2;--rail-edge:#5dc0d1;--heading:#d9e8f6;
  --accent:#99deea;--accent-hover:#ccecf2;--accent-ink:#11181d;--accent-soft:#203133;--focus:#99deea;
  --ok:#8ccf94;--ok-soft:#1c2e1f;--warn:#e9bf62;--warn-soft:#33290f;--bad:#f2968a;--bad-soft:#3a1d19;
  --bad-ink:#1c1d1f;
  --mark:#6b5a12;--mark-ink:#fff7d6;--code:#0f1215;--code-ink:#dfe5ea;
}}
:root[data-theme="dark"]{
  color-scheme:dark;
  --paper:#1f303e;--canvas:#11181d;--rail:#112f4e;--raised:#274863;--ink:#f1f3f6;--muted:#c6cace;--line:#565c65;--line-strong:#a9aeb1;
  --rail-ink:#fff;--rail-muted:#d9e8f6;--rail-hover:#274863;--rail-active:#005ea2;--rail-edge:#5dc0d1;--heading:#d9e8f6;
  --accent:#99deea;--accent-hover:#ccecf2;--accent-ink:#11181d;--accent-soft:#203133;--focus:#99deea;
  --ok:#8ccf94;--ok-soft:#1c2e1f;--warn:#e9bf62;--warn-soft:#33290f;--bad:#f2968a;--bad-soft:#3a1d19;
  --bad-ink:#1c1d1f;
  --mark:#6b5a12;--mark-ink:#fff7d6;--code:#0f1215;--code-ink:#dfe5ea;
}
:root[data-contrast="more"]{--muted:var(--ink);--line:var(--ink);--line-strong:var(--ink)}
@media (prefers-contrast:more){:root:not([data-contrast="more"]){--muted:var(--ink);--line:var(--ink);--line-strong:var(--ink)}}
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font:15.5px/1.6 var(--sans);color:var(--ink);background:var(--canvas);overflow-wrap:break-word}
a{color:var(--accent);text-underline-offset:.15em;text-decoration-thickness:1px}
a:hover{color:var(--accent-hover);text-decoration-thickness:2px}
:focus-visible{outline:3px solid var(--focus);outline-offset:3px}
.visually-hidden{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.skip-link{position:absolute;left:1rem;top:-3rem;z-index:10;background:var(--accent);color:var(--accent-ink);padding:.5rem .9rem}
.skip-link:focus{top:.75rem}

/* Keep the reading surface calm while navigation and actions carry the theme. */
.shell{display:grid;grid-template-columns:15.5rem minmax(0,1fr);min-height:100vh}
.rail{background:var(--rail);color:var(--rail-ink);border-right:1px solid var(--rail-edge);border-top:5px solid var(--rail-edge);padding:1.25rem 0 1.5rem;
  position:sticky;top:0;height:100vh;overflow-y:auto;display:flex;flex-direction:column;gap:1rem}
.brand{margin:0;padding:0 1.25rem;font-size:1rem;font-weight:700;letter-spacing:-.005em}
.brand a{color:var(--rail-ink);text-decoration:none}
.rail :focus-visible{outline-color:var(--rail-edge)}
.rail input,.rail select{color:var(--ink)}
.quick-search{display:flex;gap:.3rem;margin:0;padding:0 1rem}
.quick-search input{flex:1;min-width:0;margin:0;padding:.35rem .55rem;font-size:.92rem}
.quick-search button{margin:0;padding:.3rem .6rem;font-size:.88rem}
.sidenav{display:flex;flex-direction:column}
.nav-group{margin:1rem 1.25rem .25rem;font-size:.8rem;font-weight:600;color:var(--rail-muted);letter-spacing:.04em}
.nav-group:first-child{margin-top:0}
.sidenav a{display:block;padding:.45rem 1.25rem;color:var(--rail-ink);text-decoration:none;font-size:.93rem;
  border-left:4px solid transparent}
.sidenav a:hover{background:var(--rail-hover);color:var(--rail-ink);text-decoration:underline}
.sidenav a[aria-current="page"]{background:var(--rail-active);border-left-color:var(--rail-edge);font-weight:700}
.appearance{margin:auto 1rem 0;padding-top:1rem;border-top:1px solid var(--rail-edge);font-size:.85rem}
.appearance>summary{color:var(--rail-ink);min-height:2rem}
.appearance>summary::before{border-color:var(--rail-muted)}
.appearance label{display:block;margin-top:.7rem;font-weight:600}
.appearance select{display:block;width:100%;font-size:.9rem}
.appearance p,.appearance noscript{color:var(--rail-muted);font-size:.8rem}
.appearance [role="status"]:empty{display:none}
.content{min-width:0;display:flex;flex-direction:column}
main{flex:1;min-width:0;width:100%;max-width:68rem;padding:2rem 3rem 3rem}
main>h2:first-child{margin:0 0 1.25rem;padding-bottom:1rem;border-bottom:3px solid var(--accent);color:var(--heading);font-size:1.65rem;line-height:1.2;font-weight:700;letter-spacing:-.015em}
main h3{font-size:1.12rem;line-height:1.35;font-weight:650;margin:2rem 0 .5rem}
main h4{font-size:1rem;margin:1.25rem 0 .4rem}
main>p,main>ul,main>ol,.panel>p,.panel>ul,main>dl{max-width:75ch}
.site-footer{padding:1rem 3rem 1.5rem;color:var(--muted);font-size:.83rem;max-width:68rem}

article,.panel{margin:1rem 0;padding:1.25rem;background:var(--paper);border:1px solid var(--line);border-top:3px solid var(--accent);border-radius:.5rem}
article h3,.panel h3{margin-top:0}
.panel+.panel,article+article{margin-top:0}
.panel.danger{border:1px solid color-mix(in srgb,var(--bad) 40%,var(--line));border-left:4px solid var(--bad);
  padding:1rem 1.25rem;margin-top:2rem;border-radius:4px}
.panel.danger h3{color:var(--bad)}
.two-col{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,22rem),1fr));gap:0 2.5rem}
.callout,.alert,.note{padding:.7rem 1rem;max-width:75ch;border-radius:3px}
.callout{background:var(--accent-soft);border-left:3px solid var(--accent)}
.alert{background:var(--bad-soft);border-left:3px solid var(--bad)}
.note{background:var(--raised);color:var(--muted);font-size:.92rem}
.meta{color:var(--muted);font-size:.9rem;margin:.25rem 0}
.lead{font-size:1.08rem;font-weight:600;margin:.2rem 0}
.summary{margin-bottom:.5rem}
.empty-state{padding:1.5rem 0;color:var(--muted);max-width:60ch}
.result-count{color:var(--muted);font-size:.92rem}
.result-count strong{color:var(--ink)}
small{display:block;color:var(--muted);font-size:.82rem;overflow-wrap:anywhere}

/* Overview */
.hero-search{display:block;margin:0 0 1rem}
.hero-search>label{display:block;font-weight:600;margin-bottom:.35rem}
.input-row{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center}
.input-row input[type="search"]{flex:1 1 18rem;font-size:1.05rem;padding:.55rem .75rem;margin:0;border-color:var(--line-strong)}
.input-row label{display:inline-flex;align-items:center;gap:.4rem;color:var(--muted);font-size:.9rem}
.input-row select,.input-row button{margin:0}
.input-row button{padding:.55rem 1rem}
.tally{font-size:1.05rem;margin:1.5rem 0 .2rem}
.tally strong{font-variant-numeric:tabular-nums}
.destinations{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.45rem 1.5rem;margin:0;max-width:62rem}
dl.destinations dt{font-weight:500}
.destinations dd{margin:0;color:var(--muted)}
.steps{padding-left:1.25rem}.steps li{margin:.4rem 0}
.tool-list{display:grid;grid-template-columns:minmax(11rem,max-content) 1fr;gap:.45rem 1.25rem;margin:0}
.tool-list dd{margin:0}

/* Progress: a real sequence, so it keeps its numbers */
.progress-steps{list-style:none;padding:0;margin:.75rem 0 1.25rem;display:flex;flex-wrap:wrap;gap:.35rem 1.5rem;counter-reset:step}
.progress-steps li{counter-increment:step;display:flex;align-items:center;gap:.45rem;color:var(--muted);font-size:.92rem}
.progress-steps li::before{content:counter(step);display:grid;place-items:center;width:1.4rem;height:1.4rem;border-radius:50%;
  border:1px solid var(--line-strong);font-size:.78rem;font-weight:600}
.progress-steps li.active{color:var(--ink);font-weight:600}
.progress-steps li.active::before{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
.progress-steps li.done::before{content:"\\2713";color:var(--ok);border-color:var(--ok)}

/* Forms */
input,select,textarea,button{font:inherit;color:inherit;max-width:100%}
input,select,textarea{background:var(--paper);border:1px solid var(--line-strong);border-radius:4px;padding:.4rem .6rem;margin:.3rem 0}
input:focus,select:focus,textarea:focus{outline:3px solid var(--focus);outline-offset:2px;border-color:var(--accent)}
input[type="file"]{padding:.3rem;border-style:dashed}
button,.button{display:inline-flex;align-items:center;gap:.4rem;background:var(--accent);color:var(--accent-ink);border:1px solid var(--accent);
  border-radius:4px;padding:.4rem .9rem;margin:.3rem 0;font-weight:600;cursor:pointer;text-decoration:none;line-height:1.4}
button:hover,.button:hover{background:var(--accent-hover);border-color:var(--accent-hover);color:var(--accent-ink);text-decoration:none}
button.secondary,.button.secondary{background:var(--paper);color:var(--ink);border-color:var(--line-strong);font-weight:500}
button.secondary:hover,.button.secondary:hover{background:var(--raised);border-color:var(--muted);color:var(--ink)}
button.locate-toggle[aria-pressed="true"]{background:var(--ok-soft);color:var(--ok);border-color:var(--ok)}
button.danger{background:var(--bad);border-color:var(--bad);color:var(--bad-ink)}
button.danger:hover{filter:brightness(1.1)}
button.remove-core{background:transparent;color:var(--bad);padding:.15rem .5rem;font-size:.8rem;font-weight:500}
button.remove-core:hover{background:var(--bad-soft);color:var(--bad)}
dialog{background:var(--paper);color:var(--ink);border:1px solid var(--line-strong);border-radius:6px;
  padding:1.25rem;width:min(42rem,calc(100% - 2rem));max-height:85vh;overflow-y:auto;box-sizing:border-box}
dialog::backdrop{background:rgb(0 0 0 / .6)}
form{margin:1rem 0}
form[method="post"]{display:flex;flex-direction:column;align-items:flex-start;gap:.15rem;max-width:40rem}
form.batch-actions{flex-direction:row;flex-wrap:wrap;gap:.5rem;max-width:none}
form[method="post"] label{font-weight:600;margin-top:.6rem}
form[method="post"] input:not([type="file"]),form[method="post"] textarea{width:100%}
.filters{display:flex;flex-wrap:wrap;align-items:flex-end;gap:.6rem 1rem;padding:0 0 1rem;border-bottom:1px solid var(--line)}
.filters label{display:flex;flex-direction:column;font-size:.85rem;font-weight:600;color:var(--muted);gap:.1rem}
.filters input,.filters select{margin:0;min-width:12rem;font-size:.95rem;color:var(--ink);font-weight:400}
.filters button{margin:0}
textarea{display:block;width:100%;font:.88rem/1.5 var(--mono);resize:vertical}
.copy-field{margin:1rem 0;max-width:62rem}
.copy-head{display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap}
.copy-head label{font-weight:600}
.copy-head button{padding:.2rem .65rem;font-size:.85rem}
button.copied{background:var(--ok-soft);color:var(--ok);border-color:var(--ok)}
#copy-status:empty{display:none}
#copy-status{color:var(--muted);font-size:.9rem}

/* Tables */
.table-scroll{overflow-x:auto;margin:1rem 0}
table{border-collapse:collapse;width:100%;font-size:.93rem;background:var(--paper)}
th,td{text-align:left;vertical-align:top;padding:.6rem .75rem;border-bottom:1px solid var(--line)}
th:first-child,td:first-child{padding-left:0}
th{font-size:.85rem;font-weight:600;color:var(--muted);white-space:nowrap;border-bottom:1px solid var(--line-strong)}
thead th{background:var(--accent-soft);color:var(--ink)}
tbody tr:nth-child(even){background:var(--raised)}
tbody tr:hover td{background:var(--raised)}
td>a:first-child{font-weight:600}
.library-records{list-style:none;padding:0;margin:1rem 0;max-width:none;border-top:1px solid var(--line-strong)}
.library-record{padding:1rem 0;min-width:0;border-bottom:1px solid var(--line)}
.library-record h3,.library-record h4{margin:0 0 .6rem;font-size:1.02rem;overflow-wrap:anywhere}
.library-record dl{display:flex;flex-wrap:wrap;gap:.6rem 2rem;margin:0}
.library-records[aria-label="Library papers"] .library-record dl{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr) minmax(0,1fr)}
.library-record dl>div{min-width:0;max-width:100%}
.library-record dt{font-size:.82rem;color:var(--muted);font-weight:600}
.library-record dd{margin:.15rem 0 0}
.library-record code{overflow-wrap:anywhere;word-break:normal}
.library-record .badge{white-space:normal}
.library-record details{margin:.75rem 0 0;overflow-wrap:anywhere}
.library-record.batch-pair{padding:1rem}
article.library-record.batch-review-item{padding:1rem 1.25rem}
.batch-review-item .batch-review-file-label{display:block;font-weight:600;margin-top:.75rem}
.batch-review-item select{display:block;width:100%;max-width:42rem;min-width:0}
.batch-review-item .batch-review-confirm{display:flex;align-items:flex-start;gap:.55rem;margin-top:.75rem;cursor:pointer}
.batch-review-item .batch-review-confirm input{flex:0 0 auto;width:1.15rem;height:1.15rem;padding:0;margin:.2rem 0 0}
.batch-review-item .batch-review-confirm span{min-width:0}
.batch-pair form[method="post"]{display:block;max-width:none;margin:0}
.batch-pair .two-col>section{min-width:0;overflow-wrap:anywhere}
.batch-pair label{display:block}
.batch-pair select{width:100%;min-width:0}
.batch-pair-actions{display:flex;flex-wrap:wrap;gap:.5rem}
main.library-page{max-width:none}
.library-table-scroll{max-height:75vh;overflow:auto;border-top:1px solid var(--line-strong)}
.library-table{table-layout:fixed;width:100%;min-width:60rem}
.library-table thead{position:sticky;top:0;background:var(--paper);z-index:1}
.library-table th,.library-table td{padding:.5rem;overflow-wrap:anywhere;white-space:normal}
.library-table th:first-child{width:23%}
.library-table th:nth-child(2){width:13%}
.library-table th:nth-child(3){width:10%}
.library-table th:nth-child(4){width:11%}
.library-table th:nth-child(5){width:10%}
.library-table th:nth-child(6){width:11%}
.library-table th:nth-child(7){width:12%}
.library-table th:nth-child(8){width:10%}
.library-table tbody th{color:var(--ink);font-size:inherit;font-weight:500;border-bottom:1px solid var(--line)}
.library-table tbody tr:hover th{background:var(--raised)}
.library-table .badge{white-space:normal;overflow-wrap:normal}
.library-status{display:flex;flex-direction:column;align-items:flex-start;gap:.25rem}
.library-table details{margin:.5rem 0 0;font-size:.85rem;font-weight:400}
.library-table .column-filters input,.library-table .column-filters select{width:100%;min-width:0;font-size:.85rem}
.library-table .sort-direction{color:var(--muted)}
.library-table button{white-space:normal;overflow-wrap:anywhere;min-width:0}
.library-table .column-filters button{font-size:.85rem;padding:.4rem .5rem;white-space:nowrap}
.paper-tabs{display:flex;gap:0;overflow-x:auto;border-bottom:1px solid var(--line-strong);margin:1rem 0}
.paper-tabs a{flex-shrink:0;padding:.65rem 1rem;white-space:nowrap;text-decoration:none;color:var(--muted);
  border-bottom:3px solid transparent;font-weight:600}
.paper-tabs a:hover{background:var(--raised);color:var(--ink)}
.paper-tabs a[aria-current="page"]{color:var(--accent);border-bottom-color:var(--accent);font-weight:700}
.paper-content-heading{display:flex;justify-content:space-between;align-items:center;gap:1rem}
.paper-clear-text{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.75}
.paper-clear-text.markdown{white-space:normal}
.markdown-table-scroll th,.markdown-table-scroll td{overflow-wrap:normal}
.markdown-table-scroll th{white-space:normal}
.markdown-table-scroll thead th:first-child:nth-last-child(n+4){min-width:12rem}
.paper-editor-page{max-width:none}
main form.paper-edit-form{max-width:none;width:100%;display:block}
.paper-edit-form>label,.paper-edit-form>input,.paper-edit-form>textarea{display:block;max-width:48rem}
.paper-edit-form #edit-text{width:100%;max-width:100%;resize:both}
.paper-editor-shell{width:100%;max-width:100%;min-width:min(20rem,100%);resize:horizontal;overflow:auto;padding:0 .5rem .5rem 0}
.editor-toolbar{display:flex;flex-wrap:wrap;gap:.25rem;align-items:center;padding:.5rem;border:1px solid var(--line);background:var(--raised)}
.editor-toolbar button,.editor-toolbar select{font-size:.88rem;margin:0;padding:.3rem .5rem}
.editor-toolbar button[aria-pressed="true"]{background:var(--ok-soft);color:var(--ok)}
.editor-toolbar label{font-weight:400;margin:0}
.editor-toolbar input{width:14rem!important}
.visual-page{border:1px solid var(--line);border-radius:0 0 .4rem .4rem;background:var(--paper);padding:.75rem 1rem;margin-bottom:.75rem}
.visual-page .tiptap{min-height:8rem;outline:none;overflow-wrap:anywhere;white-space:pre-wrap;line-height:1.7}
.visual-page .tiptap p{white-space:pre-wrap}
.visual-page .tiptap:focus{box-shadow:inset 3px 0 var(--accent);padding-left:.6rem}
.visual-page .tiptap ul,.visual-page .tiptap ol{padding-left:1.5rem}
.visual-page .tiptap table{table-layout:fixed}
.visual-page .tiptap td,.visual-page .tiptap th{border:1px solid var(--line);white-space:normal;overflow-wrap:anywhere}
.visual-page .editor-image{display:inline-block;padding:.1rem .4rem;border:1px solid var(--line);border-radius:.25rem;background:var(--raised)}
.editor-options{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center}
[hidden]{display:none!important}
.paper-pdf-page{display:block;width:100%;height:auto;margin:1rem 0;border:1px solid var(--line)}

/* Status labels */
.badge{display:inline-block;padding:.05rem .45rem;border-radius:3px;font-size:.82rem;font-weight:600;line-height:1.55;
  white-space:nowrap;background:var(--raised);color:var(--muted);border:1px solid var(--line)}
.badge.ok{background:var(--ok-soft);color:var(--ok);border-color:color-mix(in srgb,var(--ok) 25%,transparent)}
.badge.warn{background:var(--warn-soft);color:var(--warn);border-color:color-mix(in srgb,var(--warn) 25%,transparent)}
.badge.bad{background:var(--bad-soft);color:var(--bad);border-color:color-mix(in srgb,var(--bad) 25%,transparent)}
.chip{display:inline-block;color:var(--muted);font-size:.85rem;font-weight:600}

/* Disclosure */
details{margin:.5rem 0}
summary{cursor:pointer;font-weight:600;list-style:none;display:flex;gap:.5rem;align-items:baseline}
summary::-webkit-details-marker{display:none}
summary::before{content:"";flex:none;width:.4rem;height:.4rem;border-right:2px solid var(--muted);border-bottom:2px solid var(--muted);
  transform:rotate(-45deg) translateY(-.05rem);transition:transform .12s}
details[open]>summary::before{transform:rotate(45deg) translateY(-.15rem)}
summary:hover{color:var(--accent)}
main>details,.notes{border-top:1px solid var(--line);border-bottom:1px solid var(--line);padding:.65rem 0;margin:1.25rem 0}
main>details+details{border-top:0;margin-top:-1.25rem}
.notes{color:var(--muted);font-size:.93rem}
.notes summary{color:var(--ink)}
.notes h3{color:var(--ink)}
.source-entry{padding:0;margin:0;border-top:0;border-bottom:1px solid var(--line)}
.source-entry summary{padding:.7rem 0;overflow-wrap:anywhere}
.source-entry details{margin:0}
.source-entry dl{padding:.25rem 0 .75rem 1rem}
td>details{margin:0}
td details.provide{margin-top:0}
td details.provide summary{font-size:.85rem;color:var(--accent)}
td details.provide form{display:flex;flex-direction:column;gap:.25rem;margin:.5rem 0;padding:.75rem;background:var(--raised);
  border:1px solid var(--line);border-radius:4px;min-width:16rem}
td details.provide label{display:flex;flex-direction:column;font-size:.82rem;font-weight:600;margin:0}

/* Definition lists */
article dl{display:grid;grid-template-columns:minmax(9rem,max-content) minmax(0,1fr);gap:.3rem 1.25rem;margin:.5rem 0}
article dt{color:var(--muted);font-size:.88rem;font-weight:600}
article dd{margin:0;overflow-wrap:anywhere}
.metadata-list{margin:0;padding-left:1.25rem}
.metadata-list>li+li{margin-top:.65rem}
article dl.metadata-fields{display:block;margin:0;padding:.65rem .85rem;
  border-left:2px solid var(--line);background:var(--surface-2);border-radius:4px}
.metadata-fields>dt:not(:first-child){margin-top:.5rem}
.batch-review-item dl.metadata-fields{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.25rem .85rem}
.batch-review-item .metadata-fields>dt:not(:first-child){margin-top:0}
.coverage-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr));gap:1rem}
.coverage-metrics>div{border:1px solid var(--line);border-radius:6px;padding:1rem}
.coverage-metrics dt{font-size:.9rem}
.coverage-metrics dd{margin:.35rem 0 0;font-size:1.75rem;font-weight:650}
.coverage-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,18rem),1fr));gap:1.5rem}
.coverage-grid section{min-width:0}
.literature-coverage th{overflow-wrap:anywhere}
.literature-coverage td{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.metadata-empty{color:var(--muted)}
main>details dl dt,dl:not(.tool-list) dt{font-weight:600}

/* Text from the papers is set in a reading serif; everything else stays in the interface face */
code{font:.85em/1.4 var(--mono);background:var(--raised);border:1px solid var(--line);border-radius:3px;padding:.05em .3em;overflow-wrap:anywhere}
pre{font:.85rem/1.55 var(--mono);background:var(--code);color:var(--code-ink);border-radius:4px;padding:.85rem 1rem;
  white-space:pre-wrap;overflow-wrap:anywhere;max-width:62rem}
pre.reading{font:1.06rem/1.75 var(--serif);background:none;color:var(--ink);border-left:3px solid var(--line-strong);
  border-radius:0;padding:.25rem 0 .25rem 1.5rem;max-width:70ch}
blockquote{margin:.6rem 0;padding:.1rem 0 .1rem 1rem;border-left:3px solid var(--line-strong);
  white-space:pre-wrap;overflow-wrap:anywhere;font:1.02rem/1.65 var(--serif);max-width:none}
mark{background:var(--mark);color:var(--mark-ink);padding:0 .08em;border-radius:1px}
.hit-title{font-size:1.05rem;margin-bottom:.15rem}
.hit-title+.meta code{margin-left:.5rem}
.hit-title+.meta .chip{margin-right:.4rem}
.reader-head{margin-bottom:.75rem}
.reader-head h3{margin:0 0 .25rem;font-size:1.35rem}
.actions{display:flex;flex-wrap:wrap;gap:.5rem;margin:.6rem 0 0}
.actions .button{margin:0}

/* Pagination */
.pager,main>nav:not(.paper-tabs):not(.tabs){display:flex;flex-wrap:wrap;gap:.5rem;margin:1.25rem 0}
.pager:empty{display:none}
.pager a,main>nav:not(.paper-tabs):not(.tabs) a{display:inline-block;padding:.35rem .85rem;border:1px solid var(--line-strong);border-radius:4px;
  text-decoration:none;font-weight:500;font-size:.92rem;color:var(--ink)}
.pager a:hover,main>nav:not(.paper-tabs):not(.tabs) a:hover{background:var(--raised);border-color:var(--muted);color:var(--ink)}
.pager a[aria-current="page"]{background:var(--raised);border-color:var(--accent);font-weight:700}
.library-pagination{align-items:center}
.library-pagination form{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem;margin:0}
.library-pagination input[type="number"]{width:7rem}
.library-pagination select,.library-pagination button{margin:0}

.help{display:inline-block;vertical-align:middle;margin:.2rem .35rem;position:relative;font-size:.9rem;font-weight:400;
  padding:0;border:0}
.help>summary{display:inline-flex;align-items:center;justify-content:center;width:1.55rem;height:1.55rem;
  padding:0;border:1px solid var(--line-strong);border-radius:50%;cursor:pointer;color:var(--muted);list-style:none}
.help>summary::-webkit-details-marker{display:none}
.help>summary::before{display:none}
.help>summary:hover,.help>summary:focus-visible{color:var(--ink);border-color:var(--accent)}
.help-content{background:var(--paper);color:var(--ink);border:1px solid var(--line-strong);border-radius:6px;
  padding:1rem;box-shadow:0 6px 24px #0003;width:min(30rem,calc(100vw - 3rem));max-height:70vh;overflow:auto;
  text-align:left;line-height:1.5;overflow-wrap:anywhere}
.help[open]>.help-content{position:absolute;z-index:100;left:0;top:100%}
.help-content p:last-child{margin-bottom:0}
.help-content>strong{display:block}

/* Data quality */
.quality-status{display:flex;flex-wrap:wrap;align-items:center;gap:.4rem .75rem;margin:0 0 1.25rem;color:var(--muted)}
.tabs{display:flex;gap:1.5rem;margin:0 0 1rem;border-bottom:1px solid var(--line);flex-wrap:wrap}
.tabs a{padding:.4rem 0;margin-bottom:-1px;border-bottom:2px solid transparent;text-decoration:none;color:var(--muted);font-weight:600}
.tabs a:hover{color:var(--ink)}
.tabs a[aria-current="page"]{color:var(--accent);background:var(--accent-soft);border-bottom-color:var(--accent)}
.kind-chips{list-style:none;padding:0;margin:0 0 .5rem;display:flex;flex-wrap:wrap;gap:.4rem;max-width:none}
.kind-chip{display:inline-block;padding:.15rem .6rem;border:1px solid var(--line-strong);border-radius:4px;
  color:var(--ink);text-decoration:none;font-size:.88rem}
.kind-chip:hover{background:var(--raised);color:var(--ink)}
.kind-chip.active{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600}
.finding-group{margin:2rem 0}
.group-head{display:flex;align-items:baseline;gap:.75rem;flex-wrap:wrap}
.group-head h3{margin:0}
.finding-group>.meta{margin:.3rem 0 .6rem;max-width:75ch}
.finding-list{list-style:none;padding:0;margin:0;border-top:1px solid var(--line-strong);max-width:none}
.finding-list li{border-bottom:1px solid var(--line)}
.finding-row{display:flex;align-items:center;gap:1rem;padding:.6rem .25rem;text-decoration:none;color:var(--ink)}
.finding-row::after{content:"";flex:none;width:.4rem;height:.4rem;border-right:2px solid var(--muted);
  border-top:2px solid var(--muted);transform:rotate(45deg);margin-right:.25rem}
.finding-row:hover{background:var(--raised);color:var(--ink)}
.finding-row:hover strong{color:var(--accent);text-decoration:underline}
.finding-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:.1rem}
.finding-main strong{font-weight:600;overflow-wrap:anywhere}
.finding-main .meta{margin:0}
.back-link{margin:0 0 .5rem}
.back-link a{text-decoration:none;font-weight:600}

@media (max-width:900px){
  .shell{display:block}
  .rail{position:static;height:auto;padding:.85rem 0 .5rem;gap:.6rem;border-right:0;border-bottom:1px solid var(--line)}
  .brand{padding:0 1rem}
  .sidenav{flex-direction:row;overflow-x:auto;padding:0 1rem .25rem;gap:.25rem;scrollbar-width:thin}
  .nav-group{display:none}
  .sidenav a{white-space:nowrap;border:1px solid var(--rail-edge);border-radius:4px;background:var(--rail);font-size:.88rem;padding:.35rem .6rem}
  .sidenav a[aria-current="page"]{border-color:var(--rail-ink);color:var(--rail-ink);text-decoration:underline}
  .appearance{margin:.25rem 1rem;padding-top:.4rem}
  main{padding:1.25rem 1rem 2rem}
  .site-footer{padding:1rem}
  main>h2:first-child{font-size:1.4rem}
  .panel.danger{padding:1rem}
  article dl,.tool-list,.destinations{grid-template-columns:1fr;gap:.1rem}
  article dd,.tool-list dd,.destinations dd{margin-bottom:.55rem}
  .filters input,.filters select{min-width:0;width:100%}
  .filters label{flex:1 1 100%}
  pre.reading{padding-left:1rem}
  th:first-child,td:first-child{padding-left:.5rem}
}
@media (max-width:600px){
  .library-records[aria-label="Library papers"] .library-record dl{grid-template-columns:minmax(0,1fr)}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{transition:none!important;animation:none!important;scroll-behavior:auto!important}
}
@media (forced-colors:active){
  .rail{border-color:CanvasText}
  .sidenav a[aria-current="page"],.paper-tabs a[aria-current="page"],.tabs a[aria-current="page"]{outline:2px solid Highlight;outline-offset:-3px}
  :focus-visible{outline:3px solid Highlight}
}
@media print{
  .rail,.site-footer,.pager,button{display:none!important}
  .shell{display:block}body{background:#fff}
  :root{--ink:#000;--muted:#000;--heading:#000;--paper:#fff;--raised:#fff;--accent:#000;--accent-soft:#fff}
}
"""

HELP_SCRIPT = """
document.querySelectorAll('details.help').forEach(help => {
  const summary = help.querySelector('summary');
  const panel = help.querySelector('.help-content');
  let pinned = false;
  function position() {
    if (!help.open) return;
    panel.style.position = 'fixed';
    const rect = summary.getBoundingClientRect();
    panel.style.left = Math.max(12, Math.min(rect.left, innerWidth - panel.offsetWidth - 12)) + 'px';
    const below = innerHeight - rect.bottom - 12;
    const above = rect.top - 12;
    const placeBelow = below >= Math.min(panel.scrollHeight, innerHeight * .7) || below >= above;
    panel.style.maxHeight = Math.min(innerHeight * .7, Math.max(0, placeBelow ? below : above)) + 'px';
    panel.style.top = Math.max(12, placeBelow ? rect.bottom : rect.top - panel.offsetHeight) + 'px';
  }
  function close() { pinned = false; help.open = false; }
  summary.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') { help.open = true; position(); }
  });
  help.addEventListener('pointerleave', () => {
    if (!pinned && !help.contains(document.activeElement)) help.open = false;
  });
  summary.addEventListener('click', event => {
    event.preventDefault();
    pinned = !pinned;
    help.open = pinned;
    position();
  });
  help.addEventListener('focusout', event => {
    if (!pinned && !help.contains(event.relatedTarget)) help.open = false;
  });
  document.addEventListener('pointerdown', event => { if (!help.contains(event.target)) close(); });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && help.open) {
      const focused = help.contains(document.activeElement);
      close();
      if (focused) summary.focus();
    }
  });
  window.addEventListener('resize', position);
  window.addEventListener('scroll', position, true);
});
"""


LIBRARY_SCRIPT = """
document.querySelectorAll('button.locate-toggle').forEach(button => {
  const form = button.form;
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled) return;
    const data = new FormData(form);
    data.set('action', 'toggle');
    const status = form.querySelector('[data-toggle-status]');
    status.textContent = '';
    button.disabled = true;
    try {
      const response = await fetch(form.getAttribute('action'), {
        method: 'POST', body: data, headers: {'Accept': 'application/json'}
      });
      if (!response.ok) {
        const text = await response.text();
        const parsed = new DOMParser().parseFromString(text, 'text/html');
        throw new Error(parsed.querySelector('[role="alert"]')?.textContent || parsed.body.textContent);
      }
      const result = await response.json();
      button.setAttribute('aria-pressed', String(result.selected));
      button.textContent = 'Locate PDF: ' + (result.selected ? 'on' : 'off');
      document.querySelector('#batch-selected-count').textContent = String(result.selected_count);
    } catch (error) {
      status.textContent = 'Could not change selection: ' + error.message;
    } finally {
      button.disabled = false;
    }
  });
});
"""

SETTINGS_SCRIPT = """
const purgeDialog = document.querySelector('#purge-dialog');
if (purgeDialog && typeof purgeDialog.showModal === 'function') {
  let activeRequest;
  purgeDialog.addEventListener('close', () => activeRequest?.abort());
  purgeDialog.querySelector('[data-close-dialog]').addEventListener('click', () => purgeDialog.close());
  document.querySelectorAll('form[action="/settings/purge-preview"]').forEach(form => {
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const button = form.querySelector('button');
      const content = purgeDialog.querySelector('[data-dialog-content]');
      const controller = new AbortController();
      activeRequest = controller;
      content.textContent = 'Preparing deletion preview. No data has been deleted.';
      content.setAttribute('role', 'status');
      purgeDialog.showModal();
      button.disabled = true;
      try {
        const response = await fetch(form.action, {
          method: 'POST', body: new FormData(form), signal: controller.signal
        });
        const preview = new DOMParser().parseFromString(await response.text(), 'text/html');
        if (!response.ok) {
          throw new Error(preview.querySelector('[role="alert"]')?.textContent ||
            preview.body.textContent || 'Deletion preview unavailable.');
        }
        const main = preview.querySelector('#main');
        if (!main || !main.querySelector('form[action="/settings/purge-paper"]')) {
          throw new Error('Deletion preview unavailable. Reload Manage library and try again.');
        }
        content.replaceChildren(...Array.from(main.childNodes));
        content.querySelector('input[name="confirmation"]')?.focus();
      } catch (error) {
        if (error.name === 'AbortError') return;
        const message = document.createElement('p');
        message.setAttribute('role', 'alert');
        message.textContent = 'Could not load deletion preview: ' + error.message;
        content.replaceChildren(message);
      } finally {
        button.disabled = false;
      }
    });
  });
}
const corePaperSearch = document.querySelector('#core-paper-search');
if (corePaperSearch) {
  const records = Array.from(document.querySelectorAll('[data-core-paper-record]'));
  const count = document.querySelector('#core-paper-search-count');
  const empty = document.querySelector('#core-paper-search-empty');
  corePaperSearch.addEventListener('input', () => {
    const query = corePaperSearch.value.trim().toLocaleLowerCase();
    let visible = 0;
    for (const record of records) {
      const matches = record.textContent.toLocaleLowerCase().includes(query);
      record.hidden = !matches;
      if (matches) visible += 1;
    }
    count.textContent = `${visible} of ${records.length} core papers shown`;
    empty.hidden = visible !== 0;
  });
}
"""

READER_SCRIPT = """
for (const button of document.querySelectorAll("[data-copy]")) {
  const label = button.textContent;
  button.addEventListener("click", async () => {
    const field = document.getElementById(button.dataset.copy);
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(field.value);
      status.textContent = "Copied.";
      button.textContent = "Copied";
      button.classList.add("copied");
      setTimeout(() => { button.textContent = label; button.classList.remove("copied"); }, 1800);
    } catch (error) {
      field.focus(); field.select();
      status.textContent = "Clipboard unavailable. Text selected: use Ctrl+C or Command+C to copy.";
    }
  });
}
"""


def create_app(*, release=None, registry=None, profiles, allowed_collections=None,
               default_collections=None, port=8080, mcp_url="http://127.0.0.1:8000/mcp",
               data_root=None, quality_root=None, project_root=None, pdf_data_root=None, current_store=None,
               experimental_markdown_repository=None, confirm_markdown_rights=False, allow_current_metadata=False):
    if not 1 <= port <= 65535:
        raise ValueError("Invalid website port")
    mcp_url = resource_url(mcp_url)
    if sum(bool(value) for value in (release, registry, current_store)) != 1:
        raise ValueError("Select exactly one release or collection registry")
    if project_root and not (registry or current_store):
        raise ValueError("Project settings require a collection registry")
    if not (registry or current_store) and (allowed_collections or default_collections):
        raise ValueError("Collection selection requires a registry")
    project_root = Path(project_root).absolute() if project_root else None
    current_store = Path(current_store).absolute() if current_store else None
    if allow_current_metadata and not current_store:
        raise ValueError("Current metadata authorization requires a current-state store")
    if current_store and not project_root:
        raise ValueError("Experimental current-state editor requires a separate project root for PDFs and discovery")
    if current_store and (current_store.resolve() != current_store or project_root.resolve() != project_root
                          or current_store.is_relative_to(project_root) or project_root.is_relative_to(current_store)):
        raise ValueError("Current store and project must be separate directories without symlinked paths")
    if current_store and (set(profiles) != {"private_context"}
                          or set(allowed_collections or ["core"]) != {"core"}
                          or set(default_collections or ["core"]) != {"core"}):
        raise ValueError("Experimental current-state editor requires only the private core collection")
    pdf_data_root = Path(pdf_data_root or "releases/pdf-data").absolute()
    if project_root and project_root.resolve() != project_root:
        raise ValueError("Project root cannot contain a symlinked path")
    if project_root and registry and Path(registry).absolute() != project_root / "registry":
        raise ValueError("Project settings must use that project's registry")
    if current_store:
        from .build import project_current_store
        initial = project_current_store.read(current_store)
        if initial["editorial"] is None or initial["published"] is None:
            raise ValueError("Experimental current-state editor requires initialized editorial and published evidence")
        if initial["project"].get("git_markdown_tracking", False) or experimental_markdown_repository or confirm_markdown_rights:
            if not experimental_markdown_repository or not confirm_markdown_rights:
                raise ValueError("Git Markdown requires a separate authorized experimental repository and rights confirmation")
            candidate = Path(experimental_markdown_repository).absolute()
            if not candidate.is_dir() or candidate.resolve() != candidate:
                raise ValueError("Experimental Markdown repository must be a real directory without symlinked paths")
            def git_root(path):
                result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                                        capture_output=True, text=True, check=False)
                return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None
            markdown_root = git_root(candidate)
            if (markdown_root != candidate or markdown_root == git_root(project_root)
                    or project_root.is_relative_to(markdown_root) or current_store.is_relative_to(markdown_root)
                    or markdown_root.is_relative_to(project_root) or markdown_root.is_relative_to(current_store)):
                raise ValueError("Experimental Markdown requires a separate Git repository root")
            experimental_markdown_repository = markdown_root
        store = project_current_store.CurrentCollectionStore(
            current_store, allowed_profiles=profiles, allow_metadata=allow_current_metadata)
    else:
        if experimental_markdown_repository or confirm_markdown_rights:
            raise ValueError("Experimental Markdown requires a current-state editor")
        store = (collections.CollectionStore(registry, allowed_profiles=profiles,
                                        allowed_collections=allowed_collections or [],
                                        defaults=default_collections) if registry else None)
    pinned = None if store else releases.validate(release, allowed_profiles=profiles)
    if store and not project_root:
        store.current()
    data_root = (Path(data_root) if data_root else
                 project_root or (Path(registry).absolute().parent.parent if registry else None))
    if current_store:
        if quality_root:
            raise ValueError("Current-state quality records must use the isolated current-store directory")
        quality_root = current_store / "quality"
    else:
        quality_root = Path(quality_root) if quality_root else (data_root or Path.cwd()) / "releases/data-quality"

    provide_token = secrets.token_urlsafe(32)
    provider_state = {"thread": None, "again": False}
    provider_lock = threading.Lock()
    discovery_lock = threading.Lock()
    discovery_state = {"thread": None, "run": None}
    metadata_state = {"thread": None}
    purge_state = {"thread": None}
    pdf_state = {"thread": None}
    batch_state = {"thread": None, "pause": threading.Event()}
    batch_worker_id = secrets.token_hex(16)

    def batch_running():
        return batch_state["thread"] is not None and batch_state["thread"].is_alive()

    def purge_running():
        return purge_state["thread"] is not None and purge_state["thread"].is_alive()

    def require_idle_project():
        if (purge_running() or metadata_running() or pdf_running()
                or discovery_state["thread"] and discovery_state["thread"].is_alive()):
            raise ValueError("Wait for the active discovery, metadata update, PDF search, or purge to finish before changing core papers")

    def pdf_running():
        return batch_running() or pdf_state["thread"] is not None and pdf_state["thread"].is_alive()

    def metadata_running():
        return metadata_state["thread"] is not None and metadata_state["thread"].is_alive()

    def discovery_root():
        root = (current_store or project_root) / "discovery"
        if root.resolve() != root:
            raise ValueError("Discovery directory cannot contain a symlinked path")
        return root

    def discovery_page(error=None, status_code=200):
        if not project_root or not (project_root / "project.json").is_file():
            body = (f'<p role="alert" class="alert">{escape(error)}</p>' if error else "")
            response = page("Manage library", body
                            + '<p><a href="/settings">Initialize a project</a> and register core papers first.</p>')
            response.status_code = status_code
            return response
        from .build import project_index
        if set(request.args) - {"run", "offset", "direction", "library_offset", *project_index.VIEW_FIELDS}:
            raise ValueError("Unknown discovery parameter")
        body = (f'<p role="alert" class="alert"><strong>Could not complete the request:</strong> {escape(error)}</p>'
                if error else "")
        revision_field = ""
        if current_store:
            project, revision = project_current_store.project_view(current_store)
            revision_field = f'<input type="hidden" name="project_revision" value="{revision}">'
        body += (
            ('<p>Manage discovery. ' if current_store else
             '<p>Manage discovery, Core papers, PDFs and publication metadata. ')
            +
            '<a href="/library">Browse all papers in Library</a> or '
            '<a href="/settings#add-core-papers">add/import Core papers in Project settings</a>.</p>'
            + ('<nav class="management-links" aria-label="Library management tools">'
               '<a href="#discovery">Find related papers</a> · <a href="#batch-pdfs">Batch PDFs</a> · '
               '<a href="#metadata-catalog">Metadata catalog</a></nav>'
               if current_store else '<nav class="management-links" aria-label="Library management tools">'
            '<a href="#discovery">Find related papers</a> · <a href="#core-papers">Core papers and PDFs</a> · '
            '<a href="#batch-pdfs">Batch PDFs</a> · <a href="#metadata-catalog">Metadata catalog</a></nav>')
            +
            '<section class="panel" id="discovery"><h3>Find related papers</h3>'
            + help_note("Finding related papers", "<p>Find References (papers cited by Core papers) or Citing papers "
            "(papers that cite Core papers). "
            "References use OpenAlex and Crossref; citing papers use OpenAlex. These are provider-indexed "
            "relationships, not an exhaustive bibliography or proof of scientific support. "
            "No PDFs are downloaded and your Core papers are not changed.</p>")
            + '<form method="post" action="/discovery">'
            f'<input type="hidden" name="token" value="{provide_token}">'
            + revision_field +
            '<button name="direction" value="background">Find references</button>'
            '<button name="direction" value="impact">Find citing papers</button>'
            '</form>')
        folders = project_index.discovery_runs(project_root, current_store)
        jobs = {p.name: releases.read_json(releases.safe_file(p, "job.json").read_bytes())
                for p in folders.values()}
        runs = sorted(jobs, key=lambda name: (jobs[name]["started_at"], name), reverse=True)
        direction = request.args.get("direction")
        if direction and direction not in {"background", "impact"}:
            raise ValueError("Invalid discovery direction")
        selected_runs = [name for name in runs if not direction or jobs[name]["direction"] == direction]
        run = request.args.get("run", selected_runs[0] if selected_runs else "")
        running = False
        if run:
            if len(run) != 32 or any(c not in "0123456789abcdef" for c in run):
                raise ValueError("Invalid discovery run")
            if run not in folders:
                raise ValueError("Discovery run not found")
            folder = folders[run]
            job = releases.read_json(releases.safe_file(folder, "job.json").read_bytes())
            body += (f"<h3>{escape(discovery_label(job))}</h3>"
                     f"<p>Started: {escape(job['started_at'])}. Status: <strong>{escape(job['status'])}</strong>.</p>")
            if job["status"] == "running":
                thread = discovery_state["thread"]
                if discovery_state["run"] != run or thread is None or not thread.is_alive():
                    body += "<p>The process was interrupted. Start a new search; partial provider responses remain on disk.</p>"
                else:
                    running = True
                    body += ('<p>Discovery is running. This page refreshes every two seconds. '
                             '<a href="/discovery?run=' + run + '">Refresh progress</a>.</p>')
                progress = folder / "discovery-progress.json"
                if progress.is_file():
                    body += '<details><summary>Detailed progress</summary><pre>' + escape(json.dumps(releases.read_json(
                        releases.safe_file(folder, progress.name).read_bytes()), indent=2)) + "</pre></details>"
            elif job["status"] == "failed":
                body += f'<p role="alert">{escape(job["error"])}</p>'
            else:
                from .build import citation_neighborhood
                report = job["report"]
                graph = releases.read_json(releases.safe_file(folder, "neighborhood.json").read_bytes())
                unresolved = citation_neighborhood.unresolved_references(graph)
                body += (f"<p>{report['edges']} provider relationships; "
                         f"{len(unresolved)} unresolved references; "
                         f"{report['seeds_with_provider_gaps']} core papers with provider gaps. "
                         "</p>" + help_note("Relationship counts",
                         "<p>Results are provider occurrences, not deduplicated publications.</p>"))
                titles = discovery_titles(graph)
                failures = [(seed["seed_doi"], provider, result)
                            for seed in graph["seeds"] for provider, result in seed["providers"].items()
                            if result["status"] not in {"complete_indexed_neighborhood", "complete_deposited_references"}]
                body += '<section class="panel" id="coverage-issues"><h4>What needs attention</h4>'
                if unresolved:
                    from .build import project_library
                    core = project["papers"] if current_store else project_library.load(project_root)["papers"]
                    core_openalex = {
                        seed["seed_doi"]: seed["providers"].get("openalex", {}).get("work_id")
                        for seed in graph["seeds"]}
                    body += (
                        '<h5>References OpenAlex could not identify</h5>'
                        '<p>This is a provider metadata gap, not a problem with your PDF or extracted text. '
                        'OpenAlex lists these IDs as References of the linked Core papers, but did not return '
                        'matching paper records. The records may be removed, merged, or temporarily unavailable. '
                        'An ID alone does not establish a title or DOI.</p>'
                        '<p><strong>If OpenAlex says there is no works page:</strong> its website cannot display '
                        'that record either. There is no reference to repair in this app from that ID alone. '
                        'The optional provider links below are diagnostic, not a way to resolve the gap.</p>'
                        '<ol><li>To check the bibliography independently, inspect the linked Core paper. '
                        'The OpenAlex ID is not a bibliography entry number; '
                        'the app cannot tell you which entry an unavailable record represents. '
                        'Do not guess a matching title or DOI.</li>'
                        '<li>Optionally, try the retry button below later in case OpenAlex restores the records. '
                        'It reruns the whole search in this direction. When it finishes, check the newest search&#39;s '
                        'What needs attention section.</li>'
                        + ('' if current_store else
                           '<li>If the new search resolves the records, open <a href="#metadata-catalog">the metadata tools below</a> '
                           'and click <strong>Configure/update metadata catalog</strong> to include the new results.</li>') +
                        '</ol>'
                        '<p><strong>If the records remain missing:</strong> you can continue using the available results. '
                        'The coverage gap remains reported. There is no manual reference-matching or '
                        '&#34;mark resolved&#34; action in the app; checking a bibliography or attaching a PDF does not '
                        'clear this provider gap. You do not need to add the paper to Core papers.</p><ul>')
                    for item in unresolved:
                        identifier = item["openalex_id"]
                        doi = item["seed_doi"]
                        title = core.get(doi, {}).get("title", doi)
                        body += ('<li><dl><div><dt>Core paper citing the unavailable reference</dt>'
                                 f'<dd><a href="https://doi.org/{quote(doi, safe="/")}">{escape(title)}</a>')
                        if core_openalex.get(doi):
                            core_id = core_openalex[doi]
                            body += (f' (<a href="https://openalex.org/{quote(core_id, safe="")}">'
                                     f'Core paper in OpenAlex: {escape(core_id)}</a>)')
                        body += ('</dd></div><div><dt>Unavailable reference cited by this Core paper</dt>'
                                 f'<dd>OpenAlex record ID: <code>{escape(identifier)}</code>. '
                                 'This ID belongs to a cited reference, not to the Core paper above.'
                                 '</dd></div><div><dt>Reference link status</dt><dd>')
                        resolution_status = item.get("resolution_status")
                        if resolution_status == "lookup_failed":
                            body += 'Direct lookup failed; this does not confirm a broken link. '
                        elif resolution_status == "identity_mismatch":
                            body += 'Direct lookup returned a different identity; no replacement was imported. '
                        else:
                            body += ('Missing from saved batch results; not individually checked. '
                                     'Rerun Find references to check this ID. ')
                        if item.get("error"):
                            body += escape(item["error"]) + ' '
                        body += (f'<a href="https://openalex.org/{quote(identifier, safe="")}">'
                                 'Check OpenAlex record (may be unavailable)</a>.')
                        body += '</dd></div></dl></li>'
                    body += "</ul>"
                if failures:
                    body += ('<h5>Provider coverage gaps</h5>'
                             '<p>The provider did not return complete results for these Core papers. '
                             'Review the status or error below and expand <strong>Coverage and limitations</strong> '
                             'for details. A retry may recover a temporary failure, but cannot supply references '
                             'the provider has not indexed or received from the publisher.</p>')
                for doi, provider, result in failures:
                    body += f'<p>{escape(doi)} ({escape(provider)}): {escape(result.get("error", result["status"]))}</p>'
                if unresolved or failures:
                    body += (
                        '<form method="post" action="/discovery">'
                        f'<input type="hidden" name="token" value="{provide_token}">'
                        + revision_field +
                        f'<button name="direction" value="{escape(job["direction"], quote=True)}">'
                        f'Retry {escape(discovery_label(job).lower())}</button></form>'
                        + help_note("Retrying discovery", '<p>This starts a fresh search in this direction, not just the missing records. '
                        + ('' if current_store else 'After it finishes, <a href="#metadata-catalog">update the metadata catalog</a>. ')
                        + ('This saved search will not change; ' if current_store
                           else 'This saved search is historical and will not change; ')
                        + 'review the new search for updated status. '
                        'Retrying does not guarantee providers can resolve these records.</p>'))
                else:
                    body += "<p>No reference issues requiring attention or provider failures in this search.</p>"
                body += "</section>"
                body += discovery_coverage(graph)
                offset = int(request.args.get("offset", "0"))
                if not 0 <= offset <= 1000000:
                    raise ValueError("Invalid discovery offset")
                edges = [edge for edge in graph["edges"] if edge["direction"] == job["direction"]]
                body += '<div class="table-scroll"><table><thead><tr><th>Paper</th><th>DOI</th><th>Core paper DOI</th></tr></thead><tbody>'
                for edge in edges[offset:offset + 50]:
                    node = graph["nodes"][edge["target_provider_record"]]
                    record = node["record"]
                    title = titles[edge["target_provider_record"]] or "[Unresolved title]"
                    doi = record["identifiers"].get("doi", "")
                    body += (f"<tr><td>{escape(title)}</td><td>{escape(doi)}</td>"
                             f"<td>{escape(edge['seed_doi'])}</td></tr>")
                body += "</tbody></table></div>"
                if not edges:
                    body += "<p>No indexed relationships returned. Check provider gaps; this is not proof that none exist.</p>"
                if offset:
                    body += f'<a href="/discovery?run={run}&amp;offset={max(0, offset - 50)}">Previous</a> '
                if offset + 50 < len(edges):
                    body += f'<a href="/discovery?run={run}&amp;offset={offset + 50}">Next</a>'
            body += help_note("Saved search", f"<p>Saved locally: <code>{escape(str(folder))}</code>. "
                              + ("Back up this directory separately from paper-state exports.</p>" if current_store
                                 else "Resetting the project deletes these results.</p>"))
        if runs:
            body += "<h3>Saved searches</h3><ul>"
            for name in runs[:20]:
                job = jobs[name]
                body += (f'<li><a href="/discovery?run={name}">{escape(job["started_at"])}: '
                         f'{escape(discovery_label(job))}</a> ({escape(job["status"])})</li>')
            body += "</ul>"
        body += '</section>'
        if current_store:
            body += batch_management_tools() + metadata_management_tools()
        else:
            body += library_management_tools() + batch_management_tools() + metadata_management_tools()
            body += ('<dialog id="purge-dialog" aria-label="Confirm permanent core-paper removal">'
                     '<button type="button" class="secondary" data-close-dialog>Cancel</button>'
                     '<div data-dialog-content></div></dialog>')
        response = page("Manage library", body, settings_script=not current_store)
        response.status_code = status_code
        response.headers["Cache-Control"] = "no-store"
        if running:
            response.headers["Refresh"] = "2"
        return response

    def start_discovery():
        if not project_root:
            raise ValueError("Project discovery is not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Discovery form expired; reload the page.", status=403, mimetype="text/plain")
        direction = request.form.get("direction")
        labels = DISCOVERY_LABELS
        if direction not in labels:
            raise ValueError("Invalid discovery direction")
        from .build import project_index, project_library
        with discovery_lock:
            if pdf_running():
                return Response("Wait for PDF processing to finish before starting discovery.",
                                status=409, mimetype="text/plain")
            if metadata_running():
                return Response("Wait for the metadata catalog update to finish.", status=409, mimetype="text/plain")
            if current_store:
                project, revision = project_current_store.project_view(current_store)
                if request.form.get("project_revision") != revision:
                    return Response("Core-paper selection changed; reload before starting discovery.",
                                    status=400, mimetype="text/plain")
            else:
                project = project_library.load(project_root)
            if not project["papers"]:
                raise ValueError("Register at least one core paper before discovery")
            if discovery_state["thread"] and discovery_state["thread"].is_alive():
                return Response("Discovery is already running; wait for it to finish.", status=409, mimetype="text/plain")
            run = secrets.token_hex(16)
            if run in project_index.discovery_runs(project_root, current_store):
                raise ValueError("Discovery run ID already exists; retry the search")
            output = discovery_root() / run
            job = {"direction": direction, "label": labels[direction], "status": "running",
                   "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            collections.atomic_json(output, "job.json", job)

            def work():
                try:
                    options = ({"current_store": current_store, "membership_revision": revision}
                               if current_store else {})
                    report = project_library.discover(project_root, output, directions=[direction], **options)
                    job.update(status="complete", report=report)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error,
                        releases.ReleaseError, ValidationError, literature.DiscoveryError) as error:
                    diagnostic("web_discovery_failed", exception_type=type(error).__name__)
                    job.update(status="failed", error=str(error))
                collections.atomic_json(output, "job.json", job)

            thread = threading.Thread(target=work, daemon=True)
            discovery_state["thread"] = thread
            discovery_state["run"] = run
            thread.start()
        return redirect("/discovery?run=" + run, code=303)

    def snapshot(request):
        if store:
            sid = request.args.get("snapshot_id")
            if sid:
                contracts.request("list_sources", {"snapshot_id": sid})
                return store.load(sid)
            return store.current()
        if "snapshot_id" in request.args:
            raise ValueError("Snapshot selection requires a registry")
        return pinned

    def overview():
        if project_root and not (project_root / "registry/active.json").is_file():
            return redirect("/settings")
        current = snapshot(request)
        status = current.call("corpus_status", {})["result"]
        def amount(key, one, many):
            return f"<strong>{status[key]:,}</strong> {one if status[key] == 1 else many}"
        counts = (f"{amount('paper_count', 'paper', 'papers')}, "
                  f"{amount('content_unit_count', 'searchable passage', 'searchable passages')}"
                  + (f" and {amount('claim_count', 'structured claim', 'structured claims')}" if status["claim_count"] else ""))
        tools = "".join(f"<dt><code>{escape(name)}</code></dt><dd>{escape(description)}</dd>"
                        for name, description in DESCRIPTIONS.items())
        visible = current.call("list_collections", {})["result"]["items"]
        memberships = "".join(
            f"<li><strong>{escape(item['title'])}</strong>: {escape(item['coverage'])}</li>" for item in visible)
        destinations = (
            ("/search", "Search evidence", "Find passages, read context and copy citations without AI."),
            ("/connect", "Connect your AI", "MCP setup, verification and credential troubleshooting."),
            ("/library", "Library",
             "Papers found, download/extraction progress and impact rankings."),
            ("/sources", "Sources available to AI",
             "Exact source versions published for MCP search and page-context retrieval."),
            ("/publications", "Publication metadata", "Bibliographic records, including sources not downloaded."),
            ("/coverage", "Literature coverage",
             "How the metadata catalog was assembled and its known limitations."),
        )
        cards = "".join(f'<dt><a href="{href}">{label}</a></dt><dd>{help_note(label, "<p>" + text + "</p>")}</dd>'
                        for href, label, text in destinations)
        health = mcp_url.removesuffix("/mcp")
        return page("Overview",
                    '<form class="hero-search" method="get" action="/search" role="search">'
                    '<label for="overview-query">Search the retained text of your papers</label>'
                    '<div class="input-row"><input id="overview-query" name="query" type="search" required '
                    'placeholder="Words or phrase"><button type="submit">Search evidence</button></div></form>'
                    f'<p class="tally">The library holds {counts}.</p>'
                    + help_note("Application", f"<p>Application {escape(__version__)}; tool contract {contracts.SCHEMA_VERSION}.</p>")
                    + f'<h3>Pages</h3><dl class="destinations">{cards}</dl>'
                    + help_note("Evidence states", '<p>Found, downloaded, extracted, available to AI and scientifically reviewed '
                    "are different states.</p>")
                    + '<details class="notes"><summary>Configured evidence and API</summary>'
                    f'<p>{escape(status["coverage"])}</p>'
                    f"<ul>{memberships}</ul>"
                    "<p>Local authorized evidence only, not all published knowledge. "
                    "Metadata discovery does not imply full-text acquisition. "
                    "Machine extraction is not scientific or human validation.</p>"
                    '<p><a href="/api/collections">Read-only library JSON API</a>: list evidence papers, '
                    "documents and page locations, retrieve text, or run keyword search without an AI model "
                    "or MCP process. See docs/library-api.md for examples. Access is local to this machine.</p></details>"
                    '<details class="notes"><summary>Connecting an AI client (MCP)</summary>'
                    '<div class="two-col"><section><h3>MCP connection</h3>'
                    f"<p>Configured endpoint: <code>{escape(mcp_url)}</code></p>"
                    "<p>Streamable HTTP; bearer token required. Start separately with "
                    "<code>make mcp</code>. This website does not start or probe the MCP server "
                    "and never reads credentials.</p>"
                    "<p>For Claude Code in this project, run "
                    "<code>make connect</code> in the research-papers terminal, then restart Claude Code "
                    "in this project and use <code>/mcp</code>. "
                    "<code>make reconnect</code> replaces this local connection with a fresh token; "
                    "<code>make disconnect</code> removes it and revokes its token. "
                    "These commands do not change papers, evidence or other MCP servers. "
                    "Override <code>CLIENT_PROJECT</code> for another project.</p></section>"
                    '<section><h3>Verify the running MCP server</h3>'
                    '<ol class="steps"><li>Start <code>make mcp</code> with the intended release/collection configuration.</li>'
                    "<li>In another terminal check liveness and readiness:<pre>"
                    f"{escape('curl --fail-with-body ' + health + '/healthz')}\n"
                    f"{escape('curl --fail-with-body ' + health + '/readyz')}"
                    "</pre>Expected: alive and ready. These checks do not validate your client token.</li>"
                    "<li>Connect an MCP client using your current bearer token; list tools "
                    f"({len(DESCRIPTIONS)} in version {escape(__version__)}), call <code>list_collections</code>, then pin its snapshot "
                    "for evidence and catalog calls. Test <code>search_evidence</code> in iStopMM "
                    "and <code>list_publications</code> in a metadata catalog collection.</li>"
                    "<li>See <code>docs/verify-mcp.md</code> in the project for a copy-and-run SDK "
                    "check of the live endpoint. It needs no model provider and never prints the token.</li></ol>"
                    '<p class="note">Opening /mcp in a browser is not a protocol test. '
                    "<code>make test-catalog</code> and <code>make test-http</code> launch separate "
                    "temporary servers; they do not check this running endpoint. "
                    "401 usually means an expired/invalid token; connection refused means no listener.</p></section></div>"
                    f'<h3>Read-only tools</h3><dl class="tool-list">{tools}</dl></details>')

    def available_project_pdfs():
        from .build import project_library
        if pdf_data_root.resolve() != pdf_data_root:
            raise ValueError("PDF data folder cannot contain a symlinked path")
        if not pdf_data_root.exists():
            return {}
        associated_hashes = set()
        if current_store:
            associated_hashes = {source["sha256"] for source in
                                 project_current_store.read(current_store)["editorial"]["bundle"]["sources"]}
        elif project_root and (project_root / "registry/active.json").is_file():
            from .build import project_text
            current = project_text.editorial_store(project_root).current()
            associated_hashes = {
                source["sha256"] for source in current.snapshots["core"]._bundle["sources"]
            }
        return {name: path for name, path in project_library.local_pdf_files(pdf_data_root).items()
                if releases.sha256(path.read_bytes()) not in associated_hashes}

    def pdf_controls(doi, title, *, prefix, pdfs, return_to="/discovery", selected="", summary=None):
        hidden = (f'<input type="hidden" name="token" value="{provide_token}">'
                  f'<input type="hidden" name="doi" value="{escape(doi, quote=True)}">'
                  f'<input type="hidden" name="title" value="{escape(title, quote=True)}">'
                  f'<input type="hidden" name="return_to" value="{return_to}">')
        if current_store:
            hidden += (f'<input type="hidden" name="project_revision" value="'
                       f'{project_current_store.membership_revision(current_store)}">')
        body = ""
        if pdfs:
            body += ('<details><summary>' + (summary or 'Select PDF and attach/extract') + '</summary>'
                     '<form method="post" action="/settings/attach-pdf">' + hidden
                     + f'<label for="{prefix}-pdf">PDF from data folder</label>'
                     f'<select id="{prefix}-pdf" name="pdf" required><option value="">Select a PDF</option>'
                     + "".join(f'<option value="{escape(name, quote=True)}"'
                               + (' selected' if name == selected else '') + f'>{escape(name)}</option>' for name in pdfs)
                     + '</select>'
                     f'<label for="{prefix}-license">License or permission note (optional)</label>'
                     f'<input id="{prefix}-license" name="license">'
                     '<label><input type="checkbox" name="skip_extraction" value="yes">'
                     ' Attach only; I will provide clear text separately.</label>'
                     '<label><input type="checkbox" name="confirm_identity" value="yes" required>'
                     ' I checked that this PDF matches this paper&#39;s title and DOI and am authorized '
                     'to extract it privately.</label><p>Extraction creates a draft, not active RAG evidence.</p>'
                     '<button>Attach PDF and prepare draft</button></form></details>')
        else:
            body += (summary or '') + '<p>No local PDFs yet. Use Find PDF or place an authorized copy in the PDF data folder.</p>'
        body += ('<form method="post" action="/settings/find-pdf">' + hidden
                 + '<button class="secondary">Find PDF</button></form>')
        return body

    def remove_core_form(item):
        return ('<form method="post" action="/settings/purge-preview">'
                f'<input type="hidden" name="token" value="{provide_token}">'
                f'<input type="hidden" name="doi" value="{escape(item["doi"], quote=True)}">'
                f'<button class="danger remove-core" aria-label="Remove {escape(item["title"], quote=True)}">'
                'Remove…</button></form>')

    def library_management_tools():
        from .build import project_library
        initialized = (project_root / "project.json").is_file()
        body = ""
        if initialized:
            status = project_library.status(project_root)
            body += ('<section class="panel" id="core-papers"><h3>Core papers and PDFs</h3>'
                     f'<p>Project: <strong>{escape(status["name"])}</strong>.</p>'
                     f"<p>{len(status['papers'])} core papers registered.</p>")
            awaiting = [item for item in status["papers"] if item["status"] == "awaiting_pdf"]
            searchable = any(item["status"] in {"published", "draft_revision"}
                             for item in [*status["papers"], *status["discovered"]])
            body += ('<ol class="progress-steps"><li class="done">Register core papers</li>'
                     f'<li class="{"done" if not awaiting else "active"}">Attach PDFs</li>'
                     f'<li class="{"done" if searchable else "active"}">Prepare and publish clear text</li>'
                     f'<li class="{"active" if searchable else ""}">Search and connect AI</li></ol>'
                     '<p>Extraction creates drafts. Open <a href="/library?status=draft">clear-text drafts in Library</a>, '
                     'clean them with your own tools, and explicitly publish approved text for retrieval.</p>')
            pdfs = {}
            if awaiting:
                body += ('<p class="callout"><strong>Next step:</strong> '
                         f"{len(awaiting)} of {len(status['papers'])} papers are awaiting a PDF. "
                         "Attach them here; attached papers leave this queue and remain in the core-paper inventory below.</p>")
                pdfs = available_project_pdfs()
                body += ('<h4>Attach PDFs</h4>'
                         f'<p>PDF data folder: <code>{escape(str(pdf_data_root))}</code>. '
                         "Files in this shared folder are preserved when the project is reset. "
                         "Inspect the PDF locally before confirming its identity.</p>")
                body += ('<form method="post" action="/library/batch">'
                         f'<input type="hidden" name="token" value="{provide_token}">'
                         '<button name="action" value="find-all">Find all</button></form>'
                         '<p>Check local PDFs and subfolders first, then search online for missing copies '
                         'for all Core papers awaiting PDF. Review and confirm each match before extraction.</p>'
                         '<p><a href="/library/batch">Review PDF results and confirm extraction</a></p>')
                if not pdfs:
                    body += '<p>No PDFs found. Place .pdf files in the PDF data folder, then reload this page.</p>'
                queue_rows = []
                for index, item in enumerate(awaiting):
                    state = badge(escape(item["status"]))
                    state = pdf_controls(item["doi"], item["title"], prefix=f"attach-{index}",
                                         pdfs=pdfs, summary=state)
                    queue_rows.append('<li class="library-record">'
                                      f"<h4>{escape(item['title'])}</h4><dl>"
                                      f"<div><dt>DOI</dt><dd><code>{escape(item['doi'])}</code></dd></div>"
                                      f"<div><dt>Status</dt><dd>{state}</dd></div></dl>"
                                      + remove_core_form(item) + '</li>')
                body += '<ul class="library-records awaiting-papers">' + "".join(queue_rows) + "</ul>"
            if status["papers"]:
                rows = []
                for item in status["papers"]:
                    from .build import project_index
                    state = badge(project_index.LABELS[item["status"]])
                    rows.append('<li class="library-record" data-core-paper-record>'
                                f"<h4>{escape(item['title'])}</h4><dl>"
                                f"<div><dt>DOI</dt><dd><code>{escape(item['doi'])}</code></dd></div>"
                                f"<div><dt>Status</dt><dd>{state}</dd></div></dl>"
                                + remove_core_form(item) + '</li>')
                body += ('<details class="core-paper-inventory"><summary>All core papers '
                         f'({len(status["papers"])})</summary>'
                         '<p>Attached papers remain registered here. Search by title, DOI, or status.</p>'
                         '<label for="core-paper-search">Find a core paper</label>'
                         '<input id="core-paper-search" type="search" autocomplete="off">'
                         f'<p id="core-paper-search-count" aria-live="polite">{len(status["papers"])} core papers shown</p>'
                         '<p id="core-paper-search-empty" hidden>No core papers match that search.</p>'
                         '<ul class="library-records">' + "".join(rows) + "</ul></details>")
            body += "</section>"
            body += help_note("Find PDF", '<p><strong>Find PDF</strong> first checks the local PDF data folder and subfolders for a suggested match. '
                     'If none is found, it looks for an explicitly licensed open-access copy using OpenAlex. '
                     'Downloads go to the PDF data folder; inspect the file and confirm identity and permission '
                     'before attaching. A missing result is not proof that no copy exists.</p>')
            if (project_root / "pdf-job.json").is_file():
                body += '<p><a href="/settings/pdf-progress">Latest Find PDF result/progress</a></p>'
        return body

    def batch_management_tools():
        from .build import project_batch, project_index
        view = {name: request.args.get(name, "asc" if name == "order" else "")
                for name in project_index.VIEW_FIELDS}
        offset = int(request.args.get("library_offset", "0"))
        if not 0 <= offset <= 1000000:
            raise ValueError("Invalid library offset")
        result = project_index.library_page(project_root, offset=offset, current_store=current_store, **view)
        job = project_batch.load(current_store or project_root)
        selected_count = sum(item["selected"] for item in job["items"].values())
        hidden = (f'<input type="hidden" name="token" value="{provide_token}">'
                  '<input type="hidden" name="return_to" value="/discovery">'
                  + "".join(f'<input type="hidden" name="{name}" value="{escape(str(value), quote=True)}">'
                            for name, value in {**view, "offset": offset}.items()))
        filtered = any(view[name] for name in project_index.VIEW_FIELDS if name not in {"sort", "order"})
        return (
            '<section class="panel" id="batch-pdfs"><h3>Batch PDFs</h3>'
            f'<p><span id="batch-selected-count">{selected_count}</span> papers marked for PDF location.</p>'
            f'<p>{result["matching"]} {"filtered" if filtered else "matching"} Library records. '
            f'<a href="/library?{escape(urlencode({**view, "offset": offset}), quote=True)}">'
            'Browse these results or change filters and selection</a>.</p>'
            + (f'<p>Using the Library filters and sorted page starting at record {offset + 1}.</p>'
               if filtered or offset or view["sort"] else "")
            + help_note("Batch PDF selection", '<p>Only papers with a DOI/title awaiting PDF can be selected. '
                        'Download first; review and confirm before extraction. '
                        'Mark individual papers using Locate PDF in Library or use the controls below. '
                        'Marking papers does not start PDF location; choose Locate selected PDFs to start.</p>')
            + '<form method="post" class="batch-actions" action="/library/batch">' + hidden
            + '<button name="action" value="page">Mark papers on this page for PDF location</button>'
            f'<button name="action" value="all">Mark all matching papers for PDF location ({result["matching"]} records; eligible only)</button>'
            '<button name="action" value="clear" class="secondary">Clear all PDF location marks</button>'
            '<button name="action" value="locate">Locate selected PDFs</button></form>'
            '<p><a href="/library/batch">Review batch results and confirm extraction</a></p></section>')

    def metadata_management_tools():
        if current_store:
            return (
                '<section class="panel" id="metadata-catalog"><h3>Configure publication metadata</h3>'
                '<p>Build a current-store catalog from completed searches in both the current store and '
                'the normal project. It uses saved provider metadata, makes no network requests and '
                'does not attach or publish paper text. Provider gaps remain visible.</p>'
                '<form method="post" action="/settings/configure-metadata">'
                f'<input type="hidden" name="token" value="{provide_token}">'
                '<button>Configure/update metadata catalog</button></form>'
                '<p><a href="/publications">Publication metadata</a> · '
                '<a href="/coverage">Literature coverage</a> · '
                '<a href="/settings/metadata-progress">Latest catalog update/progress</a></p></section>')
        return (
            '<section class="panel" id="metadata-catalog"><h3>Configure publication metadata</h3>'
            + help_note("Updating the catalog", '<ol><li>Use Find references or Find citing papers above. '
            'Wait for each search to complete.</li>'
            '<li>Click Configure/update metadata catalog below to publish metadata from completed searches.</li>'
            '<li>Run this again after new searches to update Publication metadata and Literature coverage.</li></ol>'
            '<p>This uses saved local metadata; it makes no network requests and downloads no PDFs. '
            'Incomplete provider coverage and unresolved references remain labelled. '
            'Attach at least one Core paper or discovered-paper PDF first to create the project registry. '
            'The catalog is preserved when you attach more PDFs; factory reset deletes it.</p>')
            + '<form method="post" action="/settings/configure-metadata">'
            f'<input type="hidden" name="token" value="{provide_token}">'
            '<button>Configure/update metadata catalog</button></form>'
            '<p><a href="/publications">Publication metadata</a> · '
            '<a href="/coverage">Literature coverage</a> · '
            '<a href="/settings/metadata-progress">Latest catalog update/progress</a></p>'
            + help_note("Metadata over MCP", '<p>To expose this metadata catalog to AI over MCP too, restart your MCP server with '
            '<code>COLLECTIONS="core metadata"</code> and keep <code>DEFAULT_COLLECTIONS=core</code>. '
            'The catalog contains bibliography, not full-text evidence.</p>') + '</section>')

    def openalex_settings():
        from .build import project_library
        key_configured = project_library.openalex_key_path(project_root).is_file()
        return (
            '<section class="panel"><h3>OpenAlex API key</h3>'
            f'<p>Status: <strong>{"Configured" if key_configured else "Not configured"}</strong>. '
            '</p>'
            + ('<p>This key is shared with the normal project for this installation; '
               'saving or removing it affects both instances.</p>' if current_store else '')
            + help_note("OpenAlex API key", '<p>A key enables cursor pagination beyond 10,000 incoming citations.</p>'
            '<p><a href="https://openalex.org/signup">Create a free OpenAlex account</a>, then '
            '<a href="https://openalex.org/settings/api-key">copy your API key from OpenAlex settings</a>. '
            '<a href="https://help.openalex.org/api/authentication/">API key instructions</a>.</p>')
            + '<form method="post" action="/settings/openalex-key">'
            f'<input type="hidden" name="token" value="{provide_token}">'
            '<label for="openalex-key">New OpenAlex API key</label>'
            '<input id="openalex-key" name="api_key" type="password" maxlength="512" autocomplete="new-password" required>'
            '<button>Save API key</button></form>'
            + help_note("Key storage and use", '<p>The saved key is never displayed. It is stored privately for this installation, '
            'survives project reset, and is sent only to OpenAlex. New searches use it automatically; '
            'existing incomplete results are unchanged. Start a new Find citing papers search'
            ' and then update the metadata catalog.</p>')
            + (f'<form method="post" action="/settings/openalex-key">'
               f'<input type="hidden" name="token" value="{provide_token}">'
               '<button name="action" value="remove">Remove saved API key</button></form>'
               if key_configured else "") + '</section>')

    def project_settings(error=None, status_code=200):
        if not project_root:
            response = page("Project settings", "<p>Project settings are not enabled for this website.</p>")
            response.status_code = 404
            return response
        from .build import project_library
        if current_store:
            project, revision = project_current_store.project_view(current_store)
            body = (f'<p>Project: <strong>{escape(project["name"])}</strong>. '
                    f'{len(project["papers"])} Core papers registered.</p>'
                    + (f'<p role="alert" class="alert">{escape(error)}</p>' if error else "")
                    + '<section class="panel" id="add-core-papers"><h3>Add Core papers</h3>'
                    '<p>Adding a Core paper selects it for discovery; it does not attach a PDF or publish text. '
                    'If this paper is already attached, its existing evidence remains unchanged.</p>')
            fields = (f'<input type="hidden" name="token" value="{provide_token}">'
                      f'<input type="hidden" name="project_revision" value="{revision}">')
            body += ('<form method="post" action="/settings/add-papers">' + fields
                     + '<label for="add-doi">DOI</label><input id="add-doi" name="doi" required>'
                     '<label for="add-title">Title</label><input id="add-title" name="title" maxlength="1024" required>'
                     '<button>Add Core paper</button></form><h4>Import additional Core papers</h4>'
                     '<p>CSV needs doi,title columns; JSON uses the project manifest format. '
                     'Duplicate DOIs are rejected and an invalid import adds nothing.</p>'
                     '<form method="post" action="/settings/import-papers" enctype="multipart/form-data">' + fields
                     + '<label for="import-papers">CSV or JSON file</label>'
                     '<input id="import-papers" name="papers" type="file" accept=".csv,.json" required>'
                     '<button>Import Core papers</button></form></section>')
            tracking_enabled = project.get("git_markdown_tracking", False)
            body += ('<section class="panel"><h3>Current paper records</h3>'
                     '<p>The current editable clear text, published text and RAG settings are saved '
                     'in per-paper records. Publishing and RAG activation remain separate actions.</p>'
                     f'<p>Paper records: <code>{escape(str(current_store / "papers"))}</code>. '
                     'When this directory is tracked by Git, changes can be reviewed and committed '
                     'with Git; the app does not stage or commit them.</p></section>'
                     '<section class="panel"><h3>Optional Markdown views</h3>'
                     '<p>These are generated views, not the paper records. They contain private article text. '
                     'The app does not stage or commit them; disabling their export retains existing files.</p>')
            if experimental_markdown_repository:
                body += (f'<p>Authorized destination: <code>{escape(str(experimental_markdown_repository))}</code>.</p>'
                         '<form method="post" action="/settings/git-markdown">' + fields
                         + f'<input type="hidden" name="enabled" value="{"false" if tracking_enabled else "true"}">'
                         + ('' if tracking_enabled else
                            '<label><input type="checkbox" name="confirm_rights" value="yes" required> '
                            'I am authorized to store these texts in this Git repository and its remote.</label>')
                         + f'<button>{"Disable" if tracking_enabled else "Enable"} Git Markdown tracking</button></form>')
            else:
                body += '<p>Optional Markdown export is not configured.</p>'
            body += ('</section><p>Some project settings and permanent removal are not yet available '
                     'in this experimental mode.</p>')
            body += openalex_settings()
            response = page("Project settings", body)
            response.status_code = status_code
            return response
        initialized = (project_root / "project.json").is_file()
        body = help_note("Project storage", "<p>Manage the independent private project configured for this website. "
                         f"Project root: <code>{escape(str(project_root))}</code>.</p>")
        if error:
            body += f'<p role="alert" class="alert"><strong>Could not complete the request:</strong> {escape(error)}</p>'
        if initialized:
            project = project_library.load(project_root)
            body += (f'<p>Project: <strong>{escape(project["name"])}</strong>. '
                     f'{len(project["papers"])} Core papers registered.</p>'
                     '<p><a href="/discovery">Manage library</a> to review or remove Core papers, attach PDFs, '
                     'find related papers, run batch PDF tools and update the metadata catalog.</p>')
            tracking_enabled = project.get("git_markdown_tracking", False)
            body += ('<section class="panel"><h3>Track Markdown in Git</h3>'
                     '<p>Store current draft and published Markdown views in '
                     '<code>project-markdown/</code> at the Git repository root. This includes article text; '
                     'generated views are overwritten when the corresponding state changes. '
                     'stage, commit and push only if your repository is authorized for that content. '
                     'The app does not stage or commit these files. Existing Git files '
                     'are left in place when tracking is disabled.</p>'
                     '<form method="post" action="/settings/git-markdown">'
                     f'<input type="hidden" name="token" value="{provide_token}">'
                     f'<input type="hidden" name="enabled" value="{"false" if tracking_enabled else "true"}">'
                     + ('<label><input type="checkbox" name="confirm_rights" value="yes" required> '
                        'I am authorized to store these texts in this Git repository and its remote.</label>'
                        if not tracking_enabled else "")
                     + f'<button>{"Disable" if tracking_enabled else "Enable"} Git Markdown tracking</button>'
                     '</form></section>')
            body += (
                '<section class="panel" id="add-core-papers"><h3>Add core papers</h3>'
                + help_note("Adding core papers", '<p>New papers start awaiting PDF. Adding a paper does not download it. '
                'Run discovery again to include new core papers in reference/citation searches.</p>')
                + '<form method="post" action="/settings/add-papers">'
                f'<input type="hidden" name="token" value="{provide_token}">'
                '<label for="add-doi">DOI</label><input id="add-doi" name="doi" required>'
                '<label for="add-title">Title</label><input id="add-title" name="title" maxlength="1024" required>'
                '<button>Add core paper</button></form>'
                '<h4>Import additional core papers</h4>'
                + help_note("Import format", '<p>CSV needs doi,title columns; JSON uses the same manifest format as initialization. '
                'Duplicate DOIs are rejected; an invalid import adds nothing.</p>')
                + '<form method="post" action="/settings/import-papers" enctype="multipart/form-data">'
                f'<input type="hidden" name="token" value="{provide_token}">'
                '<label for="import-papers">CSV or JSON file</label>'
                '<input id="import-papers" name="papers" type="file" accept=".csv,.json" required>'
                '<button>Import core papers</button></form></section>')
            body += ('<section class="panel"><h3>Soft reset — preserve library material</h3>'
                     '<p>Return to Core papers upload without deleting PDFs, extracted text, cleaned drafts, '
                     'tables, history or saved discovery. The current project is preserved outside the active root. '
                     'Reimported Core papers and papers encountered in new discovery reuse matching DOI/PDF material '
                     'as drafts; nothing is automatically published for RAG. Discovery selections start fresh. '
                     'Preserved copies also survive purge or factory reset of the new active project.</p>'
                     '<form method="post" action="/settings/soft-reset">'
                     f'<input type="hidden" name="token" value="{provide_token}">'
                     '<label for="soft-reset-confirm">Type SOFT RESET to confirm</label>'
                     '<input id="soft-reset-confirm" name="confirmation" required autocomplete="off">'
                     '<button class="secondary">Soft reset (keep material)</button></form></section>')
            body += ('<section class="panel danger"><h3>Reset to factory settings</h3>'
                     "<p>This permanently deletes everything inside this project's root, including its PDFs, "
                     "extracted evidence, snapshots, discovery output and settings. It cannot be undone. "
                     "Files outside the project root are not affected.</p>"
                     '<form method="post" action="/settings/reset">'
                     '<label for="reset-confirm">Type RESET PROJECT to confirm</label> '
                     '<input id="reset-confirm" name="confirmation" required autocomplete="off">'
                     '<button type="submit" class="danger">Reset to factory settings</button></form></section>')
        else:
            from .build import project_preservation
            retained = project_preservation.archives(project_root)
            if retained:
                body += (f'<p role="status">{len(retained)} preserved project(s) available. '
                         'Upload your Core papers to reuse previously attached PDFs, clear-text drafts and tables '
                         'by DOI and verified PDF checksum. Restored text needs explicit publication for RAG. '
                         'Original Core papers manifests remain in the preserved projects.</p>')
            body += ('<section class="panel"><h3>Initialize project</h3>'
                     "<ol class=\"progress-steps\"><li class=\"active\">Register core papers</li>"
                     "<li>Attach PDFs</li><li>Search and connect AI</li></ol>"
                     "<p>Select a core-paper CSV (doi and title columns) or JSON manifest "
                     "(schema_version 1 with a papers list of doi/title records). The file is validated "
                     "before project data is created. Original PDFs are not uploaded or acquired here.</p>"
                     '<form method="post" action="/settings/initialize" enctype="multipart/form-data">'
                     '<label for="project-name">Project name</label> '
                     '<input id="project-name" name="name" maxlength="256" value="My research project" required>'
                     '<label for="project-auth">Private-use authorization basis</label>'
                     f'<textarea id="project-auth" name="authorization" required rows="3">'
                     f'{escape(PROJECT_AUTHORIZATION_DEFAULT)}</textarea>'
                     '<label for="core-papers">Core papers file (.csv or .json)</label> '
                     '<input id="core-papers" name="papers" type="file" accept=".csv,.json" required>'
                     '<button type="submit">Initialize project</button></form>'
                     "<p>The authorization note records your stated basis; it does not verify rights. "
                     "Registered papers start as awaiting PDF unless preserved material is restored.</p></section>")
        body += openalex_settings()
        response = page("Project settings", body)
        response.status_code = status_code
        return response

    def add_project_papers():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Settings form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_library
        try:
            with discovery_lock:
                require_idle_project()
                if request.path == "/settings/import-papers":
                    upload = request.files.get("papers")
                    if upload is None or not upload.filename:
                        raise ValueError("Choose a CSV or JSON core-paper file")
                    data = upload.stream.read(PROJECT_UPLOAD_MAX_BYTES + 1)
                    if len(data) > PROJECT_UPLOAD_MAX_BYTES:
                        raise ValueError("The core-papers file exceeds the 4 MiB limit")
                    suffix = Path(upload.filename).suffix.casefold()
                    if suffix not in {".csv", ".json"}:
                        raise ValueError("Choose a .csv or .json core-paper file")
                    rows = (project_library.read_csv_bytes(data) if suffix == ".csv"
                            else project_library.read_manifest_bytes(data))
                else:
                    rows = [{"doi": request.form.get("doi", ""), "title": request.form.get("title", "")}]
                if current_store:
                    project_current_store.register_core_papers(
                        current_store, rows, expected=request.form.get("project_revision", ""))
                else:
                    project_library.register(project_root, rows)
        except ValueError as error:
            return project_settings(str(error), 400)
        return redirect("/settings", code=303)

    def perform_core_purge():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Settings form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_purge
        with discovery_lock:
            require_idle_project()
            doi = request.form.get("doi", "")
            data = project_purge.plan(project_root, doi, pdf_data_root, prepare=False)
            report = project_purge.summary(data)
            if request.path == "/settings/purge-preview":
                body = (
                    f'<h3>{escape(report["title"])}</h3><p>DOI: <code>{escape(report["doi"])}</code>.</p>'
                    '<p>This permanently removes the paper from core and AI evidence, its project PDFs/text, '
                    'and discovered records connected only to it. Shared connections to remaining core papers stay.</p>'
                    f'<p>{report["related_removed"]} provider relationship records lose their last core connection.</p>'
                    '<p>Connections are determined from saved provider results, which may be incomplete. '
                    'Review the preview carefully; this is not an exhaustive check of every bibliography.</p>'
                    '<p>Affected historical evidence snapshots and metadata catalogs are deleted. Discovery response caches '
                    'are deleted and saved search results are filtered. The current metadata catalog is rebuilt if configured. '
                    'Old snapshot links may stop working. This is not reversible.</p>'
                    '<p>Stop any MCP servers before purging and restart them afterward to discard cached old evidence. '
                    'This removes application-managed copies, not external backups or copies elsewhere on your computer. '
                    'Text in retained core PDFs is not rewritten if it cites the removed paper.</p>'
                    '<p>Figure files are preserved because their ownership is not tracked. Saved RAG drafts and '
                    'checks for identified removed sources are deleted; unassociated files are preserved. '
                    'Review preserved files separately if they contain material you intend to delete.</p>'
                    '<h4>Matching shared PDFs to delete</h4><ul>'
                    + "".join(f'<li>{escape(path)}</li>' for path in report["pdf_copies"])
                    + ('<li>No matching shared PDF copies.</li>' if not report["pdf_copies"] else "")
                    + '</ul><form method="post" action="/settings/purge-paper">'
                    f'<input type="hidden" name="token" value="{provide_token}">'
                    f'<input type="hidden" name="doi" value="{escape(report["doi"], quote=True)}">'
                    f'<input type="hidden" name="plan_id" value="{project_purge.fingerprint(data)}">'
                    '<label>Type the full DOI to confirm permanent deletion'
                    '<input name="confirmation" required autocomplete="off"></label>'
                    '<button class="danger">Permanently purge paper and exclusive related material</button></form>'
                    '<p><a href="/discovery#core-papers">Cancel and return to Manage library</a></p>')
                return page("Confirm permanent core-paper removal", body)
            if request.form.get("confirmation") != report["doi"]:
                raise ValueError("Type the full DOI exactly to confirm permanent deletion")
            plan_id = request.form.get("plan_id", "")
            if not hmac.compare_digest(plan_id, project_purge.fingerprint(data)):
                raise ValueError("Project data changed or the confirmation expired; review a new purge preview")
            job = {"status": "running", "message": "Preparing permanent paper removal"}
            purge_state["job"] = job
            collections.atomic_json(project_root, "purge-job.json", job)

            def progress(message):
                job["message"] = message
                collections.atomic_json(project_root, "purge-job.json", job)

            def work():
                try:
                    result = project_purge.purge(project_root, doi, pdf_data_root, progress=progress,
                                                 expected_plan=plan_id)
                    job.update(status="complete", message="Paper and exclusive related material permanently removed",
                               report=result)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, ValidationError) as error:
                    diagnostic("web_core_purge_failed", exception_type=type(error).__name__)
                    job.update(status="failed", message=str(error))
                store.clear_cache()
                collections.atomic_json(project_root, "purge-job.json", job)

            thread = threading.Thread(target=work, daemon=True)
            purge_state["thread"] = thread
            thread.start()
        return redirect("/settings/purge-progress", code=303)

    def purge_core_paper():
        try:
            return perform_core_purge()
        except ValueError as error:
            diagnostic("web_core_purge_rejected", exception_type=type(error).__name__)
            return discovery_page(str(error), 400)

    def purge_progress():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        path = project_root / "purge-job.json"
        if purge_running():
            job = dict(purge_state["job"])
        elif path.is_file():
            job = releases.read_json(releases.safe_file(project_root, path.name).read_bytes())
        else:
            return redirect("/discovery")
        running = job["status"] == "running" and purge_running()
        message = job["message"]
        if job["status"] == "running" and not running:
            message = "Paper purge was interrupted. Inspect project data before retrying; deletion may be incomplete."
        body = f'<p role="status">{escape(message)}</p>'
        if running:
            body += '<progress aria-label="Permanently removing paper"></progress><p>Do not stop the app during deletion.</p>'
        else:
            if job["status"] == "complete":
                report = job["report"]
                body += (f'<p>Removed: {escape(report["title"])} ({escape(report["doi"])}). '
                         f'{len(report["pdf_copies"])} shared PDF copies deleted.</p>')
            body += ('<p><a href="/discovery">Manage library</a> | <a href="/library">Library</a></p>'
                     '<p>Restart any running MCP server to discard cached old snapshots.</p>')
        response = page("Permanent paper removal", body)
        response.headers["Cache-Control"] = "no-store"
        if running:
            response.headers["Refresh"] = "2"
        return response

    def save_project_openalex_key():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Settings form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_library
        if request.form.get("action") == "remove":
            path = project_library.openalex_key_path(project_root)
            if path.is_symlink():
                raise ValueError("OpenAlex API key file cannot be a symlink")
            path.unlink(missing_ok=True)
        else:
            project_library.save_openalex_key(project_root, request.form.get("api_key", ""))
        return redirect("/settings", code=303)

    def configure_git_markdown():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Settings form expired; reload the page.", status=403, mimetype="text/plain")
        if current_store and request.form.get("enabled") not in {"true", "false"}:
            return project_settings("Select whether to enable or disable Git Markdown tracking.", 400)
        enabled = request.form.get("enabled") == "true"
        if enabled and request.form.get("confirm_rights") != "yes":
            return project_settings("Confirm authorization before tracking article text in Git.", 400)
        from .build import project_library
        try:
            with discovery_lock:
                require_idle_project()
                if current_store:
                    result = project_current_store.set_git_markdown_tracking(
                        current_store, experimental_markdown_repository, enabled=enabled,
                        expected=request.form.get("project_revision", ""),
                        rights_confirmed=request.form.get("confirm_rights") == "yes")
                else:
                    result = project_library.set_git_markdown_tracking(project_root, enabled)
        except ValueError as error:
            if current_store and (current_store / "markdown-transaction.json").exists():
                return error_response("Git Markdown setup was interrupted. Stop this editor and run "
                                      "recover-current-markdown with the original repository; tracking may "
                                      "already be enabled.", "markdown_recovery_required", 503)
            return project_settings(str(error), 400)
        message = ("Git Markdown tracking enabled; "
                   f"{result['files']} current versions exported." if enabled
                   else "Git Markdown tracking disabled; existing files were retained.")
        return project_settings(message)

    def initialize_project():
        if not project_root:
            return project_settings("Project settings are not enabled for this website.", 404)
        if (project_root / "project.json").exists():
            return project_settings("This project is already initialized.", 409)
        upload = request.files.get("papers")
        if upload is None or not upload.filename:
            return project_settings("Choose a CSV or JSON core-papers file.", 400)
        data = upload.stream.read(PROJECT_UPLOAD_MAX_BYTES + 1)
        if len(data) > PROJECT_UPLOAD_MAX_BYTES:
            return project_settings("The core-papers file exceeds the 4 MiB limit.", 400)
        suffix = Path(upload.filename).suffix.casefold()
        from .build import project_library
        try:
            if suffix == ".csv":
                papers = project_library.read_csv_bytes(data)
            elif suffix == ".json":
                papers = project_library.read_manifest_bytes(data)
            else:
                return project_settings("Choose a .csv or .json core-papers file.", 400)
            project_library.initialize(project_root, request.form.get("name", ""),
                                       request.form.get("authorization", PROJECT_AUTHORIZATION_DEFAULT), papers)
        except ValueError as error:
            return project_settings(str(error), 400)
        return redirect("/settings", code=303)

    def reset_project():
        if not project_root:
            return project_settings("Project settings are not enabled for this website.", 404)
        if request.form.get("confirmation") != "RESET PROJECT":
            return project_settings("Type RESET PROJECT exactly to confirm deletion.", 400)
        from .build import project_library
        with discovery_lock:
            if pdf_running():
                return project_settings("Wait for PDF processing to finish before resetting.", 409)
            if metadata_running():
                return project_settings("Wait for the metadata catalog update to finish before resetting.", 409)
            if discovery_state["thread"] and discovery_state["thread"].is_alive():
                return project_settings("Wait for citation discovery to finish before resetting the project.", 409)
            try:
                project_library.reset(project_root)
            except ValueError as error:
                return project_settings(str(error), 400)
        if store:
            store.clear_cache()
        return redirect("/settings", code=303)

    def soft_reset_project():
        if not project_root:
            return project_settings("Project settings are not enabled for this website.", 404)
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return project_settings("Settings form expired; reload the page.", 403)
        if request.form.get("confirmation") != "SOFT RESET":
            return project_settings("Type SOFT RESET exactly to confirm; no material will be deleted.", 400)
        from .build import project_preservation
        with discovery_lock:
            require_idle_project()
            try:
                project_preservation.soft_reset(project_root)
            except (OSError, ValueError) as error:
                diagnostic("web_soft_reset_rejected", exception_type=type(error).__name__)
                return project_settings(str(error), 400)
        if store:
            store.clear_cache()
        return redirect("/settings", code=303)

    def find_project_pdf():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            if current_store:
                return Response("This form expired. Reload the paper and try again.", status=403)
            return discovery_page("This form expired. Reload Manage library and try again.", 403)
        from .build import project_library
        import httpx
        with discovery_lock:
            require_idle_project()
            doi = request.form.get("doi", "")
            revision = request.form.get("project_revision", "")
            if current_store:
                try:
                    identity = collections.publication(doi)
                    if not identity.startswith("doi:"):
                        raise ValueError("Select a paper with a DOI")
                    doi = identity.removeprefix("doi:")
                    paper = project_library.current_library_paper(
                        project_root, current_store, doi, request.form.get("title"), revision)
                except ValueError as error:
                    diagnostic("web_find_pdf_rejected", exception_type=type(error).__name__)
                    return Response(str(error), status=400, mimetype="text/plain")
            else:
                paper = project_library.library_paper(project_root, doi, request.form.get("title"))
            return_to = request.form.get("return_to")
            if return_to not in {"/library", "/library/paper"}:
                return_to = "/discovery"
            job = {"status": "running", "title": paper["title"], "doi": doi, "return_to": return_to,
                   "message": "Checking local PDFs before looking for an explicitly licensed open-access copy"}
            job_root = current_store or project_root
            collections.atomic_json(job_root, "pdf-job.json", job)

            def work():
                try:
                    options = ({"current_store": current_store, "membership_revision": revision}
                               if current_store else {})
                    result = project_library.find_pdf(project_root, doi, pdf_data_root,
                                                      title=paper["title"], **options)
                    job.update(status="complete", result=result)
                except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError,
                        releases.ReleaseError, literature.DiscoveryError) as error:
                    diagnostic("web_find_pdf_failed", exception_type=type(error).__name__)
                    job.update(status="failed", message=str(error))
                collections.atomic_json(job_root, "pdf-job.json", job)

            thread = threading.Thread(target=work, daemon=True)
            pdf_state["thread"] = thread
            thread.start()
        return redirect("/settings/pdf-progress", code=303)

    def pdf_progress():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        job_root = current_store or project_root
        path = job_root / "pdf-job.json"
        if not path.exists():
            return redirect("/library" if current_store else "/discovery")
        job = releases.read_json(releases.safe_file(job_root, path.name).read_bytes())
        body = f'<h3>{escape(job["title"])}</h3>'
        running = job["status"] == "running" and pdf_running()
        if running:
            body += ('<p role="status">Checking the local PDF data folder first, then looking for an explicitly licensed PDF online. '
                     'Online lookup uses OpenAlex and the hosting site; no access controls are bypassed.</p>'
                     '<progress aria-label="Finding PDF"></progress>')
        elif job["status"] == "complete":
            result = job["result"]
            if result["status"] in {"downloaded", "local_found"}:
                if result["status"] == "local_found":
                    body += (f'<p>Found local PDF <code>{escape(result["filename"])}</code>. No online lookup or download was needed.</p>'
                             f'<p>Suggested match: {escape(result["match_basis"])}; not independent identity verification.</p>')
                else:
                    body += (f'<p>Downloaded <code>{escape(result["filename"])}</code> to the PDF data folder.</p>'
                         f'<p>Acquired from: {metadata_value(result["final_url"])}. '
                         f'License: {escape(result["acquisition"]["license"])}.</p>')
                body += ('<p>Not attached or extracted. Inspect the PDF locally, then select it '
                         'and confirm its identity and private-use permission.</p>')
                body += pdf_controls(result["doi"], job["title"], prefix="found",
                                     pdfs=available_project_pdfs(), return_to=job.get("return_to", "/discovery"),
                                     selected=result["filename"])
            else:
                body += ('<p>No PDF was downloaded. This does not mean no accessible copy exists.</p>'
                         f'<p>Result: {escape(result["status"])}. You can supply an authorized copy yourself.</p>')
                for attempt in result["attempts"]:
                    body += f'<p>{metadata_value(attempt["url"])}: {escape(attempt["error"])}</p>'
            for attempt in result.get("local_attempts", result.get("attempts", []) if result["status"] == "local_found" else []):
                body += f'<p role="alert">Local PDF {escape(attempt["filename"])}: {escape(attempt["error"])}</p>'
        else:
            message = (job["message"] if job["status"] == "failed"
                       else "PDF search was interrupted; retry from "
                            + ("the paper page." if current_store else "Manage library."))
            body += f'<p role="alert">{escape(message)}</p>'
        if not current_store:
            body += '<p><a href="/discovery#core-papers">Return to Manage library</a></p>'
        body += '<p><a href="/library">Return to Library</a></p>'
        if job.get("return_to") == "/library/paper":
            body += f'<p><a href="{escape(paper_url(collections.publication(job["doi"])), quote=True)}">Return to paper</a></p>'
        response = page("Find PDF", body)
        response.headers["Cache-Control"] = "no-store"
        if running:
            response.headers["Refresh"] = "2"
        return response

    def attach_project_pdf():
        if not project_root:
            return project_settings("Project settings are not enabled for this website.", 404)
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            if current_store:
                return Response("This form expired. Reload the paper and try again.", status=403)
            return discovery_page("This form expired. Reload Manage library and try again.", 403)
        from .build import project_library
        try:
            if request.form.get("confirm_identity") != "yes":
                raise ValueError("Confirm that the PDF matches the selected title and DOI and private use is authorized.")
            selected = available_project_pdfs().get(request.form.get("pdf", ""))
            if selected is None:
                raise ValueError("Select an available PDF from the PDF data folder.")
            with discovery_lock:
                require_idle_project()
                project_library.attach(project_root, request.form.get("doi", ""), selected,
                                       identity_confirmed=True, license=request.form.get("license"),
                                       title=request.form.get("title"), extract=request.form.get("skip_extraction") != "yes",
                                       current_store=current_store,
                                       membership_revision=request.form.get("project_revision"),
                                       markdown_repository=(experimental_markdown_repository
                                           if current_store and project_current_store.project_view(current_store)[0]
                                           .get("git_markdown_tracking", False) else None))
        except ValueError as error:
            if current_store:
                if (current_store / "markdown-transaction.json").exists():
                    return error_response("Git Markdown refresh was interrupted. Stop this editor and run "
                                          "recover-current-markdown with the original repository; the paper may "
                                          "already have been attached.", "markdown_recovery_required", 503)
                return Response(str(error), status=400, mimetype="text/plain")
            return discovery_page(str(error), 400)
        if not current_store:
            store.clear_cache()
        if request.form.get("return_to") == "/library/paper":
            return redirect(paper_url(collections.publication(request.form["doi"])), code=303)
        return redirect("/library" if request.form.get("return_to") == "/library" else "/discovery", code=303)

    def sources():
        if set(request.args) - {"offset", "paper", "collection", "snapshot_id"}:
            raise ValueError("Unknown query parameter")
        current = snapshot(request)
        args = {"limit": 20, "offset": int(request.args.get("offset", "0"))}
        paper = request.args.get("paper", "")
        cid = request.args.get("collection", "")
        if paper:
            args["paper"] = paper
        if store:
            args["snapshot_id"] = current.release_id
            if cid:
                if current_store and cid in current.snapshots and collections.is_catalog(current.snapshots[cid]):
                    raise releases.AccessDeniedError("Choose an evidence collection, not a metadata catalog")
                args["collections"] = [cid]
        elif cid:
            raise ValueError("Collection selection requires a registry")
        result = current.call("list_sources", args)
        visible = current.call("list_collections", {})["result"]["items"]
        if current_store:
            visible = [item for item in visible if item["kind"] != "catalog"]
        options = '<option value="">Default collections</option>' + "".join(
            f'<option value="{escape(item["id"], quote=True)}"'
            f'{" selected" if item["id"] == cid else ""}>{escape(item["title"])}</option>'
            for item in visible)
        form = ('<form method="get" class="filters"><label>DOI / publication ID '
                f'<input name="paper" value="{escape(paper, quote=True)}"></label> '
                + (f'<label>Collection <select name="collection">{options}</select></label> '
                   if store and len(visible) > 1 else "")
                + '<button type="submit">Filter</button></form>')
        collection_note = (f"<p>Showing AI evidence from <strong>{escape(visible[0]['title'])}</strong>.</p>"
                           if store and len(visible) == 1 else "")
        entries = []
        acquired_links = successful_supplement_links(data_root)
        downloads = downloaded_pdf_metadata(pdf_data_root) if project_root else {}
        metadata_snapshots = []
        if project_root:
            from .build import project_library
            local_metadata = project_library.current_metadata(current_store) if current_store else None
            ids = project_library.metadata_collections(project_root) if not local_metadata else []
            if local_metadata:
                metadata_snapshots = [local_metadata[1]]
            elif ids:
                metadata_store = collections.CollectionStore(
                    project_root / "registry" if current_store else registry,
                    allowed_profiles=profiles, allowed_collections=["core", *ids], defaults=["core"])
                metadata_current = metadata_store.current()
                metadata_snapshots = [metadata_current.snapshots[key] for key in ids]
        refs = result.get("collection_context", {}).get("evidence_refs", [])
        missing_titles = {source["publication_id"] for source in result["result"]["items"]
                          if not source["bibliography"]["title"]}
        catalog_titles = publication_titles(current, missing_titles)
        for index, source in enumerate(result["result"]["items"]):
            bib = source["bibliography"]
            title = bib["title"] or catalog_titles.get(source["publication_id"])
            details = {
                "Publication": source["publication_id"], "Year": bib["year"],
                "Source ID": source["source_id"], "Format": source["format"],
                "SHA-256": source["source_sha256"], "Citation/source URL": source["source_url"],
                "Acquired from": bib["acquired_from"], "Acquisition method": bib["acquisition_method"],
                "Acquired at": bib["acquired_at"], "Provenance": source["provenance"],
                "Used in": ", ".join(source["used_in"]) or "No evidence references",
            }
            download = downloads.get((collections.publication(source["doi"]), source["source_sha256"]))
            if download and not bib["acquired_from"]:
                details["Acquired from"] = download["final_url"] or download["source_url"]
                details["Acquisition method"] = "Downloaded PDF, then attached locally (SHA-256 and DOI matched)"
                details["Acquired at"] = download["retrieved_at"]
                details["Download provenance"] = ("Saved local download record; published evidence unchanged"
                                                  if current_store else
                                                  "Saved local download record; retained evidence snapshot unchanged")
                if download.get("version_note"):
                    details["PDF version note"] = download["version_note"]
                if download.get("license"):
                    details["Download rights note"] = download["license"]
                if not bib["year"] and download.get("year"):
                    details["Year"] = download["year"]
                    details["Year metadata source"] = "DOI-matched PDF lookup metadata"
            if not bib["year"]:
                for metadata in metadata_snapshots:
                    try:
                        record = metadata.get(catalog.alias("doi", source["doi"].removeprefix("doi:")))
                    except retrieval.NotFoundError:
                        continue
                    if record["publication_date"]:
                        details["Year"] = record["publication_date"][:4]
                        details["Year metadata source"] = "DOI-matched publication catalog; not inferred from DOI or download date"
                        break
            acquired_url = acquired_links.get((collections.publication(source["doi"]), source["source_sha256"]))
            if acquired_url:
                details["Successful acquisition URL (matching source checksum)"] = acquired_url
            if refs:
                details["Collection"] = refs[index]["collection_id"]
                details["Evidence release"] = refs[index]["release_id"]
            if not bib["title"] and title:
                details["Display title from"] = "Identifier-matched metadata catalog; evidence source record unchanged"
            document = source["source_id"].rsplit(":", 1)[-1]
            if document == "main":
                document_label = "Main paper"
            elif document.startswith("supplement-") and document.removeprefix("supplement-").isdigit():
                document_label = "Supplement " + str(int(document.removeprefix("supplement-")))
            else:
                document_label = "PDF" if source["format"] == "pdf" else "Source document"
            details["Document"] = document_label
            fields = "".join(f"<dt>{escape(key)}</dt><dd>{metadata_value(value)}</dd>"
                             for key, value in details.items())
            entries.append(
                '<article class="source-entry"><details>'
                f"<summary>{escape(title or source['doi'])} &mdash; {escape(document_label)}</summary>"
                f"<dl>{fields}</dl>"
                + (f'<p><a href="{escape(acquired_url, quote=True)}" rel="noreferrer">Open successfully acquired document</a>'
                   " — Worked at acquisition; publisher access may change.</p>" if acquired_url else "")
                + "</details></article>")
            if project_root and refs and refs[index]["collection_id"] == "core":
                entries[-1] += (f'<p><a href="{escape(paper_url(collections.publication(source["doi"])), quote=True)}">'
                                'View and correct extracted data</a></p>')
            member_cid = refs[index]["collection_id"] if store else ""
            evidence = current.snapshots[member_cid] if store else current
            units = sorted(evidence.source_units(source["source_id"]), key=quality_order)
            if units and evidence.profile != "curated":
                pin = {"snapshot_id": current.release_id} if store else {"release_id": current.release_id}
                reader_link = f'<p><a href="{escape(reader_url(pin, member_cid, units[0]), quote=True)}">Read retained text</a></p>'
                if source["format"] == "pdf":
                    reader_link += (f'<p><a href="{escape(document_reader_url(pin, member_cid, source["source_id"]), quote=True)}">'
                                    'Read whole document</a></p>')
                entries[-1] = entries[-1].replace("</details></article>", reader_link + "</details></article>")
        def link(offset, label):
            params = {"offset": offset, "paper": paper}
            if store:
                params.update(snapshot_id=current.release_id, collection=cid)
            return f'<a href="/sources?{escape(urlencode(params), quote=True)}">{label}</a>'
        navigation = []
        if args["offset"]:
            navigation.append(link(max(0, args["offset"] - 20), "Previous"))
        continuation = result["result"]["next_offset"]
        if continuation is not None:
            navigation.append(link(continuation, "Next"))
        return page("Sources available to AI", help_note("Sources available to AI", "<p>Exact source versions in the selected published evidence "
                    'collections, not the full discovered bibliography. <a href="/search">Search evidence</a> '
                    "or use Read retained text on a document below. This page is an inventory, not a chat. "
                    "Availability does not mean scientific review.</p><p>Citation links are not necessarily download origins. "
                    "Unknown acquisition details are not inferred. Original files and extracted text "
                    "are not displayed on this inventory page. Authorized extracted text is available through "
                    "the local JSON API or MCP; original files are not served. This is corpus inventory, "
                    "not the sources used in a particular answer.</p>"
                    ) + collection_note + form
                    + ("".join(entries) or "<p>No matching sources.</p>")
                    + '<nav class="pager">' + "".join(navigation) + "</nav>")

    def stylesheet():
        return Response(STYLESHEET, mimetype="text/css")

    def paper_url(identity):
        return "/library/paper?" + urlencode({"id": identity})

    def indexed_paper(identity, *, include_metadata=False):
        from .build import project_index
        return project_index.paper_detail(project_root, identity, include_metadata=include_metadata,
                                          current_store=current_store)

    def editor_state():
        if not hasattr(g, "current_editor_state"):
            g.current_editor_state = project_current_store.read_editor_state(current_store)
        return g.current_editor_state

    def paper_revision(source_id):
        return editor_state()[1][source_id]

    def current_paper_edit(action, **arguments):
        if project_current_store.project_view(current_store)[0].get("git_markdown_tracking", False):
            return project_current_store.edit_with_git_markdown(
                current_store, experimental_markdown_repository, action=action, **arguments)
        operation = {"save": project_current_store.save_draft, "publish": project_current_store.publish,
                     "unpublish": project_current_store.unpublish}[action]
        return operation(current_store, **arguments)

    def paper_information(paper):
        records = paper["records"]
        authors = next((record["authors"] for record in records if record.get("authors")), [])
        body = ('<section id="paper-information"><h3>Paper information</h3><dl>'
                f'<dt>Title</dt><dd>{escape(paper["title"] or "[Unresolved title]")}</dd>'
                f'<dt>DOI</dt><dd>'
                + (f'<a href="https://doi.org/{escape(quote(paper["doi"], safe="/"), quote=True)}">{escape(paper["doi"])}</a>'
                   if paper["doi"] else 'Unresolved; provider identity: ' + escape(paper["id"]))
                + '</dd><dt>Authors</dt><dd>'
                + (escape("; ".join(authors)) if authors else "Not recorded")
                + '</dd>'
                + "".join(f'<dt>{label}</dt><dd>{escape(paper[field]) if paper[field] else "Not recorded"}</dd>'
                          for field, label in (("year", "Publication year"), ("journal", "Journal"),
                                               ("library_groups", "Library groups"), ("status", "Retrieval status")))
                + '</dl><details><summary>Provider metadata and source links</summary>'
                + (metadata_value(records) if records else '<p>No saved provider metadata for this paper.</p>')
                + '</details></section>')
        return body

    def paper_tabs(paper, body, *, selected=None):
        _, source = paper_source(paper)
        published = paper_snapshot(editorial=False) if source else None
        is_published = published is not None and any(
            item["id"] == source["id"] for item in published.snapshots["core"]._bundle["sources"])
        selected = selected or request.args.get("tab", "content")
        navigation = '<nav class="paper-tabs" aria-label="Paper views">'
        for key, label in (("content", "Clear text"), ("references", "References"),
                           ("citing", "Citing papers"), ("pdf", "PDF"), ("technical", "Technical information"),
                           ("publication", "Published" if is_published else "Publish"), ("rag", "RAG/MCP")):
            url = paper_url(paper["id"]) + "&tab=" + key
            navigation += (f'<a href="{escape(url, quote=True)}"'
                           + (' aria-current="page"' if key == selected else '') + f'>{label}</a>')
        return navigation + '</nav>' + body

    @lru_cache(maxsize=2)
    def paper_registry(path):
        return collections.CollectionStore(path, allowed_profiles=["private_context"],
                                           allowed_collections=["core"], defaults=["core"])

    def paper_snapshot(*, editorial):
        if current_store:
            key = "paper_editorial_snapshot" if editorial else "paper_published_snapshot"
            if not hasattr(g, key):
                state = editor_state()[0]
                selected = state["editorial" if editorial else "published"]
                result = (SimpleNamespace(snapshots={"core": SimpleNamespace(_bundle=selected["bundle"])})
                          if selected is not None else None)
                setattr(g, key, result)
            return getattr(g, key)
        path = project_root / ("editorial" if editorial and (project_root / "editorial/active.json").is_file()
                               else "registry")
        key = "paper_editorial_snapshot" if editorial else "paper_published_snapshot"
        if not hasattr(g, key):
            setattr(g, key, paper_registry(path).current() if (path / "active.json").is_file() else None)
        return getattr(g, key)

    def paper_source(paper):
        current = paper_snapshot(editorial=True)
        if current is None:
            return None, None
        source = next((source for source in current.snapshots["core"]._bundle["sources"]
                       if collections.publication(source["doi"]) == paper["id"]), None)
        return current, source

    def paper_publication(paper):
        from .build import project_text
        _, source = paper_source(paper)
        if current_store and source:
            state = editor_state()[0]
            published = state["published"]["bundle"]
            if not any(item["id"] == source["id"] for item in published["sources"]):
                return None
            identity = project_text.content_identity(published, source["id"])
            event = (state["audit"].get(source["id"]) or {}).get("publication")
            if event and (event.get("after") or {}).get("content_identity") != identity:
                event = None
            return {"snapshot": paper_revision(source["id"]), "content_identity": identity, "event": event}
        return project_text.publication(project_root, source["id"],
                                        current=paper_snapshot(editorial=False)) if source else None

    def paper_publication_tools(paper, *, error=None):
        from .build import project_text
        current, source = paper_source(paper)
        publication = paper_publication(paper)
        state = "draft"
        body = f'<p role="alert">{escape(error)}</p>' if error else ""
        if source is None:
            return body + '<p>Attach a PDF and prepare clear text before publishing this paper for AI retrieval.</p>'
        if publication:
            body += '<h3>Published</h3><p>This paper is available in the active RAG/MCP retrieval snapshot.</p>'
            event = publication["event"]
            if event:
                body += ('<dl><dt>Published by</dt><dd>' + escape(event["reviewer"])
                         + '</dd><dt>Published at (UTC)</dt><dd>' + escape(event["at"])
                         + '</dd><dt>Publication reason</dt><dd>' + escape(event["reason"]) + '</dd></dl>')
            else:
                body += '<p>No matching publication audit is available for this retained version; publisher and date are unknown.</p>'
            active_url = paper_url(paper["id"]) + "&tab=rag"
            body += f'<p><a href="{escape(active_url, quote=True)}">Open RAG/MCP</a>.</p>'
            published = paper_snapshot(editorial=False)
            state = project_text.publication_state(
                current.snapshots["core"]._bundle, published.snapshots["core"]._bundle, source["id"])
            if state == "draft_revision":
                body += '<p>A newer unpublished draft exists. AI still uses the previously published version.</p>'
        if not publication or state == "draft_revision":
            body += ('<h3>Publish clear text</h3>'
                     '<p>Check the clear text, tables and omissions against the original PDF before publishing. '
                     'Publication activates the checked version for RAG/MCP; it is not scientific validation.</p>'
                     + '<form method="post" action="/library/paper/publication">'
                     f'<input type="hidden" name="token" value="{provide_token}">'
                     f'<input type="hidden" name="id" value="{escape(paper["id"], quote=True)}">'
                     f'<input type="hidden" name="snapshot_id" value="{paper_revision(source["id"]) if current_store else current.release_id}">'
                     '<input type="hidden" name="action" value="publish">'
                     '<label>Your name<input name="reviewer" required maxlength="200"></label>'
                     '<label>Publication reason<input name="reason" required maxlength="2000"></label>'
                     '<label><input type="checkbox" name="checked" value="yes" required>'
                     ' I checked this clear text against the source and approve it for retrieval.</label>'
                     '<button>Publish clear text for retrieval</button></form>')
        if publication:
            body += ('<h3>Unpublish</h3>'
                     '<p>Remove this paper from active AI retrieval, keeping its PDF and clear-text draft. '
                     + ('Old pinned current-state requests will be unavailable; start a new retrieval session.</p>'
                        if current_store else
                        'History is retained. '
                        'Retained old snapshot links and content already '
                        'retrieved by AI clients remain available; restart MCP clients/servers using cached snapshots '
                        'and start a new retrieval session to use the updated snapshot.</p>')
                     + '<form method="post" action="/library/paper/publication">'
                     f'<input type="hidden" name="token" value="{provide_token}">'
                     f'<input type="hidden" name="id" value="{escape(paper["id"], quote=True)}">'
                     f'<input type="hidden" name="snapshot_id" value="{publication["snapshot"]}">'
                     '<input type="hidden" name="action" value="unpublish">'
                     '<label>Your name<input name="reviewer" required maxlength="200"></label>'
                     '<label>Unpublication reason<input name="reason" required maxlength="2000"></label>'
                     '<label><input type="checkbox" name="checked" value="yes" required>'
                     ' Remove this paper from active AI retrieval.</label>'
                     '<button class="danger">Unpublish</button></form>')
        return body

    def paper_publication_action():
        if not project_root:
            raise ValueError("Publication requires a private project library")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Publication form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_index, project_text
        paper = indexed_paper(request.form.get("id", ""))
        try:
            with discovery_lock:
                require_idle_project()
                _, source = paper_source(paper)
                if source is None:
                    raise ValueError("Attach and prepare clear text before publication")
                action = request.form.get("action")
                if action not in {"publish", "unpublish"}:
                    raise ValueError("Unknown publication action")
                if current_store:
                    current_paper_edit(action, revision=request.form.get("snapshot_id", ""), source_id=source["id"],
                                       reviewer=request.form.get("reviewer", ""), reason=request.form.get("reason", ""),
                                       checked=request.form.get("checked") == "yes")
                else:
                    operation = project_text.publish if action == "publish" else project_text.unpublish
                    operation(project_root, snapshot_id=request.form.get("snapshot_id", ""), source_id=source["id"],
                              reviewer=request.form.get("reviewer", ""), reason=request.form.get("reason", ""),
                              checked=request.form.get("checked") == "yes")
        except (ValueError, ValidationError) as error:
            diagnostic("web_publication_rejected", exception_type=type(error).__name__)
            if current_store and (current_store / "markdown-transaction.json").exists():
                raise ValueError("Interrupted Git Markdown update") from error
            body = paper_publication_tools(paper, error=str(error))
            response = page(paper["title"] or "Paper", paper_tabs(paper, body, selected="publication"))
            response.status_code = 400
            return response
        if not current_store:
            store.clear_cache()
        return redirect(paper_url(paper["id"]) + "&tab=publication", code=303)

    def paper_rag(paper, *, form=None, hits=None, check_results=None, notice=None, error=None):
        from . import passage_context
        from .build import project_chunks
        publication = paper_publication(paper)
        body = f'<p role="alert">{escape(error)}</p>' if error else ""
        if notice:
            body += f'<p role="status">{escape(notice)}</p>'
        if not publication:
            return body + '<p>Publish the clear text before configuring RAG/MCP retrieval.</p>'
        _, source = paper_source(paper)
        if current_store:
            snapshot = project_current_store._published_snapshot({"published": editor_state()[0]["published"]})
        else:
            snapshot = paper_snapshot(editorial=False).snapshots["core"]
        units = snapshot.document_units(source["id"])
        document_citations = units[0]["citation"]["locator"]["kind"] == "pdf_document"
        if current_store:
            rag = editor_state()[0]["rag"].get(source["id"]) or {"draft": None, "checks": []}
            draft, checks = rag["draft"], rag["checks"]
            pending = project_chunks.review_current_terms(draft, publication["content_identity"])
        else:
            draft = project_chunks.load_draft(project_root, source["id"])
            checks = project_chunks.load_checks(project_root, source["id"])
            pending = project_chunks.review_current_terms(draft, publication["content_identity"])
        stale = draft is not None and draft["content_identity"] != publication["content_identity"]
        active = {unit["id"]: snapshot.chunk_plans[unit["id"]]
                  for unit in units if unit["id"] in snapshot.chunk_plans}
        anchor = units[0]["id"]
        document_plan = active.get(anchor)
        live_status = ("Search and MCP use custom chunks with paper, section and figure/table citations."
                       if document_citations and isinstance(document_plan, dict) else
                       "Search and MCP use the complete document with paper-level citations."
                       if document_citations else
                       "Search and MCP use custom chunks. Citations still point to PDF pages."
                       if isinstance(document_plan, dict) else
                       "Search and MCP use older chunks that cannot cross PDF pages." if active else
                       "Retrieval by PDF page. Search and MCP use whole PDF pages.")
        body += f'<h3>Live retrieval</h3><p>{live_status}</p>'
        if not active and (publication["event"] or {}).get("chunks_stale"):
            body += '<p>Previous active chunks are stale because the publication changed.</p>'
        if stale:
            body += ('<p>The saved draft is stale because the published text changed. Review the current block numbers '
                     'before reusing old ranges or labels.</p>')
        elif draft is not None and draft["plans"] != active:
            body += '<p>You have a saved draft that is not live.</p>'
        if hits:
            next_step = "Check that the top results contain the evidence you expected before applying the changes."
        elif hits is not None:
            next_step = "No matches for this preview. Try a shorter query or a term used in the paper."
        elif stale or pending:
            next_step = "Review the ranges for this publication and any extra search terms, then run your search checks."
        elif draft is not None and draft["plans"] != active:
            next_step = "Test your saved draft before applying it to live search."
        elif isinstance(document_plan, dict) or (draft is not None and draft["plans"] == active):
            next_step = "No action needed if live retrieval works for you. Preview a query to check it or test an edit."
        else:
            next_step = "Start with the suggested ranges, then test a query before applying them."
        body += f'<p><strong>Next step:</strong> {next_step}</p>'
        title = next((item.get("bibliography") or {}).get("title") for item in snapshot._bundle["sources"]
                     if item["id"] == source["id"])
        body += f'<p>{escape(title or paper["title"] or source["doi"])} · DOI {escape(source["doi"])}</p>'

        def display(text, citation, metadata):
            context = [
                metadata.get("paper_title"),
                "DOI " + citation["doi"],
                passage_location(citation, metadata),
            ]
            if metadata["section_paths"]:
                context.append("Sections: " + "; ".join(" / ".join(path) for path in metadata["section_paths"]))
            if label := metadata.get("editorial_label"):
                context.append("Extra search terms: " + label)
            if metadata["elements"]:
                context.append("; ".join(element["label"] + (
                    " (added description)" if element["role"] == "description" else "")
                    for element in metadata["elements"]))
            if bounds := metadata.get("block_range"):
                label = "Document block" if metadata.get("block_scope") == "document" else "Page block"
                context.append(f'{label}s {bounds["first"]}–{bounds["last"]}' if bounds["first"] != bounds["last"]
                               else f'{label} {bounds["first"]}')
            estimate = (len(text) + 3) // 4
            return ('<p class="meta">' + " · ".join(escape(item) for item in context if item)
                    + f'</p><p class="meta">~{estimate} tokens (character-based estimate)</p>'
                    + '<div class="paper-clear-text markdown">' + clear_text_html(text) + '</div>')

        def display_parts(text, parts):
            header = next((text[p["start"]:p["end"]] for p in parts if p["kind"] == "table_header"), "")
            notes = next((text[p["start"]:p["end"]] for p in parts if p["kind"] == "table_notes"), "")
            intro = next((text[p["start"]:p["end"]] for p in parts if p["kind"] == "figure_intro"), "")
            result = ""
            for part in parts:
                excerpt = text[part["start"]:part["end"]]
                if part["kind"] == "table_row":
                    excerpt = header + "\n" + excerpt + "\n\n" + notes
                elif part["kind"] == "figure_panel":
                    excerpt = intro + excerpt
                elif part["kind"] != "reference":
                    continue
                result += (f'<details><summary>{escape(part["label"])}</summary>'
                           '<div class="paper-clear-text markdown">' + clear_text_html(excerpt) + '</div></details>')
            return result

        def display_preview():
            result = ('<h3>Draft search preview</h3><p>Uses the same lexical search and source context as MCP, '
                      'filtered to this paper.</p>')
            if not hits:
                return result + '<p>No matching units.</p>'
            for rank, (hit, context, full_text) in enumerate(hits, 1):
                if exact := hit.get("exact_evidence"):
                    result += (f'<h4>{rank}. {escape(exact["label"])}</h4>'
                               + display(exact["text"], hit["citation"], hit["passage_context"])
                               + '<details><summary>Read surrounding context</summary>')
                location = escape(passage_location(hit["citation"], hit["passage_context"]))
                heading = location if exact else f"{rank}. {location}"
                result += (f'<h4>{heading}</h4>'
                           f'<p>{escape(hit["snippet"])}</p>'
                           + display(context["text"], context["citation"], context["passage_context"]))
                if context["truncated"]:
                    result += ('<p>MCP returns this excerpt first. Follow its next_offset to read the rest.</p>'
                               '<details><summary>Read full draft chunk</summary>'
                               '<div class="paper-clear-text markdown">' + clear_text_html(full_text) + '</div></details>')
                result += display_parts(full_text, context.get("reading_parts", []))
                if exact:
                    result += '</details>'
            return result

        body += ('<h3>1. Review searchable passages</h3><p>A passage is a piece of this paper that search can return. '
                 'Keep evidence that belongs together, such as a table and its notes, in the same passage. '
                 + ('Citations identify the paper and its marked sections, tables and figures.</p>'
                    if document_citations else 'A passage can cross PDF pages without changing its citations.</p>')
                 + '<script src="/rag-editor.js" defer></script>'
                 '<form id="rag-editor" method="post" action="/library/paper/rag">'
                 f'<input type="hidden" name="token" value="{provide_token}">'
                 f'<input type="hidden" name="id" value="{escape(paper["id"], quote=True)}">'
                 f'<input type="hidden" name="snapshot_id" value="{publication["snapshot"]}">')
        saved_plans = draft["plans"] if draft is not None and not stale else active
        saved = saved_plans.get(anchor)
        block_version = (int(form["block_version"]) if form.get("block_version") in ("1", "2", "3") else 1) if form is not None else (
            saved.get("block_version", 1) if isinstance(saved, dict) else
            2 if any("\r\n" in unit["text"] for unit in units) else 1)
        blocks = passage_context.document_blocks(units, title=title, block_version=block_version)
        if form is None and not isinstance(saved, dict):
            reference_blocks = passage_context.document_blocks(units, title=title, block_version=3)
            if [(unit["id"], start, end) for unit, start, end, _ in reference_blocks] != [
                    (unit["id"], start, end) for unit, start, end, _ in blocks]:
                block_version, blocks = 3, reference_blocks
        suggestions = project_chunks.suggestions(blocks)
        suggested_value = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in suggestions)
        carried = {}
        if form is not None:
            value = form.get("ranges", "")
            labels = form.get("labels", "")
        else:
            labels = ""
            if isinstance(saved, dict):
                plan = saved["ranges"]
                labels = "\n".join(f"{key}: {label}" for key, label in
                                   sorted(saved.get("labels", {}).items(), key=lambda item: int(item[0])))
            elif draft is not None and not stale and not saved_plans:
                plan = []
            else:
                plan = suggestions
                if saved_plans:
                    body += '<p>Legacy page ranges are not translated automatically. Review the new suggestions.</p>'
                if not plan:
                    body += ('<p>No valid automatic ranges fit the chunk limits. '
                             + ('Whole-document retrieval remains available.</p>' if document_citations else
                                'Page retrieval remains available.</p>'))
                carried, pending = project_chunks.suggest_terms(blocks, plan, pending)
                labels = "\n".join(f"{key}: {label}" for key, label in carried.items())
            value = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in plan)
        body += (f'<input type="hidden" name="block_version" value="{block_version}">'
                 f'<div id="rag-passages" data-suggested="{suggested_value}" hidden></div>'
                 '<p id="rag-edit-status" role="status"></p>'
                 '<details id="rag-advanced" open><summary>Advanced: edit numbered ranges</summary>'
                 '<p>A block is one numbered piece of the published text. '
                 'For example, <code>1-3, 4-5</code> makes two passages. '
                 'Repeat a block for overlap (<code>1-3, 3-5</code>). '
                 + ('Cover the whole paper, or clear both fields to use the whole document instead.</p>'
                    if document_citations else 'Cover the whole paper, or clear both fields to use PDF pages instead.</p>')
                 + f'<label>Document block ranges<textarea name="ranges" rows="3" maxlength="36000">'
                 f'{escape(value)}</textarea></label>'
                 '<label>Extra search terms by first block (optional)<textarea name="labels" rows="3">'
                 f'{escape(labels)}</textarea></label>'
                 '<p>Use one <code>first block: extra terms</code> per line.</p></details>')
        if carried:
            body += '<p>Extra search terms from matching passages were suggested in this draft. Review them before applying.</p>'
        if pending:
            body += ('<details open><summary>Extra search terms: Needs review</summary>'
                     '<p>These terms are still saved. Attach them to a passage to use them in search. '
                     'They do not affect live search unless attached to a live passage.</p><ul>')
            for entry in pending:
                body += f'<li data-rag-unassigned="{escape(entry["terms"], quote=True)}"><strong>{escape(entry["terms"])}</strong>'
                if entry.get("excerpt"):
                    location = f'PDF page {entry["page"]}' if entry.get("page") else "document"
                    body += f' <span>Previous {location}: {escape(entry["excerpt"])}</span>'
                body += '</li>'
            body += '</ul></details>'
        query = form.get("query", "") if form is not None else ""
        body += ('<h3>2. Test a search</h3><label>Test query (required for preview only)'
                 f'<input name="query" type="search" value="{escape(query, quote=True)}" maxlength="500"></label>'
                 '<p>Try a distinctive term from this paper or a request like <code>What does Figure 1 show?</code>. '
                 'Preview does not change live search.</p>'
                 '<button name="action" value="preview">Preview draft search</button> ')
        results_by_id = {result["id"]: result for result in check_results or []}
        def rank_text(result, mode):
            if result is None:
                return "Not run"
            if not result["expected_present"]:
                return "Review expected excerpt"
            rank = result[mode]
            return f"Rank {rank}" if rank else "Not in top 5"

        body += (f'<details{(" open" if hits is not None or check_results is not None or notice or error else "")}>'
                 f'<summary>Search checks ({len(checks)})</summary>'
                 + ('<p>Save the test query above with a short, exact quote from the published document. '
                    if document_citations else
                    '<p>Save the test query above with a short, exact quote from the published text and its PDF page. ')
                 + 'Checks compare the first five results for live search and the draft currently in this form.</p>'
                 + ('' if document_citations else '<label>Expected PDF page'
                    f'<input name="expected_page" inputmode="numeric" maxlength="7" value="{escape(form.get("expected_page", "") if form and not notice else "", quote=True)}"></label>')
                 + '<label>Expected excerpt'
                 f'<textarea name="expected_excerpt" rows="2" maxlength="500">{escape(form.get("expected_excerpt", "") if form and not notice else "")}</textarea></label>'
                 '<button name="action" value="add-check" class="secondary">Save query as a check</button> ')
        if checks:
            body += ('<button name="action" value="run-checks" class="secondary">Run saved checks</button>'
                     '<table><caption>Saved search checks</caption><thead><tr><th scope="col">Query and evidence</th>'
                     '<th scope="col">Live</th><th scope="col">Draft</th><th scope="col">Manage</th>'
                     '</tr></thead><tbody>')
            for check in checks:
                result = results_by_id.get(check["id"])
                check_location = ("Document" if check["page"] is None else
                                  f'Previous PDF page {check["page"]}' if document_citations else
                                  f'PDF page {check["page"]}')
                body += (f'<tr><th scope="row">{escape(check["query"])}<br>'
                         f'{check_location}: {escape(check["excerpt"])}</th>'
                         f'<td>{rank_text(result, "live")}</td><td>{rank_text(result, "draft")}</td>'
                         f'<td><button name="action" value="remove-check:{check["id"]}" class="secondary" '
                         f'aria-label="{escape("Remove check: " + check["query"], quote=True)}">Remove</button></td></tr>')
            body += '</tbody></table>'
        body += ('</details><h3>3. Save or apply</h3><p>Save draft keeps your edits private without changing search. '
                 'Apply to live search updates what search and MCP retrieve without editing the published text.</p>'
                 '<button name="action" value="save">Save draft</button> '
                 '<button name="action" value="activate">Apply to live search</button></form>')
        if hits is not None:
            body += display_preview()
        body += f'<details id="rag-blocks"><summary>Reference: numbered source text ({len(blocks)})</summary>'
        section = None
        details = [block[3] for block in blocks]
        for block, (unit, start, end, (paths, _)) in enumerate(blocks, 1):
            label = " / ".join(paths[-1]) if paths else (title or "No section heading")
            if label != section:
                if section is not None:
                    body += '</details>'
                body += f'<details><summary>{escape(label)} · from block {block}</summary>'
                section = label
            metadata = passage_context.describe(title, details, block, block) | {"block_scope": "document"}
            text = unit["text"][start:end]
            excerpt = " ".join(text.lstrip("# ").split())[:110]
            path = paths[-1][-1] if paths else ""
            body += (f'<section data-rag-block="{block}" data-excerpt="{escape(excerpt, quote=True)}" '
                     f'data-section="{escape(path, quote=True)}">'
                     f'<h4>Block {block}</h4>' + display(text, unit["citation"], metadata) + '</section>')
        if section is not None:
            body += '</details>'
        body += '</details>'
        rows = [row for unit in units for row in snapshot._chunk_records.get(unit["id"], (unit,))]
        body += f'<details><summary>See what live search can return ({len(rows)})</summary>'
        for index, row in enumerate(rows, 1):
            metadata = snapshot.passage_metadata(row)
            location = passage_location(row["citation"], metadata)
            body += (f'<details><summary>{"Passage " + str(index) + " · " if active else ""}{escape(location)}</summary>'
                     + display(row["text"], row["citation"], metadata)
                     + display_parts(row["text"], passage_context.reading_parts(row["text"], metadata))
                     + '</details>')
        return body + '</details>'

    def paper_rag_action():
        if not project_root:
            raise ValueError("Retrieval editing requires a private project library")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Retrieval form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_chunks, project_index
        paper = indexed_paper(request.form.get("id", ""))
        publication = paper_publication(paper)
        status, error, hits, check_results, notice = 200, None, None, None, None
        matches = publication and publication["snapshot"] == request.form.get("snapshot_id")
        try:
            if not matches:
                raise ValueError("Published retrieval changed; reload before working on chunks")
            _, source = paper_source(paper)
            action = request.form.get("action")
            if current_store and action in {"preview", "run-checks"}:
                options = {"source_id": source["id"], "revision": publication["snapshot"], "form": request.form}
                if action == "preview":
                    hits = project_current_store.preview_rag(
                        current_store, query=request.form.get("query", ""), **options)
                else:
                    check_results = project_current_store.check_rag(current_store, **options)
            elif action == "preview":
                query = request.form.get("query", "").strip()
                if not query:
                    raise ValueError("Enter a test query before previewing draft search.")
                snapshot = paper_snapshot(editorial=False).snapshots["core"]
                units = snapshot.document_units(source["id"])
                hits = project_chunks.preview(snapshot, source, units, project_chunks.parse(units, request.form),
                                              query)
            elif action == "run-checks":
                snapshot = paper_snapshot(editorial=False).snapshots["core"]
                units = snapshot.document_units(source["id"])
                check_results = project_chunks.run_checks(
                    snapshot, source, units, project_chunks.parse(units, request.form),
                    project_chunks.load_checks(project_root, source["id"]))
            elif action == "add-check" or (action or "").startswith("remove-check:"):
                with discovery_lock:
                    require_idle_project()
                    form = {**request.form, "check_id": action.removeprefix("remove-check:")}
                    if current_store:
                        project_current_store.update_check(
                            current_store, source_id=source["id"], revision=publication["snapshot"],
                            form=form, remove=action != "add-check")
                    else:
                        project_chunks.update_check(project_root, source_id=source["id"],
                            snapshot_id=publication["snapshot"], form=form, remove=action != "add-check")
                if current_store:
                    for key in ("current_editor_state", "paper_editorial_snapshot", "paper_published_snapshot"):
                        g.pop(key, None)
                notice = "Search check saved." if action == "add-check" else "Search check removed."
            elif action in {"save", "activate"}:
                with discovery_lock:
                    require_idle_project()
                    if current_store:
                        project_current_store.update_rag(
                            current_store, source_id=source["id"], revision=publication["snapshot"],
                            form=request.form, activate=action == "activate")
                    else:
                        project_chunks.update(project_root, source_id=source["id"], snapshot_id=publication["snapshot"],
                                              form=request.form, activate=action == "activate")
                if action == "activate" and not current_store:
                    store.clear_cache()
                return redirect(paper_url(paper["id"]) + "&tab=rag", code=303)
            else:
                raise ValueError("Unknown retrieval action")
        except (ValueError, ValidationError) as exc:
            diagnostic("web_rag_rejected", exception_type=type(exc).__name__)
            error, status = str(exc), 400
        body = paper_rag(paper, form=request.form if matches else None, hits=hits,
                         check_results=check_results, notice=notice, error=error)
        response = page(paper["title"] or "Paper", paper_tabs(paper, body, selected="rag"))
        response.status_code = status
        return response

    def local_paper_pdf(source):
        if source is None or source["format"] != "pdf":
            return None
        filename = source["sha256"] + ".pdf"
        folder = project_root / "papers"
        if not (folder / filename).exists():
            return None
        path = releases.safe_file(folder, filename)
        if catalog.file_digest(path) != source["sha256"]:
            raise releases.ReleaseError("Stored PDF checksum does not match the attached source")
        return path

    def paper_pdf():
        if not project_root or set(request.args) != {"id"}:
            raise ValueError("Select one private project paper")
        from .build import project_index
        paper = indexed_paper(request.args["id"])
        _, source = paper_source(paper)
        path = local_paper_pdf(source)
        if path is None:
            raise retrieval.NotFoundError("No retained PDF for this paper")
        return send_file(path, mimetype="application/pdf", as_attachment=False,
                         download_name="paper.pdf", conditional=True)

    image_lookup_lock = threading.Lock()

    def paper_pdf_image():
        params = set(request.args)
        if not project_root or params not in ({"id", "page"}, {"id", "page", "sha256", "xref"},
                                               {"id", "page", "sha256", "clip"}):
            raise ValueError("Select one private project PDF page")
        from .build import project_index
        import pymupdf
        # Paper detail uses a nonblocking writer lock; serialize simultaneous image lookups.
        with image_lookup_lock:
            paper = indexed_paper(request.args["id"])
        _, source = paper_source(paper)
        path = local_paper_pdf(source)
        if path is None:
            raise retrieval.NotFoundError("No retained PDF for this paper")
        number = int(request.args["page"])
        with pymupdf.open(path) as document:
            if not 1 <= number <= len(document):
                raise ValueError("Invalid PDF page")
            pdf_page = document[number - 1]
            if "clip" in params:
                clip = request.args["clip"]
                if request.args["sha256"] != source["sha256"] or not re.fullmatch(
                        r"[0-9]{1,5}(?:,[0-9]{1,5}){3}", clip):
                    raise ValueError("Invalid PDF crop")
                rect = pymupdf.Rect(*(int(value) for value in clip.split(",")))
                if rect.is_empty or not pdf_page.rect.contains(rect):
                    raise ValueError("PDF crop must be within the page")
                image = pdf_page.get_pixmap(matrix=pymupdf.Matrix(1.5, 1.5), clip=rect, alpha=False)
                return Response(image.tobytes("png"), mimetype="image/png")
            if "xref" in params:
                xref = int(request.args["xref"])
                if request.args["sha256"] != source["sha256"] or xref <= 0 or not any(
                        image["xref"] == xref for image in pdf_page.get_image_info(xrefs=True)):
                    raise retrieval.NotFoundError("No matching image on this PDF page")
                image = document.extract_image(xref)
                mime = {"jpeg": "image/jpeg", "png": "image/png"}.get(image["ext"]) if image else None
                if not mime or image["smask"]:
                    raise retrieval.NotFoundError("No supported standalone image on this PDF page")
                return Response(image["image"], mimetype=mime)
            scale = min(1.5, (4000000 / max(1, pdf_page.rect.get_area())) ** .5)
            image = pdf_page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            return Response(image.tobytes("png"), mimetype="image/png")

    def paper_connections(paper):
        body = ('<section id="paper-connections"><h3>References and Citing papers</h3>'
                '<p>Known relationships from saved discovery searches only. References are outgoing citations; '
                'Citing papers are incoming citations. Discovery follows Core papers, so a discovered paper&#39;s '
                'own bibliography and Citing papers may not have been searched. These lists are not exhaustive '
                'and do not imply scientific support or full-text availability.</p>')
        body += '<h4>Discovery searches and coverage</h4><ul>'
        body += "".join(
            f'<li><a href="/discovery?run={run}">{escape(discovery_label(job))}</a> — '
            f'{escape(job["status"])}. Review provider coverage and gaps.</li>' for run, job in paper["searches"])
        body += '</ul><p><a href="/discovery#discovery">Manage discovery searches</a></p></section>'
        if paper["core"] and not current_store:
            body += ('<details><summary>Remove this Core paper</summary>'
                     '<p>Permanent deletion requires a preview and DOI confirmation.</p>'
                     + remove_core_form(paper) + '</details>')
        return body

    def paper_page():
        if not project_root:
            raise ValueError("Paper pages are enabled only for private project libraries")
        content_parameters = {"unit_id", "mode", "scope", "download"}
        if set(request.args) - ({"id", "tab"} | content_parameters) or not request.args.get("id"):
            raise ValueError("Select one Library paper")
        tab = request.args.get("tab", "content")
        if tab not in {"content", "references", "citing", "pdf", "technical", "publication", "rag"}:
            raise ValueError("Unknown paper tab")
        if tab != "content" and set(request.args) & content_parameters:
            raise ValueError("Editor parameters require the Clear text tab")
        from .build import project_edit, project_index
        paper = indexed_paper(request.args["id"], include_metadata=tab == "technical")
        current, source = paper_source(paper)
        if source:
            bibliography = source.get("bibliography") or {}
            paper = {**paper, "title": bibliography.get("title") or paper["title"],
                     "year": bibliography.get("year") or paper["year"]}
        if tab == "content" and source:
            return paper_content(paper_record=paper)
        if tab == "content" and set(request.args) & content_parameters:
            raise ValueError("Attach and extract this paper before editing")
        if tab in {"references", "citing"}:
            label = "References" if tab == "references" else "Citing papers"
            body = (f'<h3>{label} ({len(paper[tab])})</h3>'
                    '<p>Known relationships from saved discovery only; not an exhaustive bibliography. '
                    'Discovered papers&#39; own citation neighborhoods may not have been searched.</p><ul>'
                    + "".join(f'<li><a href="{escape(paper_url(row["id"]), quote=True)}">'
                              f'{escape(row["title"] or row["doi"] or "[Unresolved title]")}</a></li>'
                              for row in paper[tab]) + '</ul>'
                    + ('' if paper[tab] else '<p>None recorded in saved searches.</p>'))
        elif tab == "pdf":
            pdf_path = local_paper_pdf(source)
            if pdf_path:
                import pymupdf
                with pymupdf.open(pdf_path) as document:
                    sizes = [(item.rect.width, item.rect.height) for item in document]
                url = "/library/paper/pdf?" + urlencode({"id": paper["id"]})
                body = f'<p><a href="{escape(url, quote=True)}">Open local PDF</a></p>'
                body += '<section aria-label="Local PDF">' + "".join(
                    f'<img class="paper-pdf-page" loading="lazy" decoding="async" '
                    f'width="{round(width)}" height="{round(height)}" alt="Original PDF page {number}" '
                    f'src="{escape("/library/paper/pdf-page?" + urlencode({"id": paper["id"], "page": number}), quote=True)}">'
                    for number, (width, height) in enumerate(sizes, 1)) + '</section>'
            else:
                body = '<p>No local PDF is available for this paper.</p>'
        elif tab == "publication":
            body = paper_publication_tools(paper)
        elif tab == "rag":
            body = paper_rag(paper)
        elif tab == "technical":
            body = paper_information(paper) + paper_connections(paper)
            if source:
                body += '<h3>Source and extraction</h3>' + metadata_value(source)
                units = project_edit.document_units(current.snapshots["core"]._bundle, source["id"])
                body += '<details><summary>Extraction warnings</summary>' + "".join(
                    '<section><h4>' + escape(quality_location(unit["citation"]["locator"])) + '</h4>'
                    + '<p><a href="' + escape(paper_url(paper["id"]) + "&" + urlencode({
                        "unit_id": unit["id"], "mode": "edit", "scope": "page"}), quote=True)
                    + '#page-editor">Edit this page</a></p>' + source_warnings(unit) + '</section>'
                    for unit in units) + '</details>'
                history = (list((editor_state()[0]["audit"].get(source["id"]) or {}).values()) if current_store
                           else project_edit.history(project_root, source["id"])[:20])
                body += '<details><summary>Correction history</summary>' + metadata_value(history) + '</details>'
        else:
            body = ('<section id="extracted-content"><h3>Clear text</h3>'
                '<p>No extracted content is attached to this entry. This paper is not available as full-text '
                'evidence to AI through RAG/MCP. Metadata or a citation relationship is not full text.</p>')
            if paper["doi"] and paper["title"]:
                body += ('<p>Find or select an authorized PDF to prepare an extraction draft, then read and correct '
                     'the text against the original before publishing it for retrieval.</p>'
                     + pdf_controls(paper["doi"], paper["title"], prefix="paper",
                                    pdfs=available_project_pdfs(), return_to="/library/paper"))
            else:
                body += '<p>A resolved DOI and title are required to locate or attach a PDF. Review the saved provider metadata.</p>'
            body += '</section>'
        response = page(paper["title"] or "Paper", paper_tabs(paper, body))
        response.headers["Cache-Control"] = "no-store"
        return response

    def edit_paper():
        if not project_root:
            raise ValueError("Editing is enabled only for private project libraries")
        if set(request.args) - {"doi", "unit_id", "mode", "scope", "download", "return_to"}:
            raise ValueError("Unknown editor parameter")
        identity = collections.publication(request.args.get("doi", ""))
        if not identity.startswith("doi:"):
            raise ValueError("Select one Library paper")
        parameters = {key: request.args[key] for key in ("unit_id", "mode", "scope", "download")
                      if key in request.args}
        url = paper_url(identity) + ("&" + urlencode(parameters) if parameters else "")
        if parameters.get("unit_id") and parameters.get("mode", "view") == "view" and not parameters.get("download"):
            url += "#" + quote(parameters["unit_id"], safe="")
        return redirect(url, code=303)

    def paper_content(error=None, status_code=200, *, draft_text=None, paper_record=None):
        if not project_root:
            raise ValueError("Editing is enabled only for private project libraries")
        mode = request.args.get("mode", "view")
        if mode not in {"view", "edit"}:
            raise ValueError("Unknown editor mode")
        editing = request.method == "POST" or mode == "edit"
        scope = request.values.get("scope", "page" if request.method == "POST" else "document_plain")
        if scope not in {"document", "document_plain", "page"}:
            raise ValueError("Unknown correction scope")
        whole_document = scope in {"document", "document_plain"}
        plain_document = scope == "document_plain"
        from .build import project_edit, project_index, project_text
        if paper_record is None:
            paper_record = indexed_paper(collections.publication(request.form.get("doi", "")))
        doi = paper_record["doi"]
        current = paper_snapshot(editorial=True)
        if current is None:
            raise ValueError("Attach and extract this paper before editing")
        evidence = current.snapshots["core"]
        source = next((source for source in evidence._bundle["sources"]
                       if collections.publication(source["doi"]) == collections.publication(doi)), None)
        if not source:
            raise ValueError("Attach and extract this paper before editing")
        units = sorted([unit for unit in evidence._bundle["units"]
                        if unit["citation"]["source_id"] == source["id"]], key=quality_order)
        page_units = [item for item in units if item["citation"]["locator"]["kind"] == "pdf"]
        documents = [item for item in units if item["citation"]["locator"]["kind"] == "pdf_document"]
        if documents and editing and not plain_document and request.method != "POST":
            raise ValueError("This paper uses document-level text; edit it in the whole-document editor")
        unit_id = request.values.get("unit_id", page_units[0]["id"] if page_units else "")
        unit = next((unit for unit in units if unit["id"] == unit_id), None)
        if unit is None:
            raise ValueError("Select an extracted page belonging to this paper")
        tables = [table for table in evidence._bundle["tables"]
                  if table["citation"]["source_id"] == source["id"]
                  and (not editing or whole_document or table["citation"]["locator"] == unit["citation"]["locator"])]
        bibliography = source.get("bibliography") or {key: None for key in project_edit.BIB_FIELDS}
        paper_record = {**paper_record, "title": bibliography.get("title") or paper_record["title"],
                        "year": bibliography.get("year") or paper_record["year"]}
        if request.args.get("download") == "text":
            response = Response(project_edit.document_text(evidence._bundle, source["id"]),
                                mimetype="text/plain")
            response.headers["Content-Disposition"] = 'attachment; filename="clear-text-draft.txt"'
            response.headers["Cache-Control"] = "no-store"
            return response
        if request.args.get("download"):
            raise ValueError("Unknown draft download")
        submitted = request.form if request.method == "POST" else {}
        def value(name, default=""):
            if name == "text" and draft_text is not None:
                return escape(draft_text, quote=True)
            return escape(submitted.get(name, default) or "", quote=True)

        def rendered_tables(items):
            rendered = ""
            for table in items:
                rendered += (f'<h5>{escape(table["title"])}</h5><div class="table-scroll">'
                             '<table><thead><tr>'
                             + "".join(f'<th>{escape(header)}</th>' for header in table["headers"])
                             + '</tr></thead><tbody>')
                if any(table["units"]):
                    rendered += '<tr>' + "".join(
                        f'<td>{escape(label or "")}</td>' for label in table["units"]) + '</tr>'
                for row in table["rows"]:
                    rendered += '<tr>' + "".join(
                        f'<td>{escape(str(cell)) if cell is not None else ""}</td>' for cell in row) + '</tr>'
                rendered += '</tbody></table></div>'
                rendered += "".join(f'<p>{escape(note)}</p>' for note in table["footnotes"])
            return rendered

        def finish(body):
            response = page(paper_record["title"] or "Paper",
                            paper_tabs(paper_record, body, selected="content"), editor_script=editing)
            response.status_code = status_code
            response.headers["Cache-Control"] = "no-store"
            return response

        labels = {"title": "Title", "year": "Publication year (YYYY)",
                  "acquired_from": "Acquired from URL", "acquisition_method": "Acquisition method",
                  "acquired_at": "Acquisition date/time (ISO format)"}
        view_url = paper_url(paper_record["id"])
        if not editing:
            published = paper_snapshot(editorial=False)
            text_status = project_text.publication_state(
                evidence._bundle, published.snapshots["core"]._bundle, source["id"])
            body = ('<section id="extracted-content">'
                    '<header class="paper-content-heading"><h3>Clear text</h3>'
                    f'<a class="button" href="{escape(view_url + "&mode=edit#page-editor", quote=True)}">Edit</a></header>'
                    f'<p><a href="{escape(view_url + "&download=text", quote=True)}">Download clear-text draft</a></p>')
            if text_status == "draft":
                body += '<p class="meta">Not available to RAG/MCP: this text is an unpublished draft.</p>'
            else:
                active_url = paper_url(paper_record["id"]) + "&tab=rag"
                body += ('<p class="meta">'
                         + ('The latest text below is published for AI retrieval. ' if text_status == "published"
                            else 'AI still uses the previously published version, not the latest draft below. ')
                         + f'<a href="{escape(active_url, quote=True)}">Open RAG/MCP</a>.</p>')
            display_units = documents or page_units
            if any(item["truncated"] or not item["text"] for item in display_units):
                body += '<p role="alert">Some extracted text is incomplete or missing. Check the original PDF.</p>'
            body += '<article id="document-text" aria-label="Current clear text">'
            figure_prefixes = ["/library/paper/pdf-page?" + urlencode({
                "id": paper_record["id"], "page": item["citation"]["locator"]["pdf_page"],
                "sha256": source["sha256"],
            }) + "&xref=" for item in page_units]
            crop_prefixes = ["/library/paper/pdf-page?" + urlencode({
                "id": paper_record["id"], "page": item["citation"]["locator"]["pdf_page"],
                "sha256": source["sha256"],
            }) + "&clip=" for item in page_units]
            for item in display_units:
                locator = item["citation"]["locator"]
                figure_prefix = ("/library/paper/pdf-page?" + urlencode({
                    "id": paper_record["id"], "page": locator["pdf_page"], "sha256": source["sha256"],
                }) + "&xref=") if locator["kind"] == "pdf" else None
                crop_prefix = ("/library/paper/pdf-page?" + urlencode({
                    "id": paper_record["id"], "page": locator["pdf_page"], "sha256": source["sha256"],
                }) + "&clip=") if locator["kind"] == "pdf" else None
                body += (f'<div id="{escape(item["id"], quote=True)}" class="paper-clear-text markdown">'
                         + clear_text_html(item["text"], figure_prefix=figure_prefix,
                                           figure_prefixes=figure_prefixes if documents else (),
                                           crop_prefixes=crop_prefixes if documents else
                                           ((crop_prefix,) if crop_prefix else ())) + '</div>')
                inline_tables = [table for table in tables
                                 if documents or table["citation"]["locator"] == item["citation"]["locator"]]
                if inline_tables:
                    body += rendered_tables(inline_tables)
            body += '</article></section>'
            return finish(body)
        body = (f'<h3>{escape(bibliography["title"] or source["doi"])}</h3>'
                '<p><strong>Edit mode</strong> — saving creates a draft, not published RAG evidence.</p>'
                f'<p><a href="{escape(view_url, quote=True)}">'
                'Return to read-only view (discard unsaved changes)</a></p>'
                + help_note("Editing extracted data", '<p>Edit retained page text/OCR, paper metadata and structured tables. '
                'Compare against the original PDF using the paper&#39;s PDF tab or your local copy. '
                'Saving retains a private editorial version. Publish separately to enable search and AI. '
                + ('Source checksums and page locators are preserved; use backups and Git for history. '
                   if current_store else 'Original versions, source checksums, page locators and old snapshot links are preserved. ')
                +
                'Corrections are operator assertions, not independent scientific validation.</p>')
                + f'<p>DOI: <code>{escape(source["doi"])}</code>.</p>')
        if plain_document:
            body += ('<p>Edit the whole document without page markers. Citations identify the paper and its '
                     'marked sections, tables and figures; they do not identify PDF pages. Existing published '
                     'text remains unchanged until you publish this draft.</p>')
        elif whole_document:
            body += ('<p>Edit the entire document below and save all pages together. '
                     'Keep every <code>[[PAGE …]]</code> marker unchanged and in order, with two newlines before each '
                     'marker after the first. Text between markers belongs to that PDF page for citations. '
                     'You can move text across boundaries when correcting its page assignment.</p>')
        if error:
            body += f'<p role="alert">{escape(error)}</p>'
        if draft_text is not None and request.form.get("action") == "repair-layout":
            body += ('<p role="status">Paragraph-layout draft prepared; nothing has been saved. '
                     'Text blocks are ordered by column and lines joined within each block. '
                     'Check reading order, paragraph boundaries, hyphenated words and tables against the original PDF '
                     'before saving. This replaces the text draft, not the retained evidence.</p>')
        if not whole_document:
            body += ('<nav class="pager" aria-label="Retained pages">'
                 + "".join('<a href="'
                           + escape(view_url + "&" + urlencode({"unit_id": item["id"], "mode": "edit", "scope": "page"}), quote=True) + '#page-editor"'
                           + (' aria-current="page"' if item["id"] == unit_id else '')
                           + f'>{escape(quality_location(item["citation"]["locator"]))}</a> ' for item in units)
                 + '</nav>')
        body += ('<form class="paper-edit-form" method="post" enctype="multipart/form-data" action="/library/edit">'
                 f'<input type="hidden" name="token" value="{provide_token}">'
                 + f'<input type="hidden" name="doi" value="{escape(doi, quote=True)}">'
                 f'<input type="hidden" name="unit_id" value="{escape(unit_id, quote=True)}">'
                 f'<input type="hidden" name="scope" value="{scope}">'
                 f'<input type="hidden" name="snapshot_id" value="{value("snapshot_id", paper_revision(source["id"]) if current_store else current.release_id)}">'
                 f'<input type="hidden" name="source_id" value="{value("source_id", source["id"])}">')
        body += (('<h4 id="page-editor">Whole document text / OCR</h4>' if whole_document else
                  f'<h4 id="page-editor">{escape(quality_location(unit["citation"]["locator"]))} — Page text / OCR</h4>')
                 + '<div class="editor-options" id="editor-options" hidden>'
                 '<button type="button" class="secondary" id="editor-mode">Edit Markdown source</button>'
                 '<button type="button" class="secondary" data-editor-width="reading" aria-pressed="false">Reading width</button>'
                 '<button type="button" class="secondary" data-editor-width="full" aria-pressed="true">Full width</button>'
                 '<span class="meta">Drag the lower-right edge to resize.</span></div>'
                 '<p id="editor-status" role="status" aria-live="polite"></p>'
                 '<div class="paper-editor-shell" id="paper-editor">'
                 '<div class="editor-toolbar" id="editor-toolbar" role="group" aria-label="Text formatting" hidden>'
                 '<label>Text style <select data-heading aria-label="Text style">'
                 '<option value="0">Paragraph</option><option value="1">Heading 1</option>'
                 '<option value="2">Heading 2</option><option value="3">Heading 3</option></select></label>'
                 + "".join(f'<button type="button" class="secondary" data-command="{command}"'
                           + (' aria-pressed="false"' if command in {"bold", "italic", "bullets", "numbers"} else '')
                           + f'>{label}</button>' for command, label in (
                               ("bold", "Bold"), ("italic", "Italic"), ("bullets", "Bullet list"),
                               ("numbers", "Numbered list"), ("undo", "Undo"), ("redo", "Redo")))
                 + '<label>Link URL <input type="text" inputmode="url" data-link-url placeholder="https://"></label>'
                 '<button type="button" class="secondary" data-command="link">Add link</button>'
                 '<button type="button" class="secondary" data-command="unlink">Remove link</button>'
                 '</div><div id="visual-editor" hidden></div>')
        if plain_document:
            body += ('<label for="edit-text">Whole document Markdown</label>'
                     f'<textarea id="edit-text" name="text" rows="40" maxlength="{project_edit.DOCUMENT_TEXT_LIMIT}">'
                     f'{value("text", project_edit.document_text(evidence._bundle, source["id"]))}</textarea>')
            body += ('</div><label for="clear-text-file">Or import a UTF-8 clear-text / Markdown draft</label>'
                     '<input type="file" id="clear-text-file" name="clear_text_file" accept=".txt,.md,text/plain,text/markdown">'
                     '<p>An uploaded file replaces the text field when saving.</p>')
        elif whole_document:
            body += ('<label for="edit-text">Full retained document text with page-boundary markers</label>'
                     f'<textarea id="edit-text" name="text" rows="40" maxlength="{project_edit.DOCUMENT_TEXT_LIMIT}">'
                     f'{value("text", project_edit.document_draft(project_edit.document_units(evidence._bundle, source["id"])))}</textarea>')
            body += ('</div><label for="clear-text-file">Or import a UTF-8 clear-text / Markdown draft</label>'
                     '<input type="file" id="clear-text-file" name="clear_text_file" accept=".txt,.md,text/plain,text/markdown">'
                     '<p>Keep the page-boundary markers. An uploaded file replaces the text field when saving.</p>')
        else:
            body += ('<p class="note">Save changes before switching pages.</p>'
                 f'<label for="edit-text">Full retained text: {escape(quality_location(unit["citation"]["locator"]))}</label>'
                 f'<textarea id="edit-text" name="text" rows="18" maxlength="1000000">{value("text", unit["text"])}</textarea>'
                 '</div><button type="submit" name="action" value="repair-layout" formnovalidate class="secondary">'
                 'Repair paragraph layout</button>'
                 '<small>Replaces unsaved text edits.</small>'
                 + help_note("Repair paragraph layout", '<p>Rebuild an unsaved text draft from the original PDF text blocks, separating columns and paragraphs '
                 'instead of mixing lines across columns. Replaces any text edits in this form; review before saving. '
                 'For scanned/OCR-only pages, edit manually. No original extraction is changed by this button.</p>'))
        body += ('<details><summary>Paper metadata</summary>'
                 + help_note("Paper metadata", '<p>These fields apply to the entire paper, not only this page. '
                 'DOI/source identity cannot be changed here. Saved provider/download provenance remains unchanged.</p>'))
        for key in project_edit.BIB_FIELDS:
            body += (f'<label for="edit-{key}">{labels[key]}</label>'
                     f'<input id="edit-{key}" name="{key}" value="{value(key, bibliography.get(key))}">'
                     )
        body += ('<label for="edit-source-url">Citation/source URL</label>'
                 f'<input id="edit-source-url" name="source_url" value="{value("source_url", source["url"])}">'
                 f'</details><details><summary>Structured tables ({len(tables)})</summary>'
                 + help_note("Editing tables", '<p>The PDF extractor may retain tables only as page text. You can add a structured transcription here. '
                 'Edit the JSON list below: each table has id, title, headers, units, rows and footnotes. '
                 'Keep existing IDs; use an empty id for a new table. Removing a table from the list removes it '
                 'from the new version only. Rows and column units must match the header width. '
                 'Maximum 100 tables, 100 columns and 100 rows per table.</p>'))
        body += rendered_tables(tables)
        editable = [{"id": table["id"], **{key: table[key] for key in project_edit.TABLE_FIELDS}} for table in tables]
        if whole_document:
            for table, entry in zip(tables, editable):
                entry["unit_id"] = next(item["id"] for item in units
                                        if item["citation"]["locator"] == table["citation"]["locator"])
            body += ('<p>Tables cover the entire document. Include a <code>unit_id</code> to identify each table’s '
                     'PDF page. Keep existing table IDs and page assignments unchanged.</p><ul>'
                     + "".join(f'<li>{escape(quality_location(item["citation"]["locator"]))}: '
                               f'<code>{escape(item["id"])}</code></li>' for item in page_units) + '</ul>')
        body += ('<details><summary>New table example</summary><pre>'
                 + escape(json.dumps([{**({"unit_id": unit_id} if whole_document else {}),
                                       "id": "", "title": "Table 1", "headers": ["Measure", "Value"],
                                       "units": [None, None], "rows": [["Example", 1]], "footnotes": []}], indent=2))
                 + '</pre></details><label for="edit-tables">Tables (JSON)</label>'
                 f'<textarea id="edit-tables" name="tables" rows="12">{value("tables", json.dumps(editable, ensure_ascii=False, indent=2))}</textarea>'
                 '</details><h4>Correction audit</h4><label for="edit-reviewer">Your name</label>'
                 f'<input id="edit-reviewer" name="reviewer" maxlength="200" required value="{value("reviewer")}">'
                 '<label for="edit-reason">What changed and why</label>'
                 f'<textarea id="edit-reason" name="reason" maxlength="2000" rows="3" required>{value("reason")}</textarea>'
                 '<p>Drafts may be incomplete. Source comparison is required at publication, not draft saving.</p>'
                 '<button>Save clear-text draft</button></form>')
        return finish(body)

    def save_paper_correction():
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Editor form expired; reload the page.", status=403, mimetype="text/plain")
        from .build import project_edit, project_text
        imported_text = None
        try:
            with discovery_lock:
                require_idle_project()
                if current_store:
                    paper = indexed_paper(collections.publication(request.form.get("doi", "")))
                    _, source = paper_source(paper)
                    if not source or source["id"] != request.form.get("source_id", ""):
                        raise ValueError("Select the source belonging to this paper")
                if request.form.get("scope", "page") not in {"page", "document", "document_plain"}:
                    raise ValueError("Unknown correction scope")
                if request.form.get("action") == "publish":
                    options = {"source_id": request.form.get("source_id", ""),
                               "reviewer": request.form.get("reviewer", ""), "reason": request.form.get("reason", ""),
                               "checked": request.form.get("checked") == "yes"}
                    if current_store:
                        current_paper_edit("publish", revision=request.form.get("snapshot_id", ""), **options)
                    else:
                        project_text.publish(project_root, snapshot_id=request.form.get("snapshot_id", ""), **options)
                        store.clear_cache()
                    return redirect(paper_url(collections.publication(request.form.get("doi", "")))
                                    + "&tab=publication", code=303)
                if request.form.get("action") == "repair-layout":
                    if request.form.get("scope", "page") != "page":
                        raise ValueError("Paragraph-layout repair is available in the individual page editor")
                    options = {"source_id": request.form.get("source_id", ""),
                               "unit_id": request.form.get("unit_id", "")}
                    draft = (project_current_store.paragraph_draft(
                        current_store, project_root, revision=request.form.get("snapshot_id", ""), **options)
                        if current_store else project_edit.paragraph_draft(
                            project_root, snapshot_id=request.form.get("snapshot_id", ""), **options))
                    return paper_content(draft_text=draft)
                try:
                    tables = json.loads(request.form.get("tables", "[]"))
                except ValueError as error:
                    raise ValueError("Tables must contain valid JSON; your edits have not been saved") from error
                text = request.form.get("text", "")
                uploaded = request.files.get("clear_text_file")
                if uploaded and uploaded.filename:
                    try:
                        text = uploaded.read().decode("utf-8-sig")
                        imported_text = text
                    except UnicodeDecodeError as error:
                        raise ValueError("Clear text must be UTF-8; draft was not saved") from error
                options = dict(source_id=request.form.get("source_id", ""), unit_id=request.form.get("unit_id", ""),
                    text=text,
                    bibliography={key: request.form.get(key, "") for key in project_edit.BIB_FIELDS},
                    source_url=request.form.get("source_url", ""), tables=tables,
                    reviewer=request.form.get("reviewer", ""), reason=request.form.get("reason", ""),
                    whole_document=request.form.get("scope", "page") in {"document", "document_plain"},
                    plain_document=request.form.get("scope", "page") == "document_plain")
                if current_store:
                    current_paper_edit("save", revision=request.form.get("snapshot_id", ""), **options)
                else:
                    project_edit.correct(project_root, snapshot_id=request.form.get("snapshot_id", ""),
                                         checked=request.form.get("checked") == "yes", **options)
        except (ValueError, ValidationError) as error:
            diagnostic("web_correction_rejected", exception_type=type(error).__name__)
            if current_store and (current_store / "markdown-transaction.json").exists():
                raise ValueError("Interrupted Git Markdown update") from error
            return paper_content(str(error), 400, draft_text=imported_text)
        if not current_store:
            store.clear_cache()
        return redirect(paper_url(collections.publication(request.form.get("doi", ""))), code=303)

    def batch_review_url(form):
        filters = {name: "1" for name in ("hide_attached", "hide_not_found") if form.get(name) == "1"}
        if filters:
            offset = int(form.get("offset", "0"))
            if not 0 <= offset <= 1000000:
                raise ValueError("Invalid batch page")
            filters["offset"] = offset
        return "/library/batch" + ("?" + urlencode(filters) if filters else "")

    def batch_action():
        from .build import project_batch, project_index, project_library
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Batch form expired; reload the page.", status=403, mimetype="text/plain")
        queue_root = current_store or project_root
        try:
            if current_store:
                project_current_store.project_view(current_store)
            with discovery_lock:
                action = request.form.get("action", "")
                if action in {"pause", "find-all", "locate", "resume-locate", "extract", "extract-accepted"}:
                    review_url = batch_review_url(request.form)
                if action == "pause":
                    if not batch_running():
                        raise ValueError("No active batch to pause")
                    batch_state["pause"].set()
                    return redirect(review_url, code=303)
                require_idle_project()
                if action in {"toggle", "page", "all", "clear"}:
                    job = project_batch.load(queue_root)
                    if action == "clear":
                        for item in job["items"].values():
                            item["selected"] = False
                        project_batch.save(queue_root, job)
                    else:
                        view = {name: request.form.get(name, "asc" if name == "order" else "")
                                for name in project_index.VIEW_FIELDS}
                        offset = int(request.form.get("offset", "0"))
                        if action == "toggle":
                            doi = request.form.get("doi", "")
                            result = project_index.library_page(project_root, doi, select_all=True,
                                                                current_store=current_store)
                            rows = [row for row in result["rows"] if row["doi"] == doi]
                            if not rows:
                                raise ValueError("Paper no longer exists in Library")
                            selected = not job["items"].get(doi, {}).get("selected", False)
                        else:
                            result = project_index.library_page(
                                project_root, offset=offset, **view, select_all=action == "all",
                                current_store=current_store)
                            rows, selected = result["rows"], True
                        job = project_batch.select(queue_root, rows, selected)
                        if action == "toggle" and request.headers.get("Accept") == "application/json":
                            item = job["items"].get(doi)
                            if item is None:
                                raise ValueError("Paper is no longer eligible for PDF location")
                            return jsonify(selected=item["selected"],
                                           selected_count=sum(item["selected"] for item in job["items"].values()))
                    params = {name: request.form.get(name, "") for name in
                              (*project_index.VIEW_FIELDS, "offset")}
                    params["order"] = params["order"] or "asc"
                    params["offset"] = params["offset"] or "0"
                    if request.form.get("return_to") == "/discovery":
                        params["library_offset"] = params.pop("offset")
                        return redirect("/discovery?" + urlencode(params) + "#batch-pdfs", code=303)
                    if request.form.get("limit"):
                        params["limit"] = request.form["limit"]
                    fragment = ("#locate-" + releases.sha256(request.form["doi"].encode())[:16]
                                if action == "toggle" else "")
                    return redirect("/library?" + urlencode(params) + fragment, code=303)
                if action == "find-all":
                    status = (project_index._current_status(project_current_store.read(current_store))
                              if current_store else project_library.status(project_root))
                    awaiting = [paper for paper in status["papers"]
                                if paper["status"] == "awaiting_pdf"]
                    if not awaiting:
                        raise ValueError("No Core papers are awaiting PDF")
                    rows = [{**paper, "status": "Awaiting PDF"} for paper in awaiting]
                    job = project_batch.select(queue_root, rows, True)
                    dois = {paper["doi"] for paper in awaiting}
                    if all(job["items"][doi]["status"] in {
                            "downloaded", "local_found", "extraction_failed", "extracted"} for doi in dois):
                        return redirect(review_url, code=303)
                    job = project_batch.prepare_locate(queue_root, dois=dois)
                elif action == "locate":
                    job = project_batch.prepare_locate(queue_root)
                elif action == "resume-locate":
                    job = project_batch.resume_locate(queue_root, worker_id=batch_worker_id)
                elif action in {"accept", "reject-suggestion"}:
                    offset = int(request.form.get("offset", "0"))
                    if not 0 <= offset <= retrieval.MAX_OFFSET:
                        raise ValueError("Invalid confirmation page")
                    position = int(request.form.get("position", str(offset)))
                    if not offset <= position < offset + 25:
                        raise ValueError("Invalid confirmation position")
                    doi = request.form.get("doi", "")
                    if action == "accept":
                        project_batch.accept_pdf(queue_root, pdf_data_root, doi,
                                                 request.form.get("file:" + doi, ""))
                    else:
                        project_batch.reject_suggestion(queue_root, doi, request.form.get("suggestion", ""))
                    return redirect("/library/batch/confirm?" + urlencode({
                        "offset": offset, "notice": "accepted" if action == "accept" else "rejected"})
                        + f"#pair-{position}", code=303)
                elif action == "extract-accepted":
                    job = project_batch.prepare_accepted(queue_root, pdf_data_root)
                elif action == "extract":
                    choices = [(doi, request.form.get("file:" + doi, ""))
                               for doi in request.form.getlist("confirm")]
                    if not choices:
                        offset = int(request.form.get("offset", "0"))
                        if not 0 <= offset <= retrieval.MAX_OFFSET:
                            raise ValueError("Invalid confirmation page")
                        return redirect("/library/batch/confirm?" + urlencode({
                            "offset": offset, "notice": "confirm-needed"}), code=303)
                    job = project_batch.prepare_extract(queue_root, pdf_data_root, choices)
                else:
                    raise ValueError("Unknown batch action")
                batch_state["pause"].clear()

                def work():
                    project_batch.run(project_root, pdf_data_root, job, batch_state["pause"],
                        worker_id=batch_worker_id,
                        current_store=current_store, markdown_repository=experimental_markdown_repository,
                        on_error=lambda error: diagnostic("web_batch_pdf_failed", exception_type=type(error).__name__))
                    if not current_store:
                        store.clear_cache()

                thread = threading.Thread(target=work, daemon=True)
                batch_state["thread"] = thread
                try:
                    thread.start()
                except RuntimeError as error:
                    project_batch.record_worker_error(queue_root, error, "launching_worker", None)
                    raise ValueError("The PDF worker could not start. See Batch diagnostics in the review queue.") from error
            return redirect(review_url, code=303)
        except ValueError as error:
            diagnostic("web_batch_pdf_rejected", exception_type=type(error).__name__)
            if current_store and any((current_store / name).exists() for name in (
                    "membership-transaction.json", "markdown-transaction.json")):
                raise
            response = page("Batch PDF request rejected",
                f'<p role="alert">{escape(str(error))}</p>'
                '<p><a href="/library/batch">Review queue</a> | '
                '<a href="/discovery#batch-pdfs">Manage library</a> | <a href="/library">Library</a></p>')
            response.status_code = 400
            return response

    def batch_stop_report(details, heading):
        reasons = {
            "manual_pause": "The worker honored a pause request.",
            "provider_pause": "The worker paused after a provider error. Check the message above before retrying.",
            "worker_error": "The worker raised an error. Check the web server logs for batch_pdf_worker_stopped.",
            "different_server": "The last checkpoint came from a different web server instance. No stop reason "
                                "was recorded; the checkpoint cannot distinguish a restart from a crash or forced stop.",
            "unknown": "No stop reason was recorded. Check the web server logs around the last checkpoint, if available.",
        }
        phases = {"queued": "Waiting for worker", "starting": "Checking project state",
                  "locating": "Locating a PDF", "extracting": "Extracting a PDF",
                  "between_papers": "Between papers", "saving_checkpoint": "Saving the queue checkpoint",
                  "launching_worker": "Starting the worker", "finished": "Finishing the pass"}
        operations = {"locate": "PDF location", "extract": "PDF extraction"}
        fields = {"Operation": operations.get(details.get("operation"), "Not recorded"),
                  "Saved progress": f'{details["processed"]} of {details["total"]}',
                  "Last saved stage": phases.get(details.get("phase"), "Not recorded"),
                  "Last checkpoint (UTC)": details.get("at") or "Not recorded"}
        if details.get("doi"):
            fields["Paper DOI"] = details["doi"]
        if details.get("exception_type"):
            fields["Exception type"] = details["exception_type"]
        if details.get("stopped_at"):
            fields["Error recorded at (UTC)"] = details["stopped_at"]
        if details.get("error_phase"):
            fields["Stage at error"] = phases.get(details["error_phase"], "Not recorded")
        return (f'<details><summary>{heading}</summary>'
                f'<p>{reasons[details["reason"]]}</p>' + metadata_value(fields) + '</details>')

    def batch_page(confirmation=False):
        from .build import project_batch
        if not project_root:
            raise ValueError("Project settings are not enabled")
        if current_store:
            project_current_store.project_view(current_store)
        if set(request.args) - ({"offset", "notice"} if confirmation else
                                {"offset", "hide_attached", "hide_not_found"}):
            raise ValueError("Unknown batch parameter")
        offset = int(request.args.get("offset", "0"))
        if not 0 <= offset <= 1000000:
            raise ValueError("Invalid batch page")
        filters = {}
        if not confirmation:
            for name in ("hide_attached", "hide_not_found"):
                value = request.args.get(name, "")
                if value not in {"", "1"}:
                    raise ValueError("Invalid batch filter")
                if value:
                    filters[name] = value
        job = project_batch.load(current_store or project_root)
        running = batch_running()
        if confirmation:
            if running:
                return redirect("/library/batch", code=303)
            if request.args.get("notice", "") not in {"", "confirm-needed", "accepted", "rejected"}:
                raise ValueError("Unknown confirmation notice")
            pdfs = available_project_pdfs()
            suggested = [item for item in job["items"].values() if item["status"] != "extracted"
                         and item.get("filename")]
            accepted_items = [item for item in suggested if item.get("accepted_sha256")
                              and item["status"] != "extraction_failed"]
            items = [item for item in suggested if item not in accepted_items]
            if offset and offset >= len(items):
                offset = max(0, (len(items) - 1) // 25 * 25)
            body = ('<p>Compare each suggested paper and PDF side by side. Inspect the file locally, '
                    'choose the correct PDF, then click Accept. Use Reject suggestion to remove an incorrect match. '
                    'Acceptance is saved across pages. '
                    'Use Extract accepted PDFs when ready; accepting does not start extraction.</p>')
            if request.args.get("notice") == "accepted":
                body += '<p role="status">PDF accepted and saved. It has moved out of the pending list; extraction has not started.</p>'
            elif request.args.get("notice") == "rejected":
                body += ('<p role="status">Suggestion rejected. No file was deleted. '
                         'You can choose a replacement in the review queue.</p>')
            elif request.args.get("notice") == "confirm-needed":
                body += '<p role="alert">No papers were confirmed. Confirm at least one matching PDF below to start extraction.</p>'
            accepted = len(accepted_items)
            body += (f'<p>{len(items)} pending paper/PDF pairs; {accepted} accepted across all pages.</p>'
                     '<form method="post" action="/library/batch">'
                     f'<input type="hidden" name="token" value="{provide_token}">'
                     '<button name="action" value="extract-accepted"'
                     + ('' if accepted else ' disabled') + '>Extract accepted PDFs</button></form>')
            if accepted_items:
                body += '<details><summary>Accepted PDFs (' + str(accepted) + ')</summary><ul>'
                body += "".join(f'<li>{escape(item["title"])} - <code>{escape(item["filename"])}</code></li>'
                                for item in accepted_items)
                body += '</ul><p>To change an accepted PDF, select and confirm a different file in the review queue.</p></details>'
            if not items:
                body += ('<p>All suggested PDFs have been accepted or dismissed. Use Extract accepted PDFs when ready.</p>'
                         if accepted else '<p>No suggested PDFs are ready. Find PDFs or select local files in the review queue first.</p>')
            else:
                for index, item in enumerate(items[offset:offset + 25], offset):
                    result = item.get("result", {})
                    body += (
                        f'<article class="library-record batch-pair" id="pair-{index}">'
                        '<form method="post" action="/library/batch">'
                        f'<input type="hidden" name="token" value="{provide_token}">'
                        f'<input type="hidden" name="doi" value="{escape(item["doi"], quote=True)}">'
                        f'<input type="hidden" name="offset" value="{offset}">'
                        f'<input type="hidden" name="position" value="{index}">'
                        f'<input type="hidden" name="suggestion" value="{escape(item["filename"], quote=True)}">'
                        '<div class="two-col">'
                        f'<section><h3>Paper</h3><h4>{escape(item["title"])}</h4>'
                        f'<p>DOI: <code>{escape(item["doi"])}</code></p>'
                        f'<p>Status: {escape(item["status"])}</p></section>'
                        '<section><h3>Suggested PDF</h3>'
                        f'<p><code>{escape(item["filename"])}</code></p>'
                        f'<label for="confirm-file-{index}">PDF from data folder</label>'
                        f'<select id="confirm-file-{index}" name="file:{escape(item["doi"], quote=True)}">'
                        '<option value="">Select a PDF</option>'
                        + "".join(f'<option value="{escape(name, quote=True)}"'
                                  + (' selected' if name == item["filename"] else '')
                                  + f'>{escape(name)}</option>' for name in pdfs)
                        + '</select>')
                    if item["filename"] not in pdfs:
                        body += '<p role="alert">Suggested PDF is no longer available; select another local file.</p>'
                    if result.get("match_basis"):
                        body += f'<p>Suggested match: {escape(result["match_basis"])}.</p>'
                    if result.get("final_url"):
                        body += '<p>Acquired from: ' + metadata_value(result["final_url"]) + '</p>'
                    if item.get("error"):
                        body += f'<p role="alert">{escape(item["error"])}</p>'
                    body += (
                        '</section></div>'
                        '<p>By clicking Accept, I confirm that I inspected this PDF, verified its title and DOI, '
                        'and am authorized to extract it privately.</p>'
                        '<div class="batch-pair-actions"><button name="action" value="accept">Accept</button>'
                        '<button name="action" value="reject-suggestion" class="secondary">Reject suggestion</button>'
                        '</div></form></article>')
                body += f'<span id="pair-{offset + len(items[offset:offset + 25])}"></span>'
                for start, label in ((max(0, offset - 25), "Previous"), (offset + 25, "Next")):
                    if label == "Previous" and offset or label == "Next" and start < len(items):
                        body += f'<a href="/library/batch/confirm?offset={start}">{label}</a> '
            body += ('<p><a href="/library/batch">Back to review queue</a> | '
                     '<a href="/discovery#batch-pdfs">Manage library</a></p>')
            return page("Confirm suggested papers and PDFs", body)
        items = list(job["items"].values())
        total_items = len(items)
        attached = set()
        if filters:
            from .build import project_index, project_library
            status = (project_index._current_status(project_current_store.read(current_store))
                      if current_store else project_library.status(project_root))
            attached = {paper["doi"] for paper in [*status["papers"], *status["discovered"]]
                        if paper["status"] != "awaiting_pdf"}
        if "hide_attached" in filters:
            items = [item for item in items if item["doi"] not in attached]
        if "hide_not_found" in filters:
            items = [item for item in items if item["doi"] in attached or item.get("filename")]
        if filters and offset and offset >= len(items):
            offset = max(0, (len(items) - 1) // 25 * 25)
        counts = Counter(item["status"] for item in job["items"].values())
        state = "interrupted" if job["status"] == "running" and not running else job["status"]
        hidden = (f'<input type="hidden" name="token" value="{provide_token}">'
                  + "".join(f'<input type="hidden" name="{name}" value="1">' for name in filters)
                  + (f'<input type="hidden" name="offset" value="{offset}">' if filters else ""))
        body = (f'<p role="status">Batch status: {escape(state)}. '
                f'{job.get("processed", 0)} of {len(job["tasks"])} tasks processed in this pass.</p>'
                + help_note("Batch extraction", '<p>Downloads are not identity verification. Inspect each PDF locally and confirm its '
                'title/DOI and private-use permission before extraction. Discovered papers stay outside core.</p>'
                f'<p>Local PDF data folder: <code>{escape(str(pdf_data_root))}</code>. Original files are not served.</p>')
                + metadata_value(dict(counts)))
        body += ('<form method="get" action="/library/batch"><fieldset>'
                 '<legend>Filter review queue</legend>'
                 '<label><input type="checkbox" name="hide_attached" value="1"'
                 + (' checked' if "hide_attached" in filters else '')
                 + '> Hide papers with attached PDFs</label>'
                 '<label><input type="checkbox" name="hide_not_found" value="1"'
                 + (' checked' if "hide_not_found" in filters else '')
                 + '> Hide papers without a found PDF</label>'
                 '<button>Apply filters</button></fieldset></form>'
                 f'<p>{len(items)} of {total_items} queue entries match these filters. '
                 'Filters do not change saved selections or batch actions.</p>')
        if job.get("message"):
            body += f'<p role="alert">{escape(job["message"])}</p>'
        if not running and (details := project_batch.stop_details(job, batch_worker_id)):
            body += batch_stop_report(details, "Batch diagnostics")
        if job.get("previous_stop"):
            body += batch_stop_report(job["previous_stop"], "Previous batch stop")
        if running:
            body += ('<progress aria-label="Batch PDF progress"></progress>'
                     '<form method="post" action="/library/batch">' + hidden
                     + '<button name="action" value="pause">Pause after current paper</button></form>')
        else:
            if state == "interrupted":
                body += ('<p>The batch worker stopped before recording completion. Saved results are still available. '
                         + ('Resume from the last saved checkpoint below.</p>' if job["operation"] == "locate" else
                            'Review and confirm remaining PDFs before retrying extraction.</p>'))
            if project_batch.can_resume_locate(job):
                body += ('<form method="post" action="/library/batch">' + hidden
                         + '<button name="action" value="resume-locate">Resume PDF location from checkpoint</button>'
                         '<p>Continues this pass without repeating completed attempts. The in-progress paper may be retried.</p></form>')
            body += (help_note("Resuming a batch", '<p>Selection and per-paper results are saved across pages and app restarts. '
                     'Retrying selected papers starts a new pass and reuses completed downloads; provider errors pause the queue. '
                     'Extraction retries require fresh confirmation below.</p>')
                     + '<form method="post" action="/library/batch">' + hidden
                     + '<button name="action" value="locate">Locate selected / retry missing PDFs</button></form>'
                     '<p><a class="button secondary" href="/library/batch/confirm">Review suggested papers and PDFs side by side</a></p>'
                     '<form id="batch-extract" method="post" action="/library/batch">' + hidden
                     + '<input type="hidden" name="action" value="extract">'
                     + ("" if filters else f'<input type="hidden" name="offset" value="{offset}">')
                     + '<button>Attach and extract confirmed PDFs on this page</button></form>')
        pdfs = available_project_pdfs()
        if not items:
            body += '<p>No queue entries match these filters.</p>' if filters else '<p>The queue is empty.</p>'
        for index, item in enumerate(items[offset:offset + 25], offset):
            label = "PDF suggestion rejected" if item["status"] == "suggestion_rejected" else item["status"]
            body += (f'<article class="library-record batch-review-item"><h3>{escape(item["title"])}</h3>'
                     f'<p><code>{escape(item["doi"])}</code> — {escape(label)}. '
                     f'Locate PDF: {"on" if item["selected"] else "off"}.</p>')
            if item.get("error"):
                body += f'<p role="alert">{escape(item["error"])}</p>'
            result = item.get("result", {})
            if result.get("status") == "local_found":
                body += (f'<p>Found local PDF: <code>{escape(result["filename"])}</code>. '
                         f'Suggested match: {escape(result["match_basis"])}. Verify identity and permission before extraction.</p>')
            if result.get("final_url"):
                body += '<p>Acquired from: ' + metadata_value(result["final_url"]) + '</p>'
                body += metadata_value({key: result.get(key) for key in ("filename", "year", "license", "version")})
            for attempt in result.get("attempts", []):
                if attempt.get("error"):
                    body += '<p>' + metadata_value(attempt.get("url") or attempt.get("filename")) + ': ' + escape(attempt["error"]) + '</p>'
            for attempt in result.get("local_attempts", []):
                body += f'<p role="alert">Local PDF {escape(attempt["filename"])}: {escape(attempt["error"])}</p>'
            if not running and item["status"] != "extracted":
                body += (
                    f'<label class="batch-review-file-label" for="review-file-{index}">PDF from data folder</label>'
                    f'<select id="review-file-{index}" name="file:{escape(item["doi"], quote=True)}" form="batch-extract">'
                    '<option value="">Select a PDF</option>'
                    + "".join(f'<option value="{escape(name, quote=True)}"'
                              + (' selected' if name == item.get("filename") else '')
                              + f'>{escape(name)}</option>' for name in pdfs)
                    + '</select>'
                    f'<label class="batch-review-confirm" for="review-confirm-{index}">'
                    f'<input type="checkbox" id="review-confirm-{index}" '
                    f'name="confirm" value="{escape(item["doi"], quote=True)}" form="batch-extract">'
                    '<span>I inspected this PDF, confirmed its title and DOI, and am authorized to extract it privately.</span></label>')
            body += '</article>'
        for start, label in ((max(0, offset - 25), "Previous"), (offset + 25, "Next")):
            if label == "Previous" and offset or label == "Next" and start < len(items):
                query = urlencode({**filters, "offset": start})
                body += f'<a href="/library/batch?{escape(query, quote=True)}">{label}</a> '
        body += ('<p><a href="/discovery#batch-pdfs">Manage library batch tools</a> · '
                 '<a href="/library">Return to Library and change selection</a></p>')
        response = page("Batch PDFs: review and extract", body)
        response.headers["Cache-Control"] = "no-store"
        if running:
            response.headers["Refresh"] = "2"
        return response

    def project_library_page():
        from .build import project_batch, project_index
        if not current_store and not (project_root / "project.json").is_file():
            return redirect("/settings")
        if set(request.args) - {*project_index.VIEW_FIELDS, "offset", "page", "limit"}:
            raise ValueError("Unsupported project library filter")
        offset, limit = library_pagination()
        view = {name: request.args.get(name, "asc" if name == "order" else "")
                for name in project_index.VIEW_FIELDS}
        result = project_index.library_page(project_root, offset=offset, limit=limit,
                                            current_store=current_store, **view)
        pagination = library_pager(result["matching"], offset, limit)
        job = project_batch.load(current_store or project_root)
        selected_count = sum(item["selected"] for item in job["items"].values())
        def filter_select(name, label, options, selected):
            return (f'<label class="visually-hidden" for="library-{name}">{label}</label>'
                    f'<select id="library-{name}" name="{name}" form="library-filters">' + "".join(
                f'<option value="{value}"' + (' selected' if value == selected else '')
                + f'>{text}</option>' for value, text in options) + '</select>')
        def sort_header(name, label):
            active = view["sort"] == name
            order = "desc" if active and view["order"] == "asc" else "asc"
            url = "/library?" + urlencode({**view, "limit": limit, "sort": name, "order": order})
            state = ("descending" if view["order"] == "desc" else "ascending") if active else "none"
            marker = (" ↓" if view["order"] == "desc" else " ↑") if active else " ↕"
            return (f'<th scope="col" aria-sort="{state}"><a href="{escape(url, quote=True)}" '
                    f'aria-label="Sort by {label}, {"descending" if order == "desc" else "ascending"}">'
                    f'{label}<span class="sort-direction">{marker}</span></a></th>')
        def column_input(name, label):
            return (f'<label class="visually-hidden" for="library-{name}">Filter {label}</label>'
                    f'<input id="library-{name}" name="{name}_filter" form="library-filters" '
                    f'value="{escape(view[name + "_filter"], quote=True)}"'
                    + (' inputmode="numeric" pattern="[0-9]{4}" maxlength="4" placeholder="YYYY"'
                       if name == "year" else ' type="search" placeholder="Filter…"') + '>')
        searches = result["searches"]
        core_count = result["core_count"]
        papers = result["core"]
        body = (
            (f"<p>{core_count} Core papers; {result['total'] - core_count} other records.</p>"
             if current_store else
             f"<p>{core_count} core papers; {result['total'] - core_count} additional discovered records.</p>")
            + help_note("Library records and PDF status", "<p>Records with a DOI are combined across searches; records without a DOI retain provider identities.</p>"
            "<p>References without a supplied title are listed last. Their provider metadata may contain "
            "only a DOI or partial citation; this does not mean the PDF is unavailable.</p>"
            "<p>Discovered papers are metadata only until a PDF is supplied and extracted. "
            "Awaiting PDF means no PDF is attached, not that a download has been attempted. "
            "Discovery alone does not add papers to your Core papers or make them available to AI. "
            "Attaching a PDF creates an extraction draft. An admin must publish clear text before AI retrieval. "
            "A Draft revision alongside Published means the earlier published text remains active for retrieval. "
            "A resolved DOI and title are required; inspect each PDF before confirming.</p>")
            + '<p><a href="/discovery">Manage library</a> · '
            '<a href="/settings#add-core-papers">Add/import Core papers</a></p>'
            '<form id="library-filters" method="get" action="/library" class="filters">'
            '<label>Search all columns '
            f'<input type="search" name="query" value="{escape(view["query"], quote=True)}"></label>'
            f'<input type="hidden" name="sort" value="{escape(view["sort"], quote=True)}">'
            f'<input type="hidden" name="order" value="{escape(view["order"], quote=True)}">'
            f'<input type="hidden" name="limit" value="{limit}">'
            '<button>Apply filters</button><a href="/library">Clear filters and sorting</a></form>'
            '<p class="meta">Click a column heading to sort. Column filters combine with the global search '
            'and apply to all papers, not just this page. Missing metadata is shown as a dash and sorts last.</p>'
            + (f'<p><span id="batch-selected-count">{selected_count}</span> papers marked for PDF location. '
            f'<a href="/discovery?{escape(urlencode({**view, "library_offset": offset}), quote=True)}#batch-pdfs">'
            'Manage PDFs for these results</a>.</p>')
            + f"<p>{result['matching']} matching records.</p>"
            '<div class="table-scroll library-table-scroll" role="region" aria-label="Library papers" tabindex="0">'
            '<table class="library-table"><caption class="visually-hidden">Library papers with sortable columns '
            'and filters</caption><thead><tr>'
            + "".join(sort_header(name, label) for name, label in (
                ("title", "Title"), ("doi", "DOI"), ("relationship", "Library groups"),
                ("status", "Retrieval status"), ("first_author", "First author"),
                ("year", "Publication year"), ("journal", "Journal")))
            + '<th scope="col">Actions</th></tr><tr class="column-filters">'
            + '<td>' + column_input("title", "title") + '</td>'
            + '<td>' + column_input("doi", "DOI") + '</td><td>'
            + filter_select("relationship", "Filter library groups", [
                ("", "All papers"), ("core", "Core papers"), ("background", "References"),
                ("impact", "Citing papers")], view["relationship"])
            + '</td><td>' + filter_select("status", "Filter retrieval status", [
                ("", "All statuses"), ("awaiting", "Awaiting PDF"), ("extracted", "Extracted"),
                ("draft", "Clear-text drafts"), ("published", "Published for retrieval"),
                ("review", "Needs review"), ("unresolved", "DOI unresolved")], view["status"])
            + '</td><td>' + column_input("first_author", "first author") + '</td><td>'
            + column_input("year", "publication year") + '</td><td>' + column_input("journal", "journal")
            + '</td><td><button type="submit" form="library-filters">Apply filters</button></td></tr></thead><tbody>')

        def paper_link(title, doi):
            if not doi:
                return escape(title)
            url = "https://doi.org/" + quote(doi, safe="/")
            return f'<a href="{escape(url, quote=True)}">{escape(title)}</a>'

        search_jobs = dict(searches)
        current = paper_snapshot(editorial=True)
        sources = {collections.publication(source["doi"]): source
                   for source in current.snapshots["core"]._bundle["sources"]} if current else {}
        for row in result["rows"]:
            source = sources.get(row["id"])
            pdf_link = (
                '<a href="' + escape("/library/paper/pdf?" + urlencode({"id": row["id"]}), quote=True)
                + '">Open local PDF</a>' if local_paper_pdf(source) else "—")
            connections = ""
            for direction, doi in sorted(row["relations"]):
                related = papers.get(doi.removeprefix("doi:"))
                title = related["title"] if related and related["title"] else doi
                linked = paper_link(title, doi)
                connections += (
                    f"<li>Core paper {linked} cites this paper.</li>" if direction == "background"
                    else f"<li>This paper cites core paper {linked}.</li>")
            discovery_links = "".join(
                f'<li><a href="/discovery?run={run}">{escape(discovery_label(search_jobs[run]))}'
                f' — {escape(search_jobs[run]["started_at"])}</a></li>'
                for run in sorted(row["runs"]))
            body += (
                f'<tr id="locate-{releases.sha256((row["doi"] or row["id"]).encode())[:16]}">'
                f'<th scope="row"><a href="{escape(paper_url(row["id"]), quote=True)}">'
                f'{escape(row["title"] or "[Unresolved title]")}</a>'
                + (f"<details><summary>Connections and discovery searches</summary><ul>{connections}</ul>"
                   f"<p>Found in these discovery searches (including provider coverage and gaps):</p>"
                   f"<ul>{discovery_links}</ul></details>" if connections else "")
                + '</th>'
                f'<td><code>{paper_link(row["doi"] or "Unresolved", row["doi"])}</code></td>'
                f'<td>{escape(row["library_groups"])}</td>'
                + ('<td><div class="library-status">'
                   '<span class="badge warn">Draft revision</span>'
                   '<span class="badge ok">Published</span></div></td>'
                   if row["status"] == project_index.LABELS["draft_revision"]
                   else f'<td>{badge(row["status"])}</td>')
                + "".join(f'<td>{escape(row[field]) if row[field] else "—"}</td>'
                          for field in ("first_author", "year", "journal"))
                + '<td>' + pdf_link + '</td></tr>')
        if not result["rows"]:
            body += ('<tr><td colspan="8"><p class="empty-state">No papers match these filters. '
                     '<a href="/library">Clear filters and sorting</a>.</p></td></tr>')
        body += "</tbody></table></div>"
        body += pagination
        if searches:
            body += "<h3>Discovery coverage</h3><ul>"
            for run, job in searches:
                body += (f'<li><a href="/discovery?run={run}">{escape(discovery_label(job))}</a>: '
                         f'{escape(job["status"])}. Inspect the search for provider gaps and unresolved references.</li>')
            body += "</ul>"
        return page("Library", body, library_script=True)

    def library():
        if project_root:
            return project_library_page()
        if set(request.args) - {"query", "download", "extraction", "offset", "page", "limit", "sort", "relationship", "status"}:
            raise ValueError("Unknown library parameter")
        project_path = Path(registry).absolute().parent / "project.json" if registry else None
        if project_path and project_path.is_file() and set(store.current().snapshots) == {"core"}:
            if request.args:
                raise ValueError("Core project library filters are not yet supported")
            project = releases.read_json(project_path.read_bytes())
            bundle = store.current().snapshots["core"]._bundle
            sources = {collections.publication(source["doi"]): source["id"] for source in bundle["sources"]}
            rows = []
            for doi, item in sorted(project["papers"].items()):
                source_id = sources.get(collections.publication(doi))
                caveats = [caveat for unit in bundle["units"] if unit["citation"]["source_id"] == source_id
                           for caveat in unit["caveats"]]
                state = ("Awaiting PDF" if source_id is None else
                         "Needs visual review" if any("needs_visual_review" in caveat for caveat in caveats) else
                         "Extracted with OCR (not human verified)" if any(
                             caveat.startswith("Separate local OCR") for caveat in caveats) else "Extracted")
                rows.append(f"<tr><td>{escape(item['title'])}</td><td><code>{escape(doi)}</code></td>"
                            f"<td>{badge(state)}</td></tr>")
            return page("Core paper library",
                        "<p>Paper identities are supplied by the operator and are not independently verified. "
                        "Manage papers with the project command-line tool.</p>"
                        '<div class="table-scroll"><table><thead><tr><th>Title</th><th>DOI</th><th>Status</th></tr></thead><tbody>'
                        + "".join(rows) + "</tbody></table></div>")
        offset, limit = library_pagination()
        if data_root is None:
            return page("Source library", "<p>No local source inventory configured for this release.</p>")
        rows = library_rows(data_root)
        providing_enabled = can_provide()
        download_labels = {"awaiting": "Awaiting download (excludes original collection)",
                           "downloaded": "Downloaded", "no_explicitly_licensed_pdf": "No licensed PDF",
                           "licensed_locations_failed": "Download failed", "existing_seed_collection": "Original iStopMM collection",
                           "provided": "Provided PDF/link"}
        extraction_labels = {"extracted": "Extracted", "partial": "Partially extracted",
                             "extracted_with_ocr": "Extracted with OCR (not human verified)",
                             "needs_visual_review": "Needs visual review",
                             "not_extracted": "Not extracted", "failed": "Extraction failed",
                             "ocr_required": "OCR required", "no_native_text": "No native text",
                             "unsupported_format": "Unsupported format"}
        query = request.args.get("query", "")
        download = request.args.get("download", "")
        extracted = request.args.get("extraction", "")
        sort = request.args.get("sort", "citations" if download == "awaiting" else "title")
        sort_labels = {"citations": "Most cited", "annual": "Citations per year",
                       "connections": "Most iStopMM connections", "title": "Title"}
        if sort not in sort_labels:
            raise ValueError("Invalid library sort")
        if download and download not in download_labels or extracted and extracted not in extraction_labels:
            raise ValueError("Invalid library filter")
        def select(name, label, labels, selected, *, include_all=True):
            return (f'<label>{label} <select name="{name}">' +
                    ('<option value="">All</option>' if include_all else "") +
                    "".join(f'<option value="{escape(key, quote=True)}"'
                            f'{" selected" if key == selected else ""}>{escape(value)}</option>'
                            for key, value in labels.items()) + "</select></label> ")
        counts = Counter(row["extraction"] for row in rows)
        downloaded = sum(row["acquisition_status"] in {"downloaded", "provided"} for row in rows)
        versions = {digest: version for row in rows for digest, version in row["versions"].items()}
        body = (f'<div class="summary"><p class="lead">{len(rows)} listed sources; {downloaded} downloaded; '
                f"{counts['extracted']} extracted; {counts['partial']} partially extracted.</p>"
                + (f"<p>{counts['extracted_with_ocr']} extracted with OCR; "
                   f"{counts['needs_visual_review']} need visual review. OCR text may contain errors; "
                   "original native text is retained unchanged.</p>"
                   if counts["extracted_with_ocr"] or counts["needs_visual_review"] else "") +
                f"<p>{len(versions)} extracted PDF versions; "
                f"{sum(version['pages'] for version in versions.values())} pages across retained versions.</p></div>"
                '<details class="notes"><summary>About these numbers</summary>'
                "<p>The downloaded count covers additional-library downloads. Extraction and PDF-version "
                "totals also include listed papers already in the original iStopMM collection; their "
                "main-paper pages are counted, not supplements.</p>"
                "<p>Provider-indexed direct references and citers, not guaranteed complete worldwide. "
                "Extraction does not mean active MCP retrieval or scientific review. "
                "This page reads the local inventory and extraction records on each request; original files are not served.</p>"
                "<p>Impact uses saved OpenAlex citation counts, not live counts. Unknown counts sort last, "
                "not as zero. Citations/year divides by elapsed years at capture, with a minimum age of one year. "
                "iStopMM connections counts distinct seed papers in either citation direction. "
                "These are prioritization aids, not measures of scientific quality or field-normalized impact.</p></details>"
                + ('<p class="callout">Have a copy of a paper that could not be downloaded? Use <strong>Provide PDF or link</strong> '
                   "on its row. The PDF is checked, extracted (with OCR for pages without text) and added to the "
                   "library as a new snapshot; the previous snapshot is kept for rollback. Provided copies are "
                   "private, never served, and not confirmed as the publisher version.</p>" if providing_enabled else "") +
                '<p><a class="button secondary" href="/library?download=awaiting&amp;sort=citations">Prioritize papers awaiting download</a></p>'
                '<form method="get" class="filters"><label>Search title, author or DOI '
                f'<input name="query" value="{escape(query, quote=True)}"></label> ' +
                select("download", "Download", download_labels, download) +
                select("extraction", "Extraction", extraction_labels, extracted) +
                select("sort", "Sort", sort_labels, sort, include_all=False) +
                f'<input type="hidden" name="limit" value="{limit}">' +
                '<button type="submit">Filter</button></form>')
        matches = [row for row in rows if all(word in " ".join(
            row.get(key, "") for key in ("id", "title", "authors", "doi")).casefold() for word in query.casefold().split())
            and (not download or (row["acquisition_status"] not in {"downloaded", "existing_seed_collection", "provided"}
                                 if download == "awaiting" else row["acquisition_status"] == download))
            and (not extracted or row["extraction"] == extracted)]
        if sort != "title":
            metric = {"citations": "citations", "annual": "citations_per_year",
                      "connections": "seed_connections"}[sort]
            matches.sort(key=lambda row: (not row["title"].strip(), row[metric] is None, -(row[metric] or 0),
                                         -(row["citations"] or 0), row["title"].casefold(), row["id"]))
        body += f'<p class="result-count"><strong>{len(matches)} matching sources.</strong> '
        body += (f"Citation counts available for {sum(row['citations'] is not None for row in matches)} "
                 "matching sources; others are unknown.</p>")
        entries = []
        for row in matches[offset:offset + limit]:
            title = escape(row["title"].strip() or "[Unresolved reference]")
            url = row["citation_url"]
            if urlsplit(url).scheme in {"https", "http"}:
                title = f'<a href="{escape(url, quote=True)}">{title}</a>'
            direction = ("References" if row["background_of"] else "")
            if row["impact_on"]:
                direction += ("; " if direction else "") + "Citing papers"
            details = "".join(f"<small>{escape(text)}</small>" for text in
                              (row["id"], row.get("authors", ""), row.get("publication_date", ""),
                               row.get("journal", "")) if text)
            impact = ("Unknown citations" if row["citations"] is None else
                      f'{row["citations"]:,} citations')
            if row["citation_source"]:
                source_url = row["citation_source"]
                if urlsplit(source_url).scheme in {"https", "http"}:
                    impact = f'<a href="{escape(source_url, quote=True)}">{impact}</a>'
                impact += f'<small>OpenAlex; captured {escape(row["citation_date"])}</small>'
            if row["citations_per_year"] is not None:
                impact += f'<small>{row["citations_per_year"]:.1f} citations/year</small>'
            impact += f'<small>{row["seed_connections"]} iStopMM connections</small>'
            entries.append(f"<tr><td>{title}{details}</td><td>{escape(direction or 'New update source')}</td>"
                           f"<td>{impact}</td>"
                           f"<td>{badge(escape(download_labels.get(row['acquisition_status'], row['acquisition_status'])))}"
                           f"{provide_cell(row, providing_enabled)}</td>"
                           f"<td>{badge(escape(extraction_labels.get(row['extraction'], row['extraction'])))}"
                           f"<small>{row['pages']} pages; {len(row['versions'])} retained PDF versions</small></td></tr>")
            if row.get("ocr_review_pages"):
                entries[-1] = entries[-1].replace("</td></tr>",
                    "<small>Low OCR confidence on PDF pages: " +
                    escape(", ".join(str(number) for number in row["ocr_review_pages"])) + "</small></td></tr>")
        if entries:
            body += ('<div class="table-scroll"><table><thead><tr><th>Paper</th><th>Relation</th>'
                     '<th>Impact</th><th>Download</th><th>Extraction</th></tr></thead><tbody>' +
                     "".join(entries) + "</tbody></table></div>")
        else:
            body += "<p>No matching sources.</p>"
        return page("Library",
                    "<p>The working inventory of discovered related sources: what has been downloaded "
                    "and extracted, and what is still pending. Extraction alone does not publish a source "
                    'to MCP; see <a href="/sources">Sources available to AI</a> for the serving inventory.</p>'
                    + body + library_pager(len(matches), offset, limit))

    def can_provide():
        if (not (store and data_root)
                or project_root and not (project_root / "registry/active.json").is_file()
                or "literature" not in store.current().snapshots):
            return False
        try:
            from .build import provided_sources  # noqa: F401  (requires the optional build extra)
        except ImportError:
            return False
        return True

    def provide_cell(row, enabled):
        item = row.get("provided")
        html = ""
        if item and item["status"] != "added":
            html += f"<small>{escape(PROVIDED_LABELS.get(item['status'], item['status']))}</small>"
            if item["status"] == "failed" and item.get("error"):
                html += f"<small>{escape(item['error'])}</small>"
        if not enabled or row["acquisition_status"] not in PROVIDABLE:
            return html
        if item and item["status"] in {"received", "processing"}:
            return html
        if not row["id"].startswith("doi:"):
            return html + "<small>Providing a copy requires a DOI.</small>"
        identifier = escape(row["id"], quote=True)
        return html + (
            '<details class="provide"><summary>Provide PDF or link</summary>'
            '<form method="post" action="/library/provide" enctype="multipart/form-data">'
            f'<input type="hidden" name="publication_id" value="{identifier}">'
            f'<input type="hidden" name="token" value="{provide_token}">'
            '<label>PDF file <input type="file" name="pdf" accept="application/pdf,.pdf"></label>'
            '<label>or direct PDF link <input type="url" name="url" placeholder="https://"></label>'
            '<label>Licence (optional) <input type="text" name="license" maxlength="200" '
            'placeholder="looked up by DOI if left empty"></label>'
            '<button type="submit">Add to library</button>'
            "<small>Only for copies you are permitted to use privately. Links must return the PDF itself; "
            "for login-protected publishers, download in your browser and upload the file.</small>"
            "</form></details>")

    def provide():
        if not can_provide():
            return Response("Providing PDFs is not available for this website configuration.", status=404,
                            mimetype="text/plain")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Expired or invalid form; reload the library page.", status=403, mimetype="text/plain")
        from .build import provided_sources
        identifier = request.form.get("publication_id", "")
        upload = request.files.get("pdf")
        link = request.form.get("url", "").strip()
        license = request.form.get("license", "")
        back = '<p><a href="/library?' + escape(urlencode({"query": identifier}), quote=True) + '">Back to the paper</a></p>'
        try:
            if bool(upload and upload.filename) == bool(link):
                raise ValueError("Choose a PDF file or paste a link (one of them).")
            if link:
                data, final_url = provided_sources.fetch(link)
                item = provided_sources.receive(data_root, identifier, data, method="link", url=link,
                                                final_url=final_url, registry=registry, license=license)
            else:
                item = provided_sources.receive(data_root, identifier, upload.read(provided_sources.MAX_BYTES + 1),
                                                method="upload", filename=upload.filename, registry=registry,
                                                license=license)
        except ValueError as error:
            response = page("PDF not added", f"<p>{escape(str(error))}</p>{back}")
            response.status_code = 400
            return response
        start_provider()
        return page("PDF received",
                    f"<p>Received a {item['bytes']:,}-byte PDF for <strong>{escape(item['title'] or identifier)}</strong>. "
                    "It is being extracted and added to the library in the background; pages without text are "
                    "OCR'd, which can take a few minutes. Reload the paper's row to see its status.</p>" + back)

    def provider_loop():
        from .build import literature_text, provided_sources
        while True:
            waiting = 0
            try:
                result = provided_sources.apply(data_root, registry)
                waiting = result["waiting"]
                if result["snapshot"]:
                    literature_text.build(data_root, registry)
                diagnostic("provided_applied", added=len(result["added"]), failed=len(result["failed"]),
                           waiting=waiting)
            except Exception as error:  # Keep the website alive; record the failure on the queued rows.
                diagnostic("provided_failed", exception_type=type(error).__name__)
                provided_sources.fail_pending(data_root, "Adding failed (" + type(error).__name__
                                              + "); see the website log, then provide the file again.")
            if waiting:
                time.sleep(30)
                continue
            with provider_lock:
                if not provider_state["again"]:
                    provider_state["thread"] = None
                    return
                provider_state["again"] = False

    def start_provider():
        with provider_lock:
            if provider_state["thread"] is not None:
                provider_state["again"] = True
                return
            provider_state["thread"] = threading.Thread(target=provider_loop, name="provided-pdfs", daemon=True)
            provider_state["thread"].start()

    def catalog_page():
        allowed = {"query", "disease", "eligibility", "collection", "snapshot_id", "offset"}
        if set(request.args) - allowed:
            raise ValueError("Unknown query parameter")
        if project_root and metadata_running():
            return redirect("/settings/metadata-progress")
        if project_root and not current_store and not (project_root / "registry/active.json").exists():
            return page("Publication metadata" if request.path == "/publications" else "Literature coverage",
                        '<section class="panel"><h3>Set up your metadata catalog</h3>'
                        '<ol><li><a href="/settings">Initialize the project</a>, then attach at least one PDF '
                        'in <a href="/discovery#core-papers">Manage library</a> to create its registry.</li>'
                        '<li>Use <a href="/discovery#discovery">Find references or Find citing papers</a> '
                        'and wait for searches to complete.</li><li>In '
                        '<a href="/discovery#metadata-catalog">Manage library</a>, click '
                        'Configure/update metadata catalog to publish the saved bibliography.</li></ol>'
                        '<p>Discovery alone saves search results; it does not configure a metadata catalog. '
                        'Catalog setup does not download PDFs or add full-text evidence.</p></section>')
        if current_store:
            from .build import project_library
            current = store.current()
            local_metadata = ((current.entries["metadata"], current.snapshots["metadata"])
                              if "metadata" in current.snapshots else
                              project_library.current_metadata(current_store))
            metadata_ids = project_library.metadata_collections(project_root) if not local_metadata else []
            if local_metadata and "metadata" not in current.snapshots:
                entry, metadata = local_metadata
                document = {**current.document, "collections": [*current.document["collections"], entry]}
                current = collections.CollectionSnapshot(
                    document, {**current.snapshots, "metadata": metadata}, {"core", "metadata"}, ["core"])
            elif not local_metadata and metadata_ids:
                metadata_store = collections.CollectionStore(
                    project_root / "registry", allowed_profiles=profiles,
                    allowed_collections=["core", *metadata_ids], defaults=["core"])
                metadata_current = metadata_store.current()
                entries = [entry for entry in metadata_current.document["collections"] if entry["id"] in metadata_ids]
                document = {**current.document, "collections": [*current.document["collections"], *entries]}
                current = collections.CollectionSnapshot(
                    document, {**current.snapshots, **{cid: metadata_current.snapshots[cid] for cid in metadata_ids}},
                    {"core", *metadata_ids}, ["core"])
            if request.args.get("snapshot_id"):
                collections.digest(request.args["snapshot_id"])
                if request.args["snapshot_id"] != current.release_id:
                    raise collections.SnapshotUnavailable("Metadata or published evidence changed")
        else:
            current = snapshot(request)
        if project_root and not current_store:
            from .build import project_library
            metadata_ids = project_library.metadata_collections(project_root)
            if metadata_ids:
                metadata_store = collections.CollectionStore(
                    registry, allowed_profiles=profiles,
                    allowed_collections=["core", *metadata_ids], defaults=["core"])
                current = (metadata_store.load(request.args["snapshot_id"])
                           if request.args.get("snapshot_id") else metadata_store.current())
        args = {}
        cid = request.args.get("collection")
        visible = current.call("list_collections", {})["result"]["items"]
        catalog_collections = [item for item in visible if item["kind"] == "catalog"]
        if store:
            args["snapshot_id"] = current.release_id
            if cid:
                args["collections"] = [cid]
            else:
                args["collections"] = [item["id"] for item in catalog_collections]
        elif cid:
            raise ValueError("Collection selection requires a registry")
        tool = "catalog_status" if request.path == "/coverage" else "list_publications"
        if tool == "list_publications":
            args.update(offset=int(request.args.get("offset", "0")), limit=5)
            args.update({key: request.args[key] for key in ("query", "disease", "eligibility")
                         if request.args.get(key)})
        evidence_selection = (store and cid in current.snapshots
                              and not collections.is_catalog(current.snapshots[cid]))
        evidence_metadata = evidence_selection and tool == "list_publications"
        evidence_coverage = evidence_selection and tool == "catalog_status"
        matched_catalogs = []
        if evidence_selection:
            selected_snapshot = current.snapshots[cid]
            identities = {current._aliases[cid, key] for key in collections.publication_keys(selected_snapshot)}
        if evidence_metadata:
            contracts.request("list_publications", args)
            records = {}
            for item in catalog_collections:
                catalog_id = item["id"]
                metadata = current.snapshots[catalog_id]
                for identifier in metadata.matching_ids(args):
                    if current._aliases[catalog_id, identifier] in identities:
                        records.setdefault(identifier, metadata.get(identifier))
            ordered = [records[key] for key in sorted(records)]
            selected_records, continuation = releases.Snapshot._page(ordered, args)
            result = {"items": selected_records, "next_offset": continuation}
        elif evidence_coverage:
            matched = set()
            for item in catalog_collections:
                catalog_id = item["id"]
                catalog_identities = {
                    current._aliases[catalog_id, key]
                    for key in collections.publication_keys(current.snapshots[catalog_id])}
                overlap = identities & catalog_identities
                if overlap:
                    matched.update(overlap)
                    matched_catalogs.append(catalog_id)
            result = (current.call(tool, {**args, "collections": matched_catalogs})["result"]
                      if matched_catalogs else {"items": []})
        elif store and not cid and not catalog_collections:
            result = {"items": [], "next_offset": None}  # No catalog configured: show the empty state.
        else:
            result = current.call(tool, args)["result"]
        options = '<option value="">All metadata catalogs</option>' + "".join(
            f'<option value="{escape(item["id"], quote=True)}"'
            f'{" selected" if item["id"] == cid else ""}>{escape(item["title"])}</option>'
            for item in visible)
        show_collection_filter = store and len(visible) > 1 and not project_root
        form = ('<form method="get" class="filters">' +
                (f'<label>Collection <select name="collection">{options}</select></label>'
                 if show_collection_filter else "") +
                (f'<label>Words <input name="query" value="{escape(request.args.get("query", ""), quote=True)}"></label>'
                 if tool == "list_publications" else "") + '<button>Filter</button></form>'
                ) if show_collection_filter or tool == "list_publications" else ""
        description = (
            "Audit view of metadata discovery: providers, search dates and queries, counts, unresolved "
            "identities and incomplete searches. This is not download/extraction progress or scientific review."
            if tool == "catalog_status" else
            "Bibliographic records for discovered publications, including papers not downloaded. "
            "Use this page for authors, identifiers and metadata provenance, not paper-text search.")
        body = help_note("About this page", "<p>" + description + "</p><p>Provisional metadata only. "
                         "Not researcher-approved, not full-text evidence. "
                         "A reported abstract or full-text location is not acquisition or permission.</p>") + form
        if current_store:
            body += (('<p>This current-store catalog includes completed searches from both project directories. '
                      'Update it after new searches. ' if local_metadata else
                      '<p>The normal project’s existing metadata catalog, if configured, is used read-only. '
                      'New current-store discovery searches are not included until you update the catalog. ')
                     + ('This current-store catalog is enabled for the matching current-store MCP configuration. '
                        if allow_current_metadata and local_metadata else
                        'MCP metadata authorization is enabled, but the normal-project fallback catalog is not exposed. '
                        if allow_current_metadata else
                        'The current-store MCP configuration does not authorize metadata. ')
                     + '<a href="/discovery#metadata-catalog">Configure/update metadata catalog</a>.</p>')
        elif project_root:
            body += ('<p>To configure or update this catalog, '
                     '<a href="/discovery#metadata-catalog">open Manage library</a>.</p>')
        if store and len(visible) == 1:
            body += f"<p>Project: <strong>{escape(visible[0]['title'])}</strong>.</p>"
        if store and not catalog_collections:
            body += ("<p>No metadata catalog is configured. "
                     '<a href="/library">Library</a> shows your core papers and saved discoveries; '
                     '<a href="/discovery">Manage library</a> shows saved searches and their provider coverage.</p>')
        if evidence_metadata:
            body += (f"<p>{len(ordered)} matching bibliographic records from authorized metadata catalogs "
                     "for papers in the selected evidence collection. Matches use publication identifiers, "
                     "not title guesses; sources without matching catalog metadata are not listed.</p>")
        if tool == "catalog_status":
            import json
            if project_root:
                from .build import project_library
                if current_store:
                    from .build import project_index
                    core_papers = project_index._current_status(project_current_store.read(current_store))["papers"]
                else:
                    core_papers = project_library.status(project_root)["papers"]
                available = sum(paper["status"] != "awaiting_pdf" for paper in core_papers)
                body += (
                    '<section class="panel"><h3>Core full-text evidence</h3>'
                    f'<p>{available} of {len(core_papers)} core papers have attached PDFs and retained extracted text. '
                    'Extraction may include OCR or require visual review; '
                    '<a href="/sources">Sources available to AI</a> lists the exact evidence versions.</p>'
                    + help_note("Evidence and metadata counts", '<p>The discovery catalog below stores bibliography only. Its acquisition counts do not '
                    'include separately attached core PDFs or discovered-paper PDFs and are not project-wide full-text totals. '
                    '<a href="/library">Library</a> shows individual PDF/extraction statuses.</p>')
                    + '</section>')
            if evidence_coverage:
                info = current.info(cid)
                body += (
                    f"<article><h3>{escape(info['title'])}: evidence coverage</h3>"
                    f"<p>{info['paper_count']} papers; {info['content_unit_count']} searchable content units; "
                    f"{info['claim_count']} structured claims.</p>"
                    f"<p>{escape(info['coverage'])}</p>"
                    f"<p>{len(matched)} of {len(identities)} evidence publications have identifier-matched "
                    f"metadata in authorized discovery catalogs; {len(identities - matched)} have no matching "
                    "catalog record. This checks metadata linkage, not completeness of published research.</p>"
                    "</article><h3>Related discovery catalogs</h3>"
                    "<p>The statistics below cover each entire related catalog, not just the selected "
                    "evidence collection. They do not measure missing full text or scientific validity.</p>")
            body += (
                help_note("Full-text availability counts", "<p><strong>Full-text availability unknown from saved metadata</strong> counts records "
                "where providers supplied no full-text availability indication. This is not a count of "
                "unavailable PDFs or failed downloads; availability has not been independently checked, "
                "and separately attached project PDFs are not reflected in this metadata flag.</p>"))
            for item in result["items"]:
                body += literature_coverage(item, project_scope=bool(project_root))
        else:
            for record in result["items"]:
                body += (f"<article><h3>{escape(record['title'] or '[Title unavailable in provider metadata]')}</h3><dl>" + "".join(
                    f"<dt>{escape(('core_library_overlap' if project_root and key == 'istopmm_overlap' else key).replace('_', ' ').capitalize())}</dt>"
                    f"<dd>{metadata_value(record[key], project_scope=bool(project_root))}</dd>"
                    for key in ("authors", "journal", "publication_date", "citation_url"))
                    + '</dl><details><summary>More metadata and provenance</summary><dl>' + "".join(
                    f"<dt>{escape(('core_library_overlap' if project_root and key == 'istopmm_overlap' else key).replace('_', ' ').capitalize())}</dt>"
                    f"<dd>{metadata_value(record[key], project_scope=bool(project_root))}</dd>"
                    for key in ("id", "aliases",
                                "diseases", "publication_types", "eligibility", "publication_state",
                                "availability", "researcher_review", "istopmm_overlap", "selection_rationale",
                                "relations", "provenance")
                    if not (project_root and key == "diseases")) + "</dl></details></article>")
            links = []
            for offset, label in ((max(0, args["offset"] - 5), "Previous"), (result["next_offset"], "Next")):
                if offset is None or label == "Previous" and args["offset"] == 0:
                    continue
                params = dict(request.args)
                params["offset"] = offset
                if store:
                    params["snapshot_id"] = current.release_id
                links.append(f'<a href="/publications?{escape(urlencode(params), quote=True)}">{label}</a>')
            body += '<nav class="pager">' + "".join(links) + "</nav>"
        if evidence_coverage and not result["items"]:
            body += "<p>No authorized discovery catalog has identifier-matched records for this collection.</p>"
        elif not result["items"]:
            body += "<p class=\"empty-state\">No metadata catalog records in this selection. "
            if catalog_collections and not current_store:
                body += "Choose All metadata catalogs or a metadata catalog in the Collection filter. "
            elif not catalog_collections:
                body += ("No metadata catalog is configured in the normal project. " if current_store else
                         "No metadata catalog is configured among the authorized collections. ")
            body += 'This does not mean the <a href="/library">source library</a> is empty.</p>'
        return page("Literature coverage" if tool == "catalog_status" else "Publication metadata", body)

    def configure_project_metadata():
        if not project_root:
            raise ValueError("Project metadata setup is not enabled")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Metadata form expired; reload the page.", status=403, mimetype="text/plain")
        with discovery_lock:
            if pdf_running():
                return Response("Wait for PDF processing to finish before configuring metadata.",
                                status=409, mimetype="text/plain")
            if metadata_running():
                return redirect("/settings/metadata-progress", code=303)
            if discovery_state["thread"] and discovery_state["thread"].is_alive():
                return Response("Wait for citation discovery to finish before configuring metadata.",
                                status=409, mimetype="text/plain")
            from .build import project_library
            job = {"status": "running", "message": "Preparing metadata catalog update"}
            job_root = current_store or project_root
            collections.atomic_json(job_root, "metadata-job.json", job)

            def progress(message):
                job["message"] = message
                collections.atomic_json(job_root, "metadata-job.json", job)

            def work():
                try:
                    options = {"current_store": current_store} if current_store else {}
                    report = project_library.configure_metadata(project_root, progress=progress, **options)
                    job.update(status="complete", message="Metadata catalog updated", report=report)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error,
                        releases.ReleaseError, ValidationError, literature.DiscoveryError) as error:
                    diagnostic("web_metadata_failed", exception_type=type(error).__name__)
                    job.update(status="failed", message=str(error))
                collections.atomic_json(job_root, "metadata-job.json", job)

            thread = threading.Thread(target=work, daemon=True)
            metadata_state["thread"] = thread
            thread.start()
        return redirect("/settings/metadata-progress", code=303)

    def metadata_progress():
        if not project_root:
            raise ValueError("Project metadata setup is not enabled")
        job_root = current_store or project_root
        path = job_root / "metadata-job.json"
        if not path.is_file():
            return redirect("/discovery#metadata-catalog")
        job = releases.read_json(releases.safe_file(job_root, path.name).read_bytes())
        running = job["status"] == "running" and metadata_running()
        message = job["message"]
        if job["status"] == "running" and not running:
            message = "Catalog update was interrupted. Return to Manage library and retry."
        body = f'<p role="status" aria-live="polite">{escape(message)}</p>'
        if running:
            body += ('<progress aria-label="Updating metadata catalog"></progress>'
                     '<p>This may take a while for large libraries. This page refreshes every two seconds; '
                     'you can leave it and return later.</p>'
                     '<p><a href="/settings/metadata-progress">Refresh status</a></p>')
        elif job["status"] == "complete":
            body += f'<p>Published metadata from {job["report"]["searches"]} saved searches.</p>'
        body += ('<p><a href="/discovery#metadata-catalog">Manage library</a> · '
                 '<a href="/publications">Publication metadata</a></p>')
        response = page("Metadata catalog update", body)
        response.headers["Cache-Control"] = "no-store"
        if running:
            response.headers["Refresh"] = "2"
        return response

    def api(endpoint):
        return library_api.respond(snapshot(request), request)

    def connect_page():
        if request.args:
            raise ValueError("Connection page does not accept parameters or credentials")
        web_url = request.url_root.rstrip("/")
        sample_query = "YOUR_SEARCH_TERM"
        evidence_ids = []
        if current_store:
            evidence_ids = ["core"]
        elif store:
            if project_root and not (project_root / "registry/active.json").is_file():
                evidence_ids = list(store.defaults)
            else:
                current = store.current()
                evidence_ids = [cid for cid in store.defaults if not collections.is_catalog(current.snapshots[cid])]
                evidence_ids += [cid for cid in sorted(current.snapshots)
                                 if cid not in evidence_ids and not collections.is_catalog(current.snapshots[cid])]
        sample_collection = evidence_ids[0] if evidence_ids else None
        sdk_command = shlex.join([
            "research-mcp-check", "--url", mcp_url, "--web-url", web_url,
            "--token-file", "releases/http-local/research-papers-claude-token", "--query", sample_query,
            *(["--collection", sample_collection] if sample_collection else []),
        ])
        def command(action):
            return shlex.join(["make", action, *(["HTTP_URL=" + mcp_url]
                              if mcp_url != "http://127.0.0.1:8000/mcp" else [])])

        connect_command = command("connect")
        mcp_arguments = ["make", "mcp"]
        if project_root:
            mcp_arguments.append("PROJECT_ROOT=" + str(project_root))
        if current_store:
            mcp_arguments.append("CURRENT_STATE=" + str(current_store))
            if allow_current_metadata:
                mcp_arguments.append("CURRENT_METADATA=1")
        elif store:
            mcp_arguments.extend(["COLLECTION_REGISTRY=" + str(store.root),
                                  "COLLECTIONS=" + " ".join(sorted(store.allowed)),
                                  "DEFAULT_COLLECTIONS=" + " ".join(store.defaults)])
        else:
            mcp_arguments.extend(["COLLECTION_REGISTRY=", "RELEASE=" + str(Path(release).absolute())])
        mcp_arguments.append("PROFILE=" + " ".join(sorted(profiles)))
        if mcp_url != "http://127.0.0.1:8000/mcp":
            mcp_arguments.append("HTTP_URL=" + mcp_url)
            endpoint = urlsplit(mcp_url)
            if endpoint.hostname in {"localhost", "127.0.0.1"}:
                mcp_arguments.append("HTTP_PORT=" + str(endpoint.port or (443 if endpoint.scheme == "https" else 80)))
        mcp_command = shlex.join(mcp_arguments)
        prompt = (
            "Use the project terms Core papers (operator-selected discovery seeds), References "
            "(papers cited by Core papers), Citing papers (papers that cite Core papers), and All papers "
            "(the combined library). Groups may overlap. The internal core evidence collection also "
            "contains extracted References and Citing papers; it does not define Core papers membership. "
            "Use the research evidence MCP server, not filesystem searches. Call list_collections. If it returns "
            "collections, choose an authorized evidence collection (not a metadata catalog) and pin "
            "collection_context.snapshot_id for every follow-up call. If it returns an empty list with the "
            "legacy single-release caveat, call corpus_status, omit collections and snapshot_id from tool calls, "
            "and preserve the returned release_id; do not invent a registry snapshot or stop retrieval. "
            "Search for a topic in the core papers, retrieve source context for a matching passage, and explain what that "
            "passage supports. Cite the publication DOI/PMID, source/unit IDs, checksum, release/snapshot and "
            "original page/Office locator. Preserve denominators, uncertainty, cohort overlap and extraction/OCR "
            "warnings. "
            + ("This current-state endpoint does not authorize a metadata catalog; do not assume one is available. "
               if current_store and not allow_current_metadata else
               "For bibliography lookups, use get_publication in a kind='catalog' collection from "
               "list_collections, keeping the same snapshot_id, even if the publication_id came from evidence. ")
            +
            "No matching passage is not proof of no evidence. Do not invent references or file links."
            " To read a whole retained PDF, use get_source_document with the source_id from its citation. "
            "Follow next_offset until null with the same source, collection and snapshot. Preserve the "
            "returned segment page/unit citations and extraction warnings; do not infer missing text."
        )
        body = (
            help_note("Connecting your AI", "<p>Run these commands from the research-papers project folder. "
            "They manage the Claude Code HTTP connection named <code>research-evidence-http</code> "
            "in this project by default. The server serves the project and collections configured below.</p>")
            + f"<p>MCP endpoint: <code>{escape(mcp_url)}</code>.</p>"
            "<h3>1. Set up and start</h3>"
            "<pre>make setup\n" + escape(mcp_command) + "</pre>"
            + help_note("Starting MCP", "<p>Use this start command to serve the same evidence configuration as this website. "
            "Initialize the project and attach at least one PDF before starting MCP. "
            + ("<code>CURRENT_STATE</code> selects the same current paper store as this website; "
               "old pinned requests become unavailable when published evidence changes. " if current_store else
               "<code>PROJECT_ROOT</code> selects research data; ")
            + "<code>CLIENT_PROJECT</code> selects "
            "the directory where Claude Code's connection is registered.</p>")
            + "<p>Leave MCP running. Use another terminal for the commands below.</p>"
            "<h3>2. Connect</h3>"
            + copy_field("claude-setup", "Claude setup command", connect_command, rows=2)
            + "<p>Creates the local registration and a private token (valid for 24 hours). "
            "Restart Claude Code in the target project and run <code>/mcp</code>; "
            "expect <code>research-evidence-http</code> to connect.</p>"
            "<details><summary>Reconnect or remove a connection</summary>"
            "<h3>Reset and reconnect</h3>"
            + copy_field("reset", "Reset command", command("reconnect"), rows=2)
            + "<p>Removes the old registration, revokes its token and creates a fresh connection. "
            "Restart Claude Code afterward.</p>"
            "<h3>Remove the connection / start empty</h3>"
            + copy_field("remove", "Remove command", command("disconnect"), rows=2)
            + "<p>Removes this named local registration, revokes its token and deletes the managed token file. "
            "You now have no managed connection. Run Connect again when ready.</p>"
            "<p>This does <strong>not</strong> delete papers, evidence, other client connections or the token registry. "
            "Revoked-token records remain so old credentials stay invalid. It does not stop MCP or the website.</p></details>"
            "<details><summary>Different project or connection</summary>"
            "<p>Append <code>CLIENT_PROJECT=/absolute/path/to/your/project</code> to any command above. "
            "Use the same project, endpoint and token settings for connect, reset and removal.</p>"
            "<pre>make connect CLIENT_PROJECT=/absolute/path/to/your/project\n"
            "make reconnect CLIENT_PROJECT=/absolute/path/to/your/project\n"
            "make disconnect CLIENT_PROJECT=/absolute/path/to/your/project</pre>"
            "<p>Use distinct <code>CLIENT_NAME</code> and <code>CLIENT_TOKEN_FILE</code> values for independent "
            "connections. These commands do not remove a separate stdio registration. "
            "Disable/remove that entry in your client's MCP configuration separately; "
            "do not delete an entire configuration file containing other servers.</p></details>"
            "<details><summary>Verify retrieval without an AI model</summary>"
            + copy_field("sdk-check", "SDK check command", sdk_command, rows=3)
            + "<p>Replace YOUR_SEARCH_TERM with a distinctive word found in one of your papers.</p>"
            + "<p>Expected: <code>passed: true</code> and <code>search_context_reader_agree: true</code>. "
            "Open the reported <code>reader_url</code> to inspect the cited passage. "
            "This page does not probe MCP or read credentials.</p></details>"
            "<details><summary>Integrate an application without MCP</summary>"
            "<p>The same evidence is available through the local read-only JSON API. "
            "Copy <code>examples/library_json.py</code> into your application's directory and run:</p>"
            "<pre>python3 library_json.py --base-url " + escape(web_url)
            + ((" --collection " + escape(shlex.quote(sample_collection))) if sample_collection else "")
            + " --query " + sample_query + "</pre>"
            "<p>Expected: exact retained text slices, citation, snapshot/release and a reader_url. "
            "Omit --collection on a single-release service. Only Python's standard library is needed; "
            "no MCP client, model or API credential. Your host application makes the requests and controls "
            "answer generation. See <code>docs/library-api.md</code> for pagination and error checks. "
            "This is local development access, not a public endpoint.</p></details>"
            "<h3>Try it: ask for cited evidence</h3>"
            "<p>After connecting, paste this question into Claude Code. Expect it to use MCP search and "
            "source-context tools, then answer with publication and original-location citations.</p>"
            + copy_field("prompt", "Example question", prompt, rows=6)
            + "<h3>More things to try</h3>"
            "<p>Use the same MCP server and citation requirements for these follow-up questions:</p>"
            + copy_field("example-compare", "Compare findings",
                         "Compare findings from two papers in this project's evidence library on a shared topic. "
                         "Explain how their methods, populations, measurements and limitations differ. Cite the supporting source passages; "
                         "do not treat shared cohorts as independent replication.", rows=4)
            + copy_field("example-inspect", "Inspect a source",
                         "For one source you just cited, retrieve its original source context and report the "
                         "publication, source/unit IDs, checksum, release/snapshot and page or Office locator. "
                         "Show its extraction/OCR warnings and distinguish retained text from your interpretation.", rows=4)
            + copy_field("example-coverage", "Check available evidence",
                         "List the evidence collections and describe their reported coverage and limitations. "
                         "Distinguish metadata-only publications from retained full text. If this is a legacy "
                         "single-release endpoint, use corpus_status instead. Do not equate no search match "
                         "with no scientific evidence.", rows=4)
            + "<h3>Check the answer against the source</h3>"
            "<ol><li>Look for actual MCP tool calls and cited source/unit IDs, not just a plausible answer.</li>"
            '<li>Use <a href="/search">Search evidence</a> to find the passage and open '
            "<strong>Read source context</strong>. Compare publication, original locator, source/unit IDs and "
            "release/snapshot with the answer. The SDK check above also returns an exact pinned reader_url.</li>"
            "<li>Check the retained text and warnings. If there is no supporting passage, the answer should "
            "say so rather than invent a reference. Original documents open at their publication source.</li></ol>"
            "<p>These are usage examples, not claims about what the evidence proves. "
            "AI interpretation still needs review; only use a provider approved to receive the evidence.</p>"
            "<details><summary>Troubleshooting and compatibility</summary><dl>"
            "<dt>Connection refused</dt><dd>Start <code>make mcp</code>; the website runs separately.</dd>"
            "<dt>401 / expired token</dt><dd>Run Connect again, or Reset for a fresh token, then restart the client.</dd>"
            "<dt>403 / 503</dt><dd>Ask the operator to check permissions, evidence readiness and token configuration.</dd>"
            "<dt>Empty list_collections with legacy caveat</dt><dd>You reached a single-release registration. "
            "Use release_id without collections/snapshot_id, or select the intended registry connection.</dd></dl>"
            "<p>Tested locally: Python MCP SDK " + escape(version("mcp")) + " retrieval; "
            "Claude Code 2.1.311 connection/reset/removal. Other applications and versions are untested. "
            "Pre-issued bearer headers only; no interactive OAuth. No model is hosted here.</p>"
            "<p>Public HTTPS deployment is deferred. This setup is local to this computer. "
            "Never paste tokens into questions or tracked configuration; only use approved clients/providers.</p>"
            "<p>Full operator instructions: <code>docs/connect-ai.md</code>.</p></details>"
            '<p id="copy-status" role="status" aria-live="polite"></p>')
        return page("Connect your AI", body, reader_script=True)

    def browser_snapshot(allowed):
        if (set(request.args) - allowed - {"snapshot_id", "release_id", "collection"}
                or len(list(request.args.items(multi=True))) != len(request.args)):
            raise ValueError("Unknown or repeated browser parameter")
        current = snapshot(request)
        if store:
            if "release_id" in request.args:
                raise ValueError("Use snapshot_id for a collection registry")
            return current, {"snapshot_id": current.release_id}
        pinned.verify_backing(release)
        selected = request.args.get("release_id")
        if selected is not None and selected != pinned.release_id:
            raise collections.SnapshotUnavailable("Requested single release is not available on this endpoint")
        if request.args.get("collection"):
            raise ValueError("Single release has no named collections")
        return current, {"release_id": current.release_id}

    def browser_title(current, cid, source):
        title = source.get("bibliography", {}).get("title")
        if not title and store:
            identifier = current._aliases[cid, source["doi"]]
            title = publication_titles(current, {identifier}).get(identifier)
        return title or source["doi"]

    def reader_url(pin, cid, unit, **extra):
        params = {**pin, **({"collection": cid} if store else {}),
                  "source_id": unit["citation"]["source_id"], "unit_id": unit["id"], **extra}
        return "/read?" + urlencode(params)

    def document_reader_url(pin, cid, source_id):
        return "/document?" + urlencode({
            **pin, **({"collection": cid} if store else {}), "source_id": source_id})

    def document_page():
        current, pin = browser_snapshot({"source_id"})
        cid = request.args.get("collection", "")
        if store:
            if cid not in current.snapshots:
                raise releases.AccessDeniedError("Select one authorized evidence collection")
            evidence = current.snapshots[cid]
            if collections.is_catalog(evidence):
                raise ValueError("Metadata catalogs do not contain source text")
        else:
            evidence = current
        source_id = request.args.get("source_id", "")
        contracts.request("get_source_document", {"source_id": source_id})
        units = evidence.document_units(source_id)
        canonical = document_reader_url(pin, cid, source_id)
        if not request.args.get("snapshot_id" if store else "release_id"):
            return redirect(canonical)
        source = evidence._lookup("sources", source_id)
        title = browser_title(current, cid, source)
        citation = (f"{title}. Publication: {source['doi']}. Source: {source_id}; "
                    f"SHA-256: {source['sha256']}. "
                    + (f"Collection: {cid}; registry snapshot: {current.release_id}; " if store else "")
                    + f"Evidence release: {evidence.release_id}. "
                    + request.url_root.rstrip("/") + canonical)
        navigation, text, warnings = [], [], []
        for index, unit in enumerate(units):
            location = quality_location(unit["citation"]["locator"])
            navigation.append(f'<a href="#document-page-{index}">{escape(location)}</a>')
            text.append(f'<span id="document-page-{index}">{escape(unit["text"])}</span>')
            warnings.append(
                f'<section><h4>{escape(location)}</h4>'
                f'<p><a href="{escape(reader_url(pin, cid, unit), quote=True)}">Read and cite this page</a></p>'
                + source_warnings(unit)
                + ("<p><strong>The stored extraction itself is marked incomplete.</strong></p>" if unit["truncated"] else "")
                + ("<p>No text retained at this location. Inspect the original; this does not prove it is blank.</p>"
                   if not unit["text"] else "") + "</section>")
        body = (f'<h3>{escape(title)}</h3>'
                + help_note("Reading a whole document", "<p>All retained PDF pages in one continuous view. "
                "Two newlines separate pages; text within each page is unchanged. Headers, footers, split words "
                "and missing text are not automatically repaired. This is extracted text, not the original PDF "
                "or proof of complete extraction. Use page links for exact citations and warnings.</p>")
                + ("<p><strong>This document includes OCR transcription; compare with the original.</strong></p>"
                   if any("ocr" in " ".join(unit["caveats"]).lower() for unit in units) else "")
                + ("<p><strong>Some stored page extraction is marked incomplete.</strong></p>"
                   if any(unit["truncated"] for unit in units) else "")
                + '<nav aria-label="Document pages">' + " ".join(navigation) + "</nav>"
                + "<details><summary>Page citations and extraction warnings</summary>"
                + "<ul>" + "".join(f"<li>{escape(caveat)}</li>" for caveat in evidence._bundle["caveats"])
                + "</ul>" + "".join(warnings) + "</details>"
                + '<pre class="reading" id="document-text">' + "\n\n".join(text) + "</pre>"
                + "<details><summary>Copy document citation</summary>"
                + copy_field("citation", "Citation and current link" if current_store else "Citation and stable link", citation)
                + '<p id="copy-status" role="status" aria-live="polite"></p></details>')
        return page("Read whole document", body, reader_script=True)

    def source_warnings(record):
        ocr = "ocr" in " ".join(record["caveats"]).lower()
        return (("<p><strong>OCR transcription — compare with original; recognition can contain errors.</strong></p>" if ocr else "")
                + "<details><summary>Extraction warnings and provenance</summary><ul>"
                + "".join(f"<li>{escape(value)}</li>" for value in record["caveats"])
                + "</ul><p>Human verification: " + escape(record["human_verification"])
                + ". Machine text is not scientific approval.</p></details>")

    def search_page():
        current, pin = browser_snapshot({"query", "offset", "relationship"})
        offset = int(request.args.get("offset", "0"))
        query = request.args.get("query", "")
        cid = request.args.get("collection", "all" if store else "")
        relationship = request.args.get("relationship", "")
        relationships = (("", "All papers"), ("core", "Core papers"),
                         ("background", "References"), ("impact", "Citing papers"))
        if relationship not in dict(relationships) or (relationship and not project_root):
            raise ValueError("Invalid project search scope")
        scope, choices = {}, ""
        if store:
            evidence_ids = [key for key, value in current.snapshots.items() if not collections.is_catalog(value)]
            if cid != "all" and cid not in evidence_ids:
                raise releases.AccessDeniedError("Choose an authorized evidence collection, not a metadata catalog")
            scope = {"snapshot_id": current.release_id, "collections": evidence_ids if cid == "all" else [cid]}
            if not scope["collections"]:
                raise ValueError("No evidence collections available")
            if project_root:
                if "core" not in evidence_ids:
                    raise releases.AccessDeniedError("Project evidence collection is not authorized")
                scope["collections"] = ["core"]
                choices = '<label>Search in <select name="relationship">' + "".join(
                    f'<option value="{key}"{" selected" if relationship == key else ""}>{label}</option>'
                    for key, label in relationships) + "</select></label>"
            else:
                choices = '<label>Collection <select name="collection"><option value="all">All evidence collections</option>'
                choices += "".join(f'<option value="{escape(key, quote=True)}"{" selected" if cid == key else ""}>'
                                   f'{escape(current.entries[key]["title"])}</option>' for key in evidence_ids) + "</select></label>"
        if offset < 0 or offset > retrieval.MAX_OFFSET or (offset and not query):
            raise ValueError("Invalid search offset")
        if offset and not request.args.get("snapshot_id" if store else "release_id"):
            raise ValueError("Pagination requires a pinned snapshot")
        body = ('<form method="get" class="hero-search" role="search"><label for="search-query">Words or phrase</label>'
                '<div class="input-row"><input id="search-query" name="query" type="search" required autofocus '
                f'value="{escape(query, quote=True)}"> {choices}<button>Search</button></div></form>'
                + help_note("Searching evidence", '<p>Keyword search of retained extracted text, not an AI answer or semantic search. '
                "Metadata-only publications are not searched as full text. No match does not prove there is no evidence.</p>"
                "<p>OCR and extraction warnings remain attached to results.</p>"
                + ("<p>Scopes use current core membership and saved discovery relationships. "
                   "References are papers cited by Core papers; Citing papers are papers that cite Core papers. "
                   "A paper can match both directions, including core papers linked to other core papers. "
                   "Only attached, extracted text is searched.</p>" if project_root else "")))
        if "query" not in request.args:
            return page("Search evidence", body + '<p class="empty-state">Enter words from a topic or passage to begin.</p>')
        arguments = {**scope, "query": query, "offset": offset, "limit": 5}
        if project_root and relationship:
            from .build import project_index
            papers = {collections.publication(row["doi"]) for row in
                      project_index.library_page(project_root, relationship=relationship, select_all=True,
                                                 current_store=current_store)["rows"]
                      if row["doi"]}
            selected = contracts.request("search_evidence", arguments)
            result, references = current._search(scope["collections"], selected, papers=papers)
            response = {"result": result, "collection_context": {"evidence_refs": references}}
        else:
            response = current.call("search_evidence", arguments)
        refs = response.get("collection_context", {}).get("evidence_refs", [])
        for index, result in enumerate(response["result"]["items"]):
            matches = [ref for ref in refs if ref["result_index"] == index] if store else [None]
            representative = matches[0]
            result_cid = representative["collection_id"] if store else ""
            evidence = current.snapshots[result_cid] if store else current
            source = next(source for source in evidence._bundle["sources"]
                          if source["id"] == result["citation"]["source_id"])
            body += ('<article><h3 class="hit-title">' + escape(browser_title(current, result_cid, source)) + "</h3>"
                     f'<p class="meta"><span class="chip">{escape(quality_document(source["id"].rsplit(":", 1)[-1]))}</span> '
                     f"{escape(passage_location(result['citation'], result.get('passage_context')))} "
                     f"<code>{escape(source['doi'])}</code></p>"
                     + (f'<h4>{escape(result["exact_evidence"]["label"])}</h4>'
                        '<div class="paper-clear-text markdown">'
                        + clear_text_html(result["exact_evidence"]["text"]) + '</div>'
                        if "exact_evidence" in result else f"<blockquote>{highlight(result['snippet'], query)}</blockquote>")
                     + source_warnings(result) + '<p class="actions">')
            for ref in matches:
                member_cid = ref["collection_id"] if store else ""
                unit = current.snapshots[member_cid]._lookup("units", ref["record_id"]) if store else result
                body += (f'<a class="button secondary" href="{escape(reader_url(pin, member_cid, unit), quote=True)}">Read source context'
                         + (f" ({escape(current.entries[member_cid]['title'])})" if store and not project_root else "") + "</a> ")
            body += "</p></article>"
        if not response["result"]["items"]:
            body += ('<p class="empty-state">No matching retained passages. Try fewer or different words, or another '
                     + ("search scope" if project_root else "collection") + '. This is not proof of no evidence.</p>')
        params = {**pin, "query": query, **({"relationship": relationship} if project_root else
                                        {"collection": cid} if store else {})}
        if current_store:
            body += ('<p>Reader links identify the current published evidence. They stop working when '
                     'published evidence changes; start a new search for the latest version.</p>')
        body += '<nav class="pager">'
        for position, label in ((max(0, offset - 5) if offset else None, "Previous results"),
                                (response["result"]["next_offset"], "Next results")):
            if position is not None:
                body += f'<a href="/search?{escape(urlencode({**params, "offset": position}), quote=True)}">{label}</a> '
        return page("Search evidence", body + "</nav>")

    def read_page():
        current, pin = browser_snapshot({"unit_id", "source_id", "offset"})
        cid = request.args.get("collection", "")
        if store:
            if cid not in current.snapshots:
                raise releases.AccessDeniedError("Select one authorized evidence collection")
            evidence = current.snapshots[cid]
            if collections.is_catalog(evidence):
                raise ValueError("Metadata catalogs do not contain source text")
        else:
            evidence = current
        unit_id = request.args.get("unit_id", "")
        contracts.request("get_source_context", {"unit_id": unit_id})
        offset = int(request.args.get("offset", "0"))
        context = evidence.source_context(unit_id, offset=offset)
        unit = context["record"]
        source_id = unit["citation"]["source_id"]
        if request.args.get("source_id", source_id) != source_id:
            raise retrieval.NotFoundError("Source and unit do not match")
        canonical = reader_url(pin, cid, unit, offset=offset)
        if not request.args.get("snapshot_id" if store else "release_id") or "source_id" not in request.args:
            return redirect(canonical)
        source = next(source for source in evidence._bundle["sources"] if source["id"] == source_id)
        title = browser_title(current, cid, source)
        location = passage_location(unit["citation"], unit.get("passage_context"))
        role = quality_document(source_id.rsplit(":", 1)[-1])
        absolute_url = request.url_root.rstrip("/") + canonical
        citation = (f"{title}. {role}; {location}. Publication: {source['doi']}. "
                    f"Source: {source_id}; unit: {unit_id}; SHA-256: {source['sha256']}. "
                    + (f"Collection: {cid}; registry snapshot: {current.release_id}; " if store else "")
                    + f"Evidence release: {evidence.release_id}. Retained text characters "
                    f"{offset + 1 if context['total_characters'] else 0}–{offset + len(unit['text'])} "
                    f"of {context['total_characters']}. {absolute_url}")
        excerpt = unit["text"] + "\n\n" + citation
        body = (f'<div class="reader-head"><h3>{escape(title)}</h3>'
                f'<p class="meta"><span class="chip">{escape(role)}</span> {escape(location)}</p>'
                '</div>'
                + help_note("Reading extracted text", '<p>This is retained extracted text, not an AI interpretation. Original documents are accessed externally. '
                "OCR labels, warnings and empty locations are preserved; retained text may not capture every feature of the original.</p>")
                + source_warnings(unit)
                + "<h3>Retained text</h3>"
                + (f'<pre class="reading">{escape(unit["text"])}</pre>' if unit["text"] else
                   "<p>No text retained at this location. Inspect the original; this does not prove it is blank.</p>")
                + f'<p class="meta">Showing {len(unit["text"])} of {context["total_characters"]} retained characters, starting at offset {offset}.</p>')
        if evidence._lookup("units", unit_id)["truncated"]:
            body += "<p><strong>The stored extraction itself is marked incomplete.</strong></p>"
        body += '<nav class="pager">'
        for position, label in ((max(0, offset - 2048) if offset else None, "Previous text slice"),
                                (context["next_offset"], "Next text slice")):
            if position is not None:
                body += f'<a href="{escape(reader_url(pin, cid, unit, offset=position), quote=True)}">{label}</a> '
        units = sorted(evidence.source_units(source_id), key=quality_order)
        spans = unit.get("passage_context", {}).get("source_spans", [])
        source_ids = {span["unit_id"] for span in spans} if spans else {unit_id}
        positions = [index for index, item in enumerate(units) if item["id"] in source_ids]
        if not positions or len(positions) != len(source_ids):
            raise releases.ReleaseError("Reader passage refers to missing source locations")
        for adjacent, label in ((min(positions) - 1, "Previous retained location"),
                                (max(positions) + 1, "Next retained location")):
            if 0 <= adjacent < len(units):
                body += f'<a href="{escape(reader_url(pin, cid, units[adjacent]), quote=True)}">{label}</a> '
        body += '</nav>'
        if source["format"] == "pdf":
            body += (f'<p><a class="button secondary" href="{escape(document_reader_url(pin, cid, source_id), quote=True)}">'
                     'Read whole document</a> - all retained pages in one continuous view.</p>')
        if project_root and cid == "core":
            page_id = units[min(positions)]["id"]
            body += (f'<p><a href="{escape(paper_url(collections.publication(source["doi"])) + "#" + page_id, quote=True)}">'
                     'View and correct this page in the active evidence version</a></p>')
        body += '<details><summary>Copy citation and excerpt</summary>'
        body += help_note("Copying citations", "<p>These fields are selectable even if clipboard access is unavailable. "
                              "The excerpt includes only this text slice; follow Next text slice to read more.</p>")
        for key, label, value in (("citation", "Citation and current link" if current_store else "Citation and stable link", citation),
                                  ("excerpt", "Cited excerpt", excerpt)):
            body += copy_field(key, label, value)
        body += '<p id="copy-status" role="status" aria-live="polite"></p></details>'
        article_url = publication_url(source["doi"])
        if article_url:
            body += f'<p><a href="{escape(article_url, quote=True)}" rel="noreferrer">Open publication source</a> — Find supplements in the article supporting information.</p>'
        else:
            body += "<p>No DOI/PMID article link recorded; locate the publication by title.</p>"
        acquired_url = successful_supplement_links(data_root).get((collections.publication(source["doi"]), source["sha256"]))
        document_url = acquired_url or source.get("bibliography", {}).get("acquired_from") or source["url"]
        if document_url and urlsplit(document_url).scheme in {"http", "https"}:
            body += (f'<p><a href="{escape(document_url, quote=True)}" rel="noreferrer">'
                     + ("Open successfully acquired document" if acquired_url else "Try recorded document link")
                     + "</a> — External publisher/repository link; access may change. Not revalidated by opening this reader.</p>")
        else:
            body += "<p>No external document link recorded. Original files are not hosted here.</p>"
        return page("Read source context", body, reader_script=True)

    def reader_script():
        return Response(READER_SCRIPT, mimetype="text/javascript")

    def quality_page(error=None, status_code=200):
        if store and not current_store and store.public_quality_root is not None:
            raise releases.AccessDeniedError("Operator quality pages are development-only")
        if set(request.args) - {"collection", "snapshot_id", "finding", "offset", "text_offset", "show", "kind", "unit_id", "unit_offset", "notice"}:
            raise ValueError("Unknown quality parameter")
        if current_store:
            current, _ = project_current_store.editorial_collection(current_store)
            if not error and request.args.get("snapshot_id") and request.args["snapshot_id"] != current.release_id:
                raise collections.SnapshotUnavailable("Editorial drafts changed; reload Data quality")
        elif project_root:
            from .build import project_text
            workspace = project_text.editorial_store(project_root)
            current = (workspace.load(request.args["snapshot_id"]) if request.args.get("snapshot_id")
                       else workspace.current())
        else:
            current = snapshot(request)
        cid = request.args.get("collection", "")
        offset = int(request.args.get("offset", "0"))
        text_offset = int(request.args.get("text_offset", "0"))
        if offset < 0 or text_offset < 0 or offset > retrieval.MAX_OFFSET:
            raise ValueError("Invalid quality pagination")
        show = request.args.get("show", "pending")
        if show not in {"pending", "all"}:
            raise ValueError("Invalid quality filter")
        if store:
            visible = {key: value for key, value in current.snapshots.items() if not collections.is_catalog(value)}
            if not cid:
                cid = next(iter(visible), "")
            if cid not in visible:
                raise releases.AccessDeniedError("Select an authorized evidence collection")
            evidence = visible[cid]
            options = "".join(f'<option value="{escape(key, quote=True)}"'
                              f'{" selected" if key == cid else ""}>{escape(key)}</option>'
                              for key in visible)
            form = f'<label>Collection <select name="collection">{options}</select></label> '
        else:
            if cid:
                raise ValueError("Single release has no named collections")
            evidence, form = current, ""
        report = quality.report(evidence, quality_root)
        if store:
            titles = publication_titles(current, {
                current._aliases[cid, finding["publication_id"]] for finding in report["findings"] if not finding["title"]})
            for finding in report["findings"]:
                if not finding["title"]:
                    finding["title"] = titles.get(current._aliases[cid, finding["publication_id"]])
        params = {"snapshot_id": current.release_id, "collection": cid} if store else {}
        counts = Counter(item["code"] for item in report["findings"] if not item["resolved"])
        kind = request.args.get("kind", "")
        kinds = sorted({item["code"] for item in report["findings"]})
        if kind and kind not in kinds:
            raise ValueError("Unknown quality finding kind")
        kind_options = '<option value="">All kinds</option>' + "".join(
            f'<option value="{escape(code, quote=True)}"{" selected" if kind == code else ""}>'
            f'{escape(QUALITY_LABELS[code])} ({counts[code]} pending)</option>' for code in kinds)
        form = ('<form method="get" class="filters">' + form
                + f'<label>Finding <select name="kind">{kind_options}</select></label> '
                + ('<input type="hidden" name="show" value="all">' if show == "all" else "")
                + '<button>Show</button></form>')

        def href(extra):
            return "/quality?" + escape(urlencode({**params, **extra}), quote=True)

        def link(extra, label):
            return f'<a href="{href(extra)}">{label}</a>'

        readiness = "Ready for operator approval" if report["ready"] else "Public readiness: Not ready"
        status_line = (f'<p class="quality-status"><span class="badge {"ok" if report["ready"] else "warn"}">'
                       f"{readiness}</span> {report['blockers']} unresolved findings; {report['sources']} source "
                       f"documents; {report['units']} retained text units.</p>")
        selected = request.args.get("finding")
        if error and not any(item["id"] == selected for item in report["findings"]):
            selected = None
        if selected:
            back = {key: value for key, value in (("show", show), ("kind", kind)) if value and value != "pending"}
            body = (f'<p class="back-link"><a href="{href(back)}">&larr; Back to findings</a></p>' + status_line)
        else:
            tab = lambda value, label: (f'<a href="{href({"show": value} if value == "all" else {})}"'
                                        + (' aria-current="page"' if show == value else "") + f">{label}</a>")
            chips = "".join(
                f'<li><a class="kind-chip{" active" if kind == code else ""}" '
                f'href="{href({"kind": code, **({"show": "all"} if show == "all" else {})})}">'
                f"{escape(QUALITY_LABELS[code])}: {count} pending</a></li>"
                for code, count in sorted(counts.items()))
            if chips and kind:
                chips = (f'<li><a class="kind-chip" href="{href({"show": "all"} if show == "all" else {})}">'
                         "&times; All kinds</a></li>" + chips)
            body = (status_line
                    + '<div class="tabs" role="group" aria-label="Findings shown">'
                    + tab("pending", "Pending findings") + tab("all", "All findings (including reviewed)") + "</div>"
                    + (f'<ul class="kind-chips" aria-label="Pending by kind">{chips}</ul>' if chips else "")
                    + form
                    + '<details class="notes"><summary>How this report works</summary>'
                    "<p>Development operator view. All existing evidence remains available here; "
                    "this report does not publish or hide documents. Metadata-only/unacquired publications are not "
                    "missing-text defects in these acquired source documents.</p>"
                    "<p>Pending tasks include routine comparisons, not only detected errors. "
                    "A completeness review is assigned to every document; it does not mean that document is broken.</p>"
                    f"<p>{escape(report['limitation'])}</p>"
                    "<p>Open a finding to build its location inventory, record a comparison, report an error, "
                    "or edit extracted data. "
                    "Reviews require comparison with the original; known errors must be repaired, not waived. "
                    "Original files are accessed at their publication source, never served here.</p></details>")
            if current_store:
                body += ('<p>Reviews and inventories are stored separately in this current-state store; '
                         'records present at preparation may have been copied from the normal project. '
                         'The two sets do not synchronize. '
                         'Back up this store’s quality directory separately from paper-state exports.</p>')
        if selected:
            finding = next((item for item in report["findings"] if item["id"] == selected), None)
            if finding is None:
                raise retrieval.NotFoundError("Unknown or stale quality finding")
            body += f"<h3>{escape(finding['title'] or finding['publication_id'])}</h3>"
            status, reason, instructions = quality_guidance(finding)
            body += (f'<p class="meta"><span class="badge {"ok" if finding["resolved"] else "warn"}">'
                     f"{escape(QUALITY_LABELS[finding['code']])}</span> "
                     f'<span class="chip">{escape(quality_document(finding["document_role"]))}</span> '
                     f"{escape(quality_location(finding['locator']))}</p>"
                     f"<h3>Why this is flagged</h3><p><strong>{escape(status)}</strong> {escape(reason)}</p>"
                     f"<h3>What to do</h3><p>{escape(instructions)}</p>")
            if finding["resolved"]:
                review = finding["review"]
                body += (f"<p><strong>Review recorded:</strong> {escape(review['reviewer'])}, "
                         f"{escape(review['at'])}. {escape(review['note'])}</p>")
            article_url = publication_url(finding["publication_id"])
            file_url = finding["source_url"]
            acquired_url = successful_supplement_links(data_root).get(
                (collections.publication(finding["publication_id"]), finding["source_sha256"]))
            if article_url:
                body += (f'<p><a href="{escape(article_url, quote=True)}" rel="noreferrer">Open publication source</a>'
                         " — Article record. For a supplement, use the article's Supplementary information "
                         "or Supporting information section.</p>")
            else:
                body += "<p>No DOI or PMID publication link is available; locate the publication by title.</p>"
            if acquired_url:
                body += (f'<p><a href="{escape(acquired_url, quote=True)}" rel="noreferrer">'
                         "Open successfully acquired document</a> — This URL was recorded as the successful download "
                         "for this exact source checksum, not just a discovered candidate. "
                         "It worked at acquisition; publisher access may change. If it fails now, use the article page above.</p>")
            elif file_url and urlsplit(file_url).scheme in {"http", "https"}:
                body += (f'<p><a href="{escape(file_url, quote=True)}" rel="noreferrer">Try recorded document link</a>'
                         " — This is the retained acquisition/source URL, not a verified working link. "
                         "Publisher file links can expire or be blocked. If it fails, use the publication page above "
                         "and locate the main paper or supplement there.</p>")
            units = sorted(evidence.source_units(finding["source_id"]), key=quality_order)
            expected = quality._inventory(quality_root, next(
                source for source in evidence._bundle["sources"] if source["id"] == finding["source_id"]))
            body += f"<p>This source has {len(units)} retained locations"
            body += (f"; {len(expected['locators'])} expected original locations.</p>" if expected else
                     "; expected original locations are not yet inventoried.</p>")
            if finding["unit_id"]:
                unit_id = finding["unit_id"]
            else:
                unit_id = request.args.get("unit_id")
                unit_offset = int(request.args.get("unit_offset", "0"))
                if not 0 <= unit_offset <= retrieval.MAX_OFFSET:
                    raise ValueError("Invalid unit pagination")
                if unit_id and not any(unit["id"] == unit_id for unit in units):
                    raise retrieval.NotFoundError("Unit does not belong to this source")
                body += "<h3>Inspect retained source locations</h3><p>In document order. "
                body += "Select a location to read its text; previews help locate it in the original.</p><ul>"
                for unit in units[unit_offset:unit_offset + 25]:
                    preview = evidence.source_context(unit["id"], limit=160)["record"]["text"]
                    body += "<li>" + link({"finding": selected, "unit_id": unit["id"]},
                                         escape(quality_location(unit["citation"]["locator"]))) + " — " + escape(
                                             preview.strip() or "No text extracted; inspect original for figures or missing content.") + "</li>"
                body += "</ul>"
                if unit_offset:
                    body += link({"finding": selected, "unit_offset": max(0, unit_offset - 25)}, "Previous locations")
                if unit_offset + 25 < len(units):
                    body += " | " + link({"finding": selected, "unit_offset": unit_offset + 25}, "Next locations")
            if unit_id:
                replaced = not any(unit["id"] == unit_id for unit in units)
                context = evidence.source_context(unit_id, offset=text_offset, include_replaced=replaced)
                body += "<h3>Retained text (compare with the original)</h3>"
                if replaced:
                    body += ("<p>This is the retained page extraction, not the current document transcription "
                             "used for retrieval.</p>")
                body += (f"<pre>{escape(context['record']['text'])}</pre>" if context["total_characters"] else
                         "<p><strong>No text was extracted at this location.</strong> There is nothing to compare here "
                         "until you open the original. Use the neighbouring text below to locate it.</p>")
                if context["record"]["caveats"]:
                    body += "<h4>Recorded extraction warnings and provenance</h4><ul>" + "".join(
                        f"<li>{escape(warning)}</li>" for warning in context["record"]["caveats"]) + "</ul>"
                if context["next_offset"] is not None:
                    body += link({"finding": selected, "unit_id": unit_id, "text_offset": context["next_offset"]}, "Next text slice")
                if text_offset:
                    body += " | " + link({"finding": selected, "unit_id": unit_id}, "Start of text")
            else:
                body += ("<p>This is a whole-document task: inspect the locations above.</p>" if finding["locator"] is None else
                         "<p>This original location has no retained unit. Inspect it at the publication source.</p>")
            if finding["locator"] is not None:
                target_order = quality_order({"id": "", "citation": {"locator": finding["locator"]}})
                neighbours = [unit for unit in units if unit["id"] != finding["unit_id"]]
                before = [unit for unit in neighbours if quality_order(unit) < target_order]
                after = [unit for unit in neighbours if quality_order(unit) > target_order]
                nearby = before[-1:] + after[:1]
                if nearby:
                    body += "<h3>Neighbouring text — find this location in the original</h3>"
                    for unit in nearby:
                        preview = evidence.source_context(unit["id"], limit=400)["record"]["text"]
                        body += (f"<p><strong>{escape(quality_location(unit['citation']['locator']))}</strong></p>"
                                 f"<blockquote>{escape(preview.strip() or 'No text extracted at this neighbouring location.')}</blockquote>")
            body += "<h3>Take action</h3>"

            def action_form(action, content, button, *, upload=False):
                fields = {"token": provide_token, "snapshot_id": current.release_id,
                          "finding_id": selected, "unit_id": unit_id or "", "action": action}
                return (f'<form method="post" action="{href({"finding": selected, **({"unit_id": unit_id} if unit_id else {})})}"'
                        + (' enctype="multipart/form-data"' if upload else "") + '>'
                        + "".join(f'<input type="hidden" name="{key}" value="{escape(value, quote=True)}">'
                                  for key, value in fields.items())
                        + content + f'<button>{escape(button)}</button></form>')

            if finding["code"] == "inventory_missing":
                body += ('<section class="panel"><h4>Build location inventory</h4>'
                         '<p>Use the stored original, or select your original file. Its checksum must match '
                         'this source. Inventory counts locations; it does not verify extracted text.</p>'
                         + action_form("inventory",
                             '<label>Original file (optional if stored locally) '
                             '<input type="file" name="original" accept=".pdf,.docx,.xlsx"></label>',
                             "Build location inventory", upload=True) + '</section>')
            operator_fields = (
                '<label>Reviewer <input name="reviewer" required maxlength="200" value="'
                + escape(request.form.get("reviewer", ""), quote=True) + '"></label>'
                '<label>Comparison or problem note <textarea name="note" required maxlength="2000">'
                + escape(request.form.get("note", "")) + '</textarea></label>')
            if finding["allowed_decisions"] and not finding["resolved"]:
                decisions = {"verified": "Text or document coverage is correct",
                             "verified_blank": "Original PDF page is genuinely blank",
                             "verified_nontext": "Original location contains no transcribable text"}
                body += ('<section class="panel"><h4>Record comparison</h4>'
                         + action_form("review", operator_fields
                             + '<label>Result <select name="decision">'
                             + "".join(f'<option value="{decision}">{decisions[decision]}</option>'
                                       for decision in finding["allowed_decisions"]) + '</select></label>'
                             + '<label><input type="checkbox" name="checked" value="yes" required> '
                             'I compared this location or whole document with the original. '
                             'I am not waiving a known error.</label>', "Record comparison") + '</section>')
            if unit_id:
                body += ('<details><summary>Report an extraction error</summary>'
                         '<p>The reported error remains a blocker until corrected in a new evidence version.</p>'
                         + action_form("problem", operator_fields, "Report error") + '</details>')
            if project_root and cid == "core":
                has_document = any(unit["citation"]["locator"]["kind"] == "pdf_document" for unit in units)
                if unit_id:
                    body += ('<p><a class="button" href="'
                             + escape(paper_url(collections.publication(finding["publication_id"])) + "&"
                                      + urlencode({"unit_id": unit_id, "mode": "edit",
                                                   "scope": "document_plain" if has_document else "page"}), quote=True)
                             + '#page-editor">Edit extracted data</a></p>')
                elif finding["code"] == "missing_unit" and not has_document:
                    body += ('<details><summary>Add missing page text</summary>'
                             '<p>Enter the complete transcription after comparing with the original PDF. '
                             + ('Saving changes the draft only; publish separately to update AI evidence.</p>'
                                if current_store else
                                'Saving creates and activates a new version, preserving previous evidence.</p>')
                             + action_form("repair", operator_fields
                                 + '<label>Complete page text <textarea name="text" required maxlength="1000000">'
                                 + escape(request.form.get("text", "")) + '</textarea></label>'
                                 '<label><input type="checkbox" name="checked" value="yes" required> '
                                 'I checked this transcription against the original PDF and want to save it.</label>',
                                 "Save missing page") + '</details>')
                elif finding["code"] == "missing_unit":
                    body += ('<p>Correct missing text in the whole-document editor; retained page units '
                             'are no longer editable.</p>')
            elif unit_id or finding["code"] == "missing_unit":
                body += '<p>Text editing is available in private project libraries.</p>'
            body += "<details><summary>Technical identifiers (for troubleshooting)</summary><dl>" + "".join(
                f"<dt>{escape(key)}</dt><dd>{escape(json.dumps(value, ensure_ascii=False))}</dd>"
                for key, value in finding.items()) + "</dl></details>"
        else:
            rank = {code: position for position, code in enumerate(QUALITY_LABELS)}
            findings = sorted((item for item in report["findings"]
                               if (show == "all" or not item["resolved"]) and (not kind or item["code"] == kind)),
                              key=lambda item: (rank.get(item["code"], len(rank)), item["resolved"],
                                                (item["title"] or item["publication_id"]).casefold()))
            generic = {"coverage_review", "missing_text", "missing_unit", "ocr_review", "inventory_missing"}
            group = None
            for finding in findings[offset:offset + 25]:
                if finding["code"] != group:
                    if group is not None:
                        body += "</ul></section>"
                    group = finding["code"]
                    members = [item for item in findings if item["code"] == group]
                    pending = sum(not item["resolved"] for item in members)
                    tally = f"{pending} pending" + (f", {len(members) - pending} reviewed" if show == "all" and len(members) > pending else "")
                    next_action = next((item["next_action"] for item in members if not item["resolved"]), "")
                    body += ('<section class="finding-group"><div class="group-head">'
                             f"<h3>{escape(QUALITY_LABELS[group])}</h3>"
                             f'<span class="badge {"warn" if pending else "ok"}">{tally}</span></div>'
                             f'<p class="meta"><strong>{escape(quality_guidance(finding)[0])}</strong> '
                             f"{escape(next_action)}</p>"
                             '<ul class="finding-list">')
                state = ""
                if show == "all":
                    state = ('<span class="badge ok">Reviewed</span>' if finding["resolved"]
                             else '<span class="badge warn">Pending</span>')
                detail = ("" if finding["code"] in generic else f"<small>{escape(finding['message'])}</small>")
                body += (f'<li><a class="finding-row" href="{href({"finding": finding["id"], **({"show": "all"} if show == "all" else {}), **({"kind": kind} if kind else {})})}">'
                         f'<span class="finding-main"><strong>{escape(finding["title"] or finding["publication_id"])}</strong>'
                         f'<span class="meta"><span class="chip">{escape(quality_document(finding["document_role"]))}</span> '
                         f"{escape(quality_location(finding['locator']))}</span>{detail}</span>{state}</a></li>")
            if group is not None:
                body += "</ul></section>"
            if not findings:
                body += ('<p class="empty-state">' + ("No pending findings." if show == "pending" else
                                                      "No findings in this selection.") + "</p>")
            elif len(findings) > 25:
                body += (f'<p class="meta">Showing {offset + 1}–{min(offset + 25, len(findings))} '
                         f"of {len(findings)} findings.</p>")
            body += '<nav class="pager">'
            if offset:
                body += link({"offset": max(0, offset - 25), "show": show, "kind": kind}, "Previous")
            if offset + 25 < len(findings):
                body += link({"offset": offset + 25, "show": show, "kind": kind}, "Next")
            body += "</nav>"
        notices = {
            "review": "Comparison recorded. This does not imply scientific validation.",
            "problem": "Extraction error recorded; it remains a blocker until corrected.",
            "inventory": "Location inventory saved. Text still needs comparison with the original.",
            "repair": ("Missing page saved in the draft. Publish separately to update AI evidence."
                       if current_store else
                       "Missing page saved in a new evidence version. Previous evidence is preserved."),
        }
        notice = request.args.get("notice", "")
        if notice and notice not in notices:
            raise ValueError("Unknown quality notice")
        if notice:
            body = f'<p role="status">{notices[notice]}</p>' + body
        if error:
            body = f'<p role="alert">{escape(error)}</p>' + body
        response = page("Data quality", body)
        response.status_code = status_code
        return response

    def quality_action():
        if store and not current_store and store.public_quality_root is not None:
            raise releases.AccessDeniedError("Operator quality actions are development-only")
        if not hmac.compare_digest(request.form.get("token", ""), provide_token):
            return Response("Quality form expired; reload the page.", status=403, mimetype="text/plain")
        try:
            if current_store:
                from .build import literature_update
            with discovery_lock, (literature_update.writer_lock(current_store) if current_store else nullcontext()):
                require_idle_project()
                revisions = None
                if current_store:
                    current, revisions = project_current_store.editorial_collection(current_store)
                elif project_root:
                    from .build import project_text
                    current = project_text.editorial_store(project_root).current()
                else:
                    current = store.current() if store else pinned
                if request.form.get("snapshot_id") != current.release_id:
                    raise ValueError("Evidence changed; reload Data quality before recording a result")
                cid = request.args.get("collection", "")
                if store:
                    if cid not in current.snapshots or collections.is_catalog(current.snapshots[cid]):
                        raise releases.AccessDeniedError("Select an authorized evidence collection")
                    evidence = current.snapshots[cid]
                else:
                    if cid:
                        raise ValueError("Single release has no named collections")
                    evidence = current
                finding = next((item for item in quality.report(evidence, quality_root)["findings"]
                                if item["id"] == request.form.get("finding_id")), None)
                if finding is None:
                    raise ValueError("Finding changed; reload Data quality")
                unit_id = request.form.get("unit_id", "")
                if unit_id and (not any(unit["id"] == unit_id for unit in evidence.source_units(finding["source_id"]))
                                or finding["unit_id"] and finding["unit_id"] != unit_id):
                    raise ValueError("Select a retained location belonging to this finding")
                action = request.form.get("action")
                reviewer, note = request.form.get("reviewer", "").strip(), request.form.get("note", "").strip()
                if action in {"review", "problem", "repair"}:
                    if len(reviewer) > 200 or len(note) > 2000:
                        raise ValueError("Reviewer and note exceed their length limits")
                    quality._operator(reviewer, note)
                if action == "review":
                    if request.form.get("checked") != "yes":
                        raise ValueError("Confirm that you compared with the original before recording a review")
                    quality.review(evidence, quality_root, finding["id"], request.form.get("decision", ""),
                                   reviewer, note)
                elif action == "problem":
                    if not unit_id:
                        raise ValueError("Select a retained location before reporting an error")
                    quality.problem(evidence, quality_root, unit_id, reviewer, note)
                elif action == "inventory":
                    if finding["code"] != "inventory_missing":
                        raise ValueError("This finding does not need a location inventory")
                    from .build.quality_inventory import expected_locations
                    from tempfile import TemporaryDirectory
                    source = next(item for item in evidence._bundle["sources"] if item["id"] == finding["source_id"])
                    with TemporaryDirectory(prefix="quality-original-") as folder:
                        upload = request.files.get("original")
                        if upload and upload.filename:
                            path = Path(folder) / ("original." + source["format"])
                            upload.save(path)
                        elif project_root:
                            name = source["sha256"] + "." + source["format"]
                            if not (project_root / "papers" / name).is_file():
                                raise ValueError("Stored original is unavailable; select your original file")
                            path = releases.safe_file(project_root / "papers", name)
                        else:
                            raise ValueError("Select the original file to build its inventory")
                        if catalog.file_digest(path) != source["sha256"]:
                            raise ValueError("Original checksum does not match this source; inventory was not saved")
                        locators = expected_locations(path, source["format"])
                        if catalog.file_digest(path) != source["sha256"]:
                            raise ValueError("Original changed during inventory; inventory was not saved")
                        quality.inventory(quality_root, source, locators)
                elif action == "repair":
                    if not project_root or cid != "core" or finding["code"] != "missing_unit":
                        raise ValueError("Select a missing page in a private project library")
                    if request.form.get("checked") != "yes":
                        raise ValueError("Confirm that the missing-page transcription was checked against the PDF")
                    from .build import project_edit
                    source = next(item for item in evidence._bundle["sources"] if item["id"] == finding["source_id"])
                    bibliography = source.get("bibliography") or {}
                    arguments = dict(source_id=source["id"], unit_id=None, missing_locator=finding["locator"],
                        text=request.form.get("text", ""),
                        bibliography={key: bibliography.get(key) or "" for key in project_edit.BIB_FIELDS},
                        source_url=source["url"] or "", tables=[], reviewer=reviewer, reason=note)
                    if current_store:
                        current_paper_edit("save", revision=revisions[source["id"]], **arguments)
                    else:
                        project_edit.correct(project_root, snapshot_id=current.release_id,
                                             checked=True, **arguments)
                        store.clear_cache()
                else:
                    raise ValueError("Unknown quality action")
        except releases.AccessDeniedError:
            raise
        except (ValueError, releases.ReleaseError, ValidationError) as error:
            diagnostic("web_quality_rejected", exception_type=type(error).__name__)
            return quality_page(str(error), 400)
        return redirect("/quality?" + urlencode({"collection": cid, "notice": action}), code=303)

    app = Flask(__name__, static_folder=None)
    app.config["CURRENT_STATE_EDITOR"] = bool(current_store)
    app.extensions["citation_discovery"] = discovery_state
    app.extensions["metadata_update"] = metadata_state
    app.extensions["core_purge"] = purge_state
    app.extensions["find_pdf"] = pdf_state
    app.extensions["batch_pdf"] = batch_state
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    for path, endpoint, view in (
            ("/healthz", "health", lambda: jsonify({"status": "ok"})),
            ("/api/<endpoint>", "api", api), ("/", "overview", overview),
            ("/settings", "project_settings", project_settings),
            ("/discovery", "discovery", discovery_page),
            ("/library", "library", library), ("/sources", "sources", sources),
            ("/library/paper", "paper", paper_page),
            ("/library/paper/pdf", "paper_pdf", paper_pdf),
            ("/library/paper/pdf-page", "paper_pdf_image", paper_pdf_image),
            ("/publications", "publications", catalog_page), ("/coverage", "coverage", catalog_page),
            ("/quality", "quality", quality_page),
            ("/search", "search", search_page), ("/read", "read", read_page),
            ("/document", "document", document_page),
            ("/reader.js", "reader_script", reader_script),
            ("/help.js", "help_script", lambda: Response(HELP_SCRIPT, mimetype="text/javascript")),
            ("/appearance.js", "appearance_script", lambda: Response(
                files("research_library").joinpath("assets/appearance.js").read_text(encoding="utf-8"),
                mimetype="text/javascript")),
            ("/settings.js", "settings_script", lambda: Response(SETTINGS_SCRIPT, mimetype="text/javascript")),
            ("/library.js", "library_script", lambda: Response(LIBRARY_SCRIPT, mimetype="text/javascript")),
            ("/paper-editor.js", "paper_editor_script", lambda: Response(
                files("research_library").joinpath("assets/paper-editor.js").read_text(encoding="utf-8"),
                mimetype="text/javascript")),
            ("/rag-editor.js", "rag_editor_script", lambda: Response(
                files("research_library").joinpath("assets/rag-editor.js").read_text(encoding="utf-8"),
                mimetype="text/javascript")),
            ("/paper-editor-licenses.txt", "paper_editor_licenses", lambda: Response(
                files("research_library").joinpath("assets/paper-editor-licenses.txt").read_text(encoding="utf-8"),
                mimetype="text/plain")),
            ("/connect", "connect", connect_page),
            ("/style.css", "stylesheet", stylesheet)):
        app.add_url_rule(path, endpoint, view, methods=["GET"])
    app.add_url_rule("/settings/initialize", "initialize_project", initialize_project, methods=["POST"])
    app.add_url_rule("/settings/reset", "reset_project", reset_project, methods=["POST"])
    app.add_url_rule("/settings/soft-reset", "soft_reset_project", soft_reset_project, methods=["POST"])
    app.add_url_rule("/settings/attach-pdf", "attach_project_pdf", attach_project_pdf, methods=["POST"])
    app.add_url_rule("/settings/find-pdf", "find_project_pdf", find_project_pdf, methods=["POST"])
    app.add_url_rule("/settings/pdf-progress", "pdf_progress", pdf_progress, methods=["GET"])
    app.add_url_rule("/library/batch", "batch_page", batch_page, methods=["GET"])
    app.add_url_rule("/library/batch/confirm", "batch_confirm", lambda: batch_page(confirmation=True), methods=["GET"])
    app.add_url_rule("/library/batch", "batch_action", batch_action, methods=["POST"])
    app.add_url_rule("/library/edit", "edit_paper", edit_paper, methods=["GET"])
    app.add_url_rule("/library/edit", "save_paper_correction", save_paper_correction, methods=["POST"])
    app.add_url_rule("/library/paper/publication", "paper_publication_action",
                     paper_publication_action, methods=["POST"])
    app.add_url_rule("/library/paper/rag", "paper_rag_action", paper_rag_action, methods=["POST"])
    app.add_url_rule("/quality", "quality_action", quality_action, methods=["POST"])
    app.add_url_rule("/discovery", "start_discovery", start_discovery, methods=["POST"])
    app.add_url_rule("/settings/configure-metadata", "configure_project_metadata",
                     configure_project_metadata, methods=["POST"])
    app.add_url_rule("/settings/metadata-progress", "metadata_progress", metadata_progress, methods=["GET"])
    app.add_url_rule("/settings/openalex-key", "save_project_openalex_key",
                     save_project_openalex_key, methods=["POST"])
    app.add_url_rule("/settings/git-markdown", "configure_git_markdown",
                     configure_git_markdown, methods=["POST"])
    app.add_url_rule("/settings/add-papers", "add_project_papers", add_project_papers, methods=["POST"])
    app.add_url_rule("/settings/import-papers", "import_project_papers", add_project_papers, methods=["POST"])
    app.add_url_rule("/settings/purge-preview", "purge_preview", purge_core_paper, methods=["POST"])
    app.add_url_rule("/settings/purge-paper", "purge_core_paper", purge_core_paper, methods=["POST"])
    app.add_url_rule("/settings/purge-progress", "purge_progress", purge_progress, methods=["GET"])
    app.add_url_rule("/library/provide", "provide", provide, methods=["POST"])
    app.config["MAX_CONTENT_LENGTH"] = 65 * 1024 * 1024
    if not current_store and can_provide() and (data_root / "releases/provided-sources/ledger.json").exists():
        from .build import provided_sources
        if provided_sources.pending(data_root):
            start_provider()

    @app.before_request
    def local_boundary():
        host = request.headers.get("host")
        local_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if host not in local_hosts:
            return Response("Untrusted host", status=421, mimetype="text/plain")
        local_origins = {f"http://{local_host}" for local_host in local_hosts}
        origin = request.headers.get("origin")
        if origin is not None and origin not in local_origins:
            return Response("Untrusted origin", status=403, mimetype="text/plain")
        if current_store:
            if request.method == "GET" and request.path == "/":
                return redirect("/library", code=303)
            allowed = {
                "GET": {"/healthz", "/library", "/discovery", "/search", "/sources", "/read", "/document", "/reader.js", "/connect", "/quality",
                        "/settings", "/settings/pdf-progress", "/library/paper", "/library/edit",
                        "/library/batch", "/library/batch/confirm", "/library.js", "/publications", "/coverage",
                        "/settings/metadata-progress",
                        "/library/paper/pdf", "/library/paper/pdf-page", "/style.css", "/appearance.js",
                        "/help.js", "/paper-editor.js", "/rag-editor.js", "/paper-editor-licenses.txt"},
                "POST": {"/library/edit", "/library/paper/publication", "/library/paper/rag", "/library/batch", "/quality",
                         "/settings/add-papers", "/settings/import-papers", "/settings/attach-pdf",
                         "/settings/find-pdf", "/settings/git-markdown", "/settings/openalex-key",
                         "/settings/configure-metadata", "/discovery"},
            }
            if request.path not in allowed.get(request.method, set()) and not (
                    request.method == "GET" and request.endpoint == "api"):
                return Response("Not available in the experimental current-state editor.", status=404,
                                mimetype="text/plain")
        if request.endpoint == "health":
            return None
        pause_batch = (batch_running() and request.path == "/library/batch"
                       and request.method == "POST" and request.form.get("action") == "pause")
        if pdf_running() and request.method != "GET" and not pause_batch:
            return error_response("PDF search is running; retry after it finishes.", "project_busy", 503)
        if purge_running() and request.path not in {"/settings/purge-progress", "/style.css",
                                                    "/appearance.js", "/help.js"}:
            if request.method == "GET" and not request.path.startswith("/api/"):
                return redirect("/settings/purge-progress")
            return error_response("Permanent core-paper removal is running; retry after it finishes.",
                                  "project_busy", 503)

    def error_response(message, code, status):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": {"code": code, "message": message}}), status
        if request.path in {"/search", "/read", "/document"}:
            response = page("Evidence request could not be completed",
                            f"<p>{escape(message)}</p><p>Check the query, collection and source link. "
                            + ("Old reader links are not retained after published evidence changes. "
                               '<a href="/search">Start a new search</a> against current published evidence. '
                               if current_store else
                               "Unavailable snapshots are not silently replaced with current evidence. "
                               '<a href="/search">Start a new search</a> against the active snapshot, '
                               "or ask the operator to restore the requested snapshot. ")
                            + "Search needs at least one word or number.</p>")
            response.status_code = status
            return response
        return Response(message, status=status, mimetype="text/plain")

    @app.errorhandler(collections.SnapshotUnavailable)
    def snapshot_unavailable(error):
        return error_response("Snapshot no longer available; start a new request.", "snapshot_unavailable", 410)

    @app.errorhandler(releases.AccessDeniedError)
    def access_denied(error):
        diagnostic("web_rejected", exception_type=type(error).__name__)
        return error_response("Unknown or unauthorized evidence access.", "permission_denied", 403)

    @app.errorhandler(retrieval.NotFoundError)
    def not_found(error):
        diagnostic("web_rejected", exception_type=type(error).__name__)
        return error_response("Requested evidence record was not found.", "not_found", 404)

    @app.errorhandler(releases.ReleaseError)
    def release_unavailable(error):
        diagnostic("web_unavailable", exception_type=type(error).__name__)
        return error_response("Evidence unavailable; check operator logs.", "unavailable", 503)

    def invalid_input(error):
        diagnostic("web_rejected", exception_type=type(error).__name__)
        if current_store and (current_store / "markdown-transaction.json").exists():
            return error_response("Git Markdown refresh was interrupted. Stop this editor and run "
                                  "recover-current-markdown with the original repository; the paper may already "
                                  + ("have tracking enabled." if request.endpoint == "configure_git_markdown"
                                     else "have been attached." if request.endpoint in {"attach_project_pdf", "batch_action", "batch_page", "batch_confirm"}
                                     else "have been saved."), "markdown_recovery_required", 503)
        if current_store and (current_store / "membership-transaction.json").exists():
            return error_response("Paper membership update was interrupted. Stop this editor and run "
                                  "recover-current-store; the paper may already have been attached.",
                                  "membership_recovery_required", 503)
        return error_response("Invalid request or unavailable collection.", "invalid_input", 400)

    def unavailable(error):
        diagnostic("web_unavailable", exception_type=type(error).__name__)
        if current_store and (current_store / "markdown-transaction.json").exists():
            return error_response("Git Markdown refresh was interrupted. Stop this editor and run "
                                  "recover-current-markdown with the original repository; the paper may already "
                                  + ("have tracking enabled." if request.endpoint == "configure_git_markdown"
                                     else "have been attached." if request.endpoint in {"attach_project_pdf", "batch_action", "batch_page", "batch_confirm"}
                                     else "have been saved."), "markdown_recovery_required", 503)
        if current_store and (current_store / "membership-transaction.json").exists():
            return error_response("Paper membership update was interrupted. Stop this editor and run "
                                  "recover-current-store; the paper may already have been attached.",
                                  "membership_recovery_required", 503)
        return error_response("Evidence unavailable; check operator logs.", "unavailable", 503)

    for exception in (retrieval.RetrievalError, ValidationError, ValueError):
        app.register_error_handler(exception, invalid_input)
    for exception in (OSError, sqlite3.Error):
        app.register_error_handler(exception, unavailable)

    @app.after_request
    def response_headers(response):
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "same-origin",
        })
        if request.endpoint == "paper":
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
                "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        return response

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roots = parser.add_mutually_exclusive_group(required=True)
    roots.add_argument("--release", type=Path)
    roots.add_argument("--registry", type=Path)
    roots.add_argument("--current-state", type=Path, help="Experimental isolated current-state editor")
    parser.add_argument("--allow-profile", required=True, action="append", choices=sorted(releases.PROFILES))
    parser.add_argument("--allow-collection", action="append")
    parser.add_argument("--default-collection", action="append")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--data-root", type=Path, help="Local inventory workspace (inferred from the registry by default)")
    parser.add_argument("--quality-root", type=Path, help="Operator quality records (default: releases/data-quality)")
    parser.add_argument("--project-root", type=Path, help="Enable project initialization and reset settings")
    parser.add_argument("--pdf-data-root", type=Path, default=Path("releases/pdf-data"),
                        help="Shared local PDF folder offered in project settings")
    parser.add_argument("--experimental-markdown-repository", type=Path,
                        help="Separate Git repository root for experimental current-state Markdown views")
    parser.add_argument("--confirm-markdown-rights", action="store_true",
                        help="Confirm authorization to place paper text in that Git repository and its remote")
    parser.add_argument("--allow-current-metadata", action="store_true",
                        help="Authorize the current-store catalog for evidence API snapshot consistency")
    args = parser.parse_args()
    try:
        app = create_app(release=args.release, registry=args.registry, profiles=set(args.allow_profile),
                         allowed_collections=args.allow_collection, default_collections=args.default_collection,
                         port=args.port, mcp_url=args.mcp_url, data_root=args.data_root, quality_root=args.quality_root,
                         project_root=args.project_root, pdf_data_root=args.pdf_data_root,
                         current_store=args.current_state,
                         experimental_markdown_repository=args.experimental_markdown_repository,
                         confirm_markdown_rights=args.confirm_markdown_rights,
                         allow_current_metadata=args.allow_current_metadata)
    except (OSError, ValueError, sqlite3.Error, ValidationError) as error:
        fields = {"exception_type": type(error).__name__}
        if args.current_state and isinstance(error, ValueError):
            fields["message"] = str(error)
        diagnostic("web_startup_failed", **fields)
        return 1
    diagnostic("web_starting", url=f"http://127.0.0.1:{args.port}")
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
