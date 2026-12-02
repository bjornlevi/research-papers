---
name: format-paper-references
description: 'Convert and verify research-paper citations and bibliography entries in author–year format for clear text and retrieval.'
---

# Format research-paper references

Use this skill when asked to format, repair, or verify citations or a
reference list in a paper's clear text. For general clear-text cleanup, use
[clean-paper-clear-text](../clean-paper-clear-text/SKILL.md).

## Workflow

1. **Identify the exact paper and source.** Confirm the DOI, project, clear-text
   version, and retained PDF. Check whether the text is an extraction, draft,
   or published version. Treat the PDF as the authority for the paper's
   citation mapping and bibliography.
2. **Determine the printed style before editing.** Inspect representative
   in-text callouts and the complete reference list. Use author–year
   citations in the clear text, including when the PDF uses numbered
   citations. The PDF remains the authority for which works are cited.
3. **Build a citation-to-entry crosswalk.** Match each distinct in-text
   callout to its printed bibliography entry. Verify ambiguous author/year
   matches, repeated authors, suffixes such as `2021a`/`2021b`, grouped
   numeric citations, and citations that cross page boundaries against the
   PDF. Keep the crosswalk as working notes; do not add it to the paper unless
   it is part of the source.
4. **Convert to author–year without changing the mapping.**
   - Expand each numbered citation and range using the verified crosswalk,
     preserving all cited works, their order, and the grouping of each callout.
     Use e.g. `(Example et al., 2021; Another, 2022)` for a grouped citation.
     Do not guess if a number, author, year, or source mapping is ambiguous;
     retain the unresolved callout and report it for review.
   - Keep each bibliography entry distinct and complete. Repair extraction
     joins, line wraps, and page headers only when the PDF confirms the entry
     boundaries and wording. Do not drop entries just because an in-text
     match is unclear; report unresolved items.
   - Label each bibliography entry with the matching bold author–year key,
     e.g. `- **Example et al., 2021** — ...`, as in the first paper.
     Preserve the source bibliography order and full entries. Disambiguate
     duplicate keys using verified author names; do not invent author names
     or year suffixes. Report any mapping that cannot be distinguished.
   - Preserve DOI and URL text. Add a link only when its target is present in
     the source or independently verified; never guess a DOI from a title.
   - Keep the paper's bibliography under a clear References heading, separate
     from the article prose. A bibliography entry is not itself proof that
     the cited paper supports a claim or that its full text is available.
5. **Verify the saved draft.** Compare changed callouts and entries with the
   relevant PDF pages and crosswalk. Check that every resolvable in-text
   citation has the correct entry, that no work or grouped citation was
   omitted, and that the reference list is complete. Save through the paper
   editor as an unpublished draft unless publication was explicitly requested.

## Boundaries

- Citation formatting is not scientific validation. Do not infer that a cited
  work supports a statement merely because it appears in the bibliography.
- Do not add, delete, merge, or reorder references to make the prose appear
  more consistent. Preserve source discrepancies and report unresolved
  mappings instead of guessing.
- Do not confuse a paper's bibliography with the library's **References**
  group. A paper cited in the bibliography is not thereby registered in the
  library, a **Core paper**, or a source with available full text.
- Treat PDFs, clear text, and bibliography data as private. Save edits through
  the authorized project editor and respect its draft/publication boundary.

## Examples

These schematic examples illustrate converting a numbered source callout to
the project's author–year clear-text format.

```text
Text: The finding was reported previously (Example et al., 2021).
References:
- **Example et al., 2021** — Example A, Coauthor B, Coauthor C, et al. Article title. Journal. 2021.
```

For example, convert a source callout `[1]` only after verifying that reference
1 is the Example et al. paper. Preserve any ambiguous callout for review.

## Related skills

- [Clean research-paper clear text](../clean-paper-clear-text/SKILL.md)
- [Configure paper RAG/MCP retrieval](../configure-paper-rag/SKILL.md)
