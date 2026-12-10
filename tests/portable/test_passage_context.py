import sqlite3
import unittest
from contextlib import closing

from research_library import passage_context, retrieval


class PassageContextTests(unittest.TestCase):
    def test_frequency_question_prefers_labeled_evidence_to_incidental_text_match(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE content_search USING fts5(unit_id UNINDEXED, paper_id UNINDEXED, text)")
            db.executemany("INSERT INTO content_search VALUES (?, '', ?)", [
                ("methods", "Persistent uncommon result"),
                ("counts", "Three of forty participants reported it."),
                *((f"other{i}", "Unrelated study results.") for i in range(10)),
            ])
            retrieval.create_label_index(db, [("counts", "Persistent uncommon result: frequency")])
            def ids(query):
                return [row[0] for row in retrieval.ranked_passages(db, query, "plain", limit=2, offset=0)]
            self.assertEqual(ids("How often did uncommon result persist?"), ["counts", "methods"])
            self.assertEqual(ids("persistent uncommon result"), ["methods", "counts"])

    def test_reading_parts_preserve_table_notes_and_figure_boundaries(self):
        table = ("| Target | n |\n| --- | --- |\n| Example | 7 |\n\n"
                 "**Note:** Test.\n\n**a** Prior study.\n\nUnrelated finding.")
        figure = "**Figure 1** Examples. **(A)** First. **(B)** Second.\n\nUnrelated finding."
        for kind, text, expected in (
            ("table", table, ["table_header", "table_row", "table_notes"]),
            ("figure", figure, ["figure_caption", "figure_intro", "figure_panel", "figure_panel"]),
        ):
            parts = passage_context.reading_parts(text, {"elements": [{"kind": kind, "role": "label"}],
                                                        "section_paths": []})
            self.assertEqual([part["kind"] for part in parts], expected)
            self.assertNotIn("Unrelated", text[parts[-1]["start"]:parts[-1]["end"]])

    def test_detached_figure_caption_and_qualified_table_row(self):
        figure = "**Figure 2**. Distribution by group."
        table = ("## Table 1. Characteristics\n\n| Measure | Value |\n| --- | --- |\n"
                 "| Median age (range), y | 73 (41-92) |\n\n**Note:** Years.")
        pages = passage_context.blocks([
            {"id": "p1", "text": "## Key points\n\nSummary."},
            {"id": "p2", "text": figure},
            {"id": "p3", "text": table},
        ])
        for page, text, query, section, expected in (
            ("p2", figure, "What does Figure 2 show?", "Figure 2", "Distribution by group."),
            ("p3", table, "Table 1 median age", "Table 1", "**Note:** Years."),
        ):
            metadata = passage_context.describe(None, pages[page])
            self.assertEqual(metadata["section_paths"], [[section]])
            _, evidence = passage_context.exact_evidence(
                text, metadata, passage_context.explicit_target(query, "plain"))[0]
            self.assertIn(expected, evidence["text"])
        self.assertEqual(passage_context.exact_evidence(figure, passage_context.describe(None, pages["p2"]),
            passage_context.explicit_target("Figure 2Z", "plain")), [])

    def test_explicit_structure_and_annotation_roles(self):
        pages = passage_context.blocks([
            {"id": "p1", "text": "# Example.\n\nNo heading here.\n\n## Results\n\n### Follow-up\n\n"
             "#### Table 2: Measurements\n\n```\n# Not a section\nTable 3: Not a caption\n```"},
            {"id": "p2", "text": "**Figure 1 description:** Added context.\n\n"
             "Figure 4 shows the trend.\n\n## References\n\nOne citation."},
        ], title="Example")
        self.assertEqual(passage_context.describe(None, pages["p1"], 1, 1),
                         {"section_paths": [], "elements": [], "block_range": {"first": 1, "last": 1}})
        self.assertEqual(passage_context.describe(None, pages["p1"])["elements"],
                         [{"kind": "table", "label": "Table 2", "role": "label"}])
        self.assertEqual(passage_context.describe("Example", pages["p2"]), {
            "paper_title": "Example",
            "section_paths": [["Results", "Follow-up"], ["References"]],
            "elements": [{"kind": "figure", "label": "Figure 1", "role": "description"}],
        })

    def test_horizontal_rule_resets_inherited_section_context(self):
        units = [{"id": "p1", "text": "## Plain language summary\n\nSummary text.\n\n---\n\n"
                  "Article body without a heading.\n\n## Results\n\nResult text."}]
        blocks = passage_context.document_blocks(units)
        contexts = {
            unit["text"][start:end].strip(): passage_context.describe(None, [context])["section_paths"]
            for unit, start, end, context in blocks
        }
        summary = next(path for text, path in contexts.items() if "Summary text." in text)
        article = next(path for text, path in contexts.items() if "Article body" in text)
        results = next(path for text, path in contexts.items() if "Result text." in text)
        self.assertEqual(summary, [["Plain language summary"]])
        self.assertEqual(article, [])
        self.assertEqual(results, [["Results"]])

    def test_horizontal_rule_in_fenced_code_does_not_reset_section_context(self):
        pages = passage_context.blocks([{"id": "p1", "text": "## Results\n\nResult text.\n\n"
                                         "```\n---\n```\n\nMore results."}])
        context = passage_context.describe(None, pages["p1"])
        self.assertEqual(context["section_paths"], [["Results"]])

    def test_bibliography_entries_are_versioned_blocks(self):
        references = "".join(f"- **Author {i}, 2024** — " + "Synthetic reference text. " * 12 + "\n"
                             for i in range(90))
        original = ("## Methods\n\n- Method one\n- Method two\n\n## References\n\n" + references
                    + "\n## Appendix\n\n- Appendix one\n- Appendix two\n")
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                text = original.replace("\n", newline)
                units = [{"id": "p1", "text": text}]
                legacy = passage_context.document_blocks(units, block_version=2)
                current = passage_context.document_blocks(units, block_version=3)
                self.assertGreater(max(end - start for _, start, end, _ in legacy), 16000)
                self.assertLess(max(end - start for _, start, end, _ in current), 16000)
                self.assertEqual("".join(unit["text"][start:end] for unit, start, end, _ in current), text)
                bibliography = [unit["text"][start:end] for unit, start, end, context in current
                                if context[0] == [["References"]]]
                self.assertEqual(len(bibliography), 90)
                self.assertTrue(all(f"Author {i}, 2024" in block for i, block in enumerate(bibliography)))
                methods = [unit["text"][start:end] for unit, start, end, context in current
                           if context[0] == [["Methods"]]]
                self.assertTrue(any("Method one" in block and "Method two" in block for block in methods))
                appendix = [unit["text"][start:end] for unit, start, end, context in current
                            if context[0] == [["Appendix"]]]
                self.assertTrue(any("Appendix one" in block and "Appendix two" in block for block in appendix))

    def test_bibliography_splits_top_level_entries_not_nested_or_fenced_text(self):
        text = ("## Bibliography\n\n1. First reference\n   - nested detail\n"
                "   continuation\n2. Second reference\n\n```\n- code example\n```\n"
                "3. Third reference\n\n---\n\n- Not a reference\n")
        blocks = passage_context.document_blocks([{"id": "p1", "text": text}], block_version=3)
        parts = [unit["text"][start:end] for unit, start, end, _ in blocks]
        self.assertEqual("".join(parts), text)
        self.assertTrue(any("First reference" in part and "nested detail" in part for part in parts))
        self.assertTrue(any("```\n- code example\n```" in part for part in parts))
        self.assertTrue(any("Third reference" in part for part in parts))
