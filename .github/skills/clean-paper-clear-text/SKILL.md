---
name: clean-paper-clear-text
description: 'Format or clean a registered paper’s Markdown clear text while preserving source meaning, provenance, and draft/publication boundaries.'
argument-hint: 'Paper DOI, title, or local library URL'
---

# Clean research-paper clear text

Use this skill when asked to format, clean, or correct a paper's Markdown
clear text. For adding/registering a new paper or attaching a PDF, use
[add-research-paper](../add-research-paper/SKILL.md) first.

## Workflow

1. **Identify the exact paper and project.** Resolve the DOI/title against the
   local library and confirm which project is intended. Check whether the
   current text is an extraction, unpublished draft, or published version.
   Never assume another paper's editor tab or draft is the target.
2. **Inspect before editing.** Read the complete current clear text and inspect
   the source PDF pages for requested corrections, tables, figures, and
   ambiguous transcription. Treat the PDF as the authority for transcription;
   preserve uncertainty where it cannot be resolved.
3. **Edit through the paper editor.** Use marker-free whole-document text in
   the default editor. If working with the legacy page-marked interchange,
   preserve every `[[PAGE ...]]` marker and its source identity exactly.
   Use the app's visual or Markdown editor and
   save a draft with an accurate reviewer and change reason. Do not edit
   immutable releases, extracted page units, or generated exports directly.
4. **Improve structure without changing evidence.**
   - Use a clear title and a readable author line; retain affiliations and
     other front matter when present.
   - Use headings that reflect the printed sections. Keep prose, tables,
     figure captions/descriptions, and references distinguishable.
   - Format tables with their printed headers, row labels, units, denominators,
     footnotes, and notes together. Preserve reported values; do not reconcile
     apparent discrepancies by guessing.
   - Use author–year citation callouts connected to the correct reference
     entries, converting only where the mapping can be verified from the
     source. When handling citations or a bibliography, follow
     [format-paper-references](../format-paper-references/SKILL.md).
   - Keep figures faithful to the source. If an image cannot be extracted,
     link to the matching local PDF page rather than drawing or inventing it.
5. **Verify the saved draft.** Compare changed content with the source pages.
   Confirm citations resolve, tables render with their notes, and figure links
   point to the correct PDF page. For legacy page-marked editing, confirm
   markers and page assignments remain intact.
   Confirm the app identifies the result as an unpublished draft.

## Boundaries

- Formatting is not scientific validation. Do not add interpretations,
  findings, or corrected values absent from the source.
- Do not publish clear text unless the user explicitly asks for publication
  and the required source comparison is complete.
- Attaching or extracting a paper does not make it one of the project's
  **Core papers**. Use **References**, **Citing papers**, and **All papers**
  consistently for library groups.
- Treat PDFs, extracted text, drafts, and project data as private. Do not
  commit or export paper content unless the user has authorized the destination
  and the repository's tracking workflow.

## Learnings

- Keep section prose uninterrupted by moving its tables and figures, with their
  captions and notes, to the end of the section or subsection where they appear
  in the paper's reading order, rather than assigning them based only on their
  subject or callouts. For example, a table encountered at the end of the
  Introduction belongs there even if Results discusses it; retain all callouts.
- Saving marker-free text creates a document-level draft; legacy page-based
  evidence remains live until explicit publication. The conversion does not
  repair paragraphs or verify reading order, and document citations must not
  claim a PDF page.
- For figures, inspect the PDF's embedded image objects on each figure page;
  do not infer that an image is unavailable from the page view or extracted
  text alone. A PDF-page link is only a fallback when no suitable embedded
  image exists. After saving, confirm each expected figure image actually
  loads in the rendered draft under its matching caption.

## Related documentation

- [Format research-paper references](../format-paper-references/SKILL.md)
- [Independent project workflows](../../../docs/independent-projects.md)
- [Article sources, clear text and retrieval](../../../docs/architecture.md)
