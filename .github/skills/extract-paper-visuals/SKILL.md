---
name: extract-paper-visuals
description: 'Inspect and faithfully extract or transcribe a paper’s figures, embedded images, and tables into its private clear-text draft.'
argument-hint: 'Paper DOI, title, or local library URL'
---

# Extract research-paper figures, images, and tables

Use this skill when asked to extract, add, or clean up figures, images, or
tables from a paper. First identify the paper and project. For general
clear-text formatting, follow
[clean-paper-clear-text](../clean-paper-clear-text/SKILL.md); for adding a
paper/PDF, follow [add-research-paper](../add-research-paper/SKILL.md).

## Workflow

1. **Inspect the source.** Open the retained original PDF in the local paper
   page's **PDF** tab and inspect the relevant page at readable resolution.
   Record the PDF page number, figure/table label, caption, and source
   checksum. Do not rely on extracted text alone: layout, merged cells,
   superscripts, legends, and figure labels may be missing or misplaced.
2. **Enumerate and inspect embedded image assets.** Check the actual image
   objects on every figure page using the app's image workflow or a local PDF
   inspection tool. Record each candidate's page, image-object identifier,
   format, dimensions, mask status, and bounds. Do not conclude that a figure
   is vector artwork merely because it is not obvious in the page view or
   extracted text; a figure may be a supported JPEG/PNG embedded in the PDF.
   With PyMuPDF, enumerate candidates using
   `page.get_image_info(xrefs=True)` and inspect each with
   `document.extract_image(xref)`; the app supports JPEG/PNG assets without a
   soft mask.
   Compare each candidate at readable resolution with the rendered source
   page. For multi-panel figures, confirm the selected asset contains every
   panel, label, and legend. A page raster is useful for inspection but is not
   an extracted figure.
3. **Choose a faithful representation.**
   - If the matching PDF contains a suitable supported embedded image, insert
     it with the app's checksum-, page-, and image-object-bound link. Use the
     verified image-object identifier; do not guess it or substitute a remote
     URL or an image copied from another source/version. Preserve the original
     aspect ratio and do not crop labels, legends, or panel markers.
   - If it cannot be extracted, retain a clear figure heading and printed
     caption, then link to the original local PDF page. Do not redraw vector
     art, fabricate a replacement, infer panel content, or present a page
     screenshot as the original embedded asset.
   - Transcribe a table from the rendered source page, preserving its exact
     title, headers, row labels, units, value formatting, footnote markers,
     notes, and denominators. Preserve blank or not-applicable cells as the
     paper represents them. Do not resolve source inconsistencies by guessing.
4. **Use the appropriate table representation.** If the table belongs in the
   clear-text Markdown, format it as a Markdown table and keep its notes
   adjacent. Where the app's **Structured tables** editor is used, enter a
   structured record with `title`, `headers`, `units`, `rows`, and `footnotes`;
   keep every row aligned with the header width. For whole-document editing,
   retain existing table IDs and page assignments; give a new table an empty
   ID and the correct PDF page/unit. Structured tables render after the
   document text in document mode, or after their stored page in legacy mode;
   the editor does not preserve exact placement.
5. **Save a draft and verify.** Make changes through the app editor and save
   them as an unpublished draft. Reopen the rendered clear text and confirm
   every expected figure image is present under its matching heading/caption
   and loads at nonzero dimensions. Confirm image links resolve to the matching
   source page and checksum. Also verify tables render correctly, all rows
   and notes in structured tables are complete, citations remain intact, and
   legacy page-marked editing preserves its markers. Compare all transcribed
   values and labels with the PDF.

## Boundaries

- Extraction and transcription are not scientific validation. Keep the
  authors' reported values and wording distinct from any operator-added
  description; label an annotation as an annotation.
- Do not silently omit a table continuation, caption, footnote, panel, or
  qualifying note. If a visual cannot be read or extracted reliably, say so
  and preserve a link to the source page for inspection. A page link is a
  fallback when no suitable embedded image can be extracted, not evidence that
  the figure itself has been included.
- Do not publish the clear-text draft unless explicitly asked and source
  comparison is complete. A clear-text draft is not RAG/MCP evidence until
  published.
- Treat original PDFs, derived images, tables, and paper data as private.
  Do not commit or export them without authorization for that destination.

## Related documentation

- [Independent project workflows](../../../docs/independent-projects.md)
- [Article sources, clear text and retrieval](../../../docs/architecture.md)
- [MCP table retrieval contract](../../../docs/contracts.md)
