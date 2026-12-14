"""The app map generator's own gates: the doc matches the tree, and the check has teeth.

The negative controls matter more than the happy path: a document missing one
route, and a tree carrying one route the document does not, must both fail.
"""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))

import appmap  # noqa: E402  (path set above)


class AppMapCheckTests(unittest.TestCase):
    def test_the_committed_document_matches_the_tree(self) -> None:
        errors = appmap.check_doc(
            appmap.DOC.read_text(encoding="utf-8"), appmap.collect_model()
        )
        self.assertEqual(errors, [], "\n".join(errors))

    def test_removing_one_route_from_the_doc_fails(self) -> None:
        text = appmap.DOC.read_text(encoding="utf-8")
        line = next(l for l in text.splitlines() if l.startswith("| GET | `/api/status`"))
        broken = text.replace(line + "\n", "")
        self.assertNotEqual(broken, text)
        errors = appmap.check_doc(broken, appmap.collect_model())
        self.assertTrue(errors)
        self.assertTrue(any("HTTP API" in e for e in errors), errors)
        self.assertTrue(any("/api/status" in e for e in errors), errors)

    def test_a_route_present_in_the_code_but_not_the_doc_fails(self) -> None:
        model = appmap.collect_model()
        model["api"].append(("PUT", "`/api/fake`", "autofactory/api.py::_dispatch", "yes"))
        errors = appmap.check_doc(appmap.DOC.read_text(encoding="utf-8"), model)
        self.assertTrue(errors)
        self.assertTrue(any("/api/fake" in e for e in errors), errors)

    def test_a_new_route_in_the_source_is_derived(self) -> None:
        source = appmap.PROJECT / "autofactory" / "api.py"
        needle = '\n        return APIResponse(404, {"error": "not_found"'
        inject = (
            '\n        if method == "POST" and path == "/api/fake-route":'
            "\n            return APIResponse(200, {})\n"
        )
        text = source.read_text(encoding="utf-8")
        self.assertIn(needle, text)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "api.py"
            copy.write_text(text.replace(needle, inject + needle, 1), encoding="utf-8")
            routes = {row[1] for row in appmap.api_rows(copy)}
        self.assertIn("`/api/fake-route`", routes)

    def test_the_committed_document_has_no_line_pins(self) -> None:
        text = appmap.DOC.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\.py:\d+", text), [])

    def test_line_drift_does_not_change_api_anchors(self) -> None:
        source = appmap.PROJECT / "autofactory" / "api.py"
        lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
        last_import = max(i for i, line in enumerate(lines) if line.startswith(("import ", "from ")))
        shifted = "".join(lines[: last_import + 1]) + "\n" + "".join(lines[last_import + 1:])
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "api.py"
            copy.write_text(shifted, encoding="utf-8")
            self.assertEqual(appmap.api_rows(copy), appmap.api_rows())

    def test_a_missing_section_marker_fails(self) -> None:
        text = appmap.DOC.read_text(encoding="utf-8")
        broken = text.replace("<!-- appmap:begin tui -->", "")
        errors = appmap.check_doc(broken, appmap.collect_model())
        self.assertTrue(any("TUI screens" in e for e in errors), errors)

    def test_every_section_derives_rows(self) -> None:
        for section, title, _, reader in appmap.SECTIONS:
            with self.subTest(section=section):
                self.assertTrue(reader(), f"{title} derived no rows")


if __name__ == "__main__":
    unittest.main()
