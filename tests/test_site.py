"""The website (site/) shows the example files as they are and quotes output that xiryu really gives."""

from __future__ import annotations

import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

SITE = REPO / "site"
PAGES = (SITE / "index.html", SITE / "ja/index.html")
# File shown on both pages: (id of its block, command that checks it, exit code).
CLUSTER = ("check", "--domain", "cluster")
WORKFLOW = ("check", "--domain", "workflow")
EXAMPLES = {
    "deploy.dsl": ("model", CLUSTER, 1),
    "deploy-fixed.dsl": ("fixed", CLUSTER, 0),
    "charge.dsl": ("charge", WORKFLOW, 1),
    "charge-fixed.dsl": ("charge-fixed", WORKFLOW, 0),
    "compose.yml": ("compose", ("guard", "compose"), 1),
}


class Page(HTMLParser):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.blocks: dict[str, str] = {}
        self.ids: set[str] = set()
        self.repeated_ids: list[str] = []
        self.links: list[str] = []
        self.loaded: list[str] = []
        self._pre: str | None = None
        self.feed(path.read_text(encoding="utf-8"))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            if a["id"] in self.ids:
                self.repeated_ids.append(a["id"])
            self.ids.add(a["id"])
        if tag == "a":
            self.links.append(a["href"])
        if tag == "script" or (tag == "link" and a.get("rel") == "stylesheet"):
            self.loaded.append(a.get("src") or a.get("href") or "")
        if tag == "pre":
            self._pre = a.get("data-output") or a.get("id") or ""
            self.blocks[self._pre] = ""

    def handle_endtag(self, tag):
        if tag == "pre":
            self._pre = None

    def handle_data(self, data):
        if self._pre is not None:
            self.blocks[self._pre] += data


def verdict(text: str) -> list[str]:
    return re.findall(r"^\[(?:xiryu|guard)\] Result: .*|^  Step \d+: .*|^\[guard\] (?:FAIL|  hint:) .*", text, re.M)


class PagesTest(unittest.TestCase):
    """Needs no build: .github/workflows/site.yml runs this class before it publishes."""

    def setUp(self) -> None:
        self.pages = {path: Page(path) for path in PAGES}

    def test_pages_show_the_example_files_unchanged(self):
        for path, page in self.pages.items():
            for name, (block, _, _) in EXAMPLES.items():
                with self.subTest(page=path.parent.name, file=name):
                    self.assertEqual(page.blocks[block], (SITE / name).read_text(encoding="utf-8"))

    def test_both_languages_show_the_same_code_and_output(self):
        en, ja = (self.pages[path].blocks for path in PAGES)
        self.assertEqual(en, ja)
        self.assertEqual(self.pages[PAGES[0]].ids, self.pages[PAGES[1]].ids)

    def test_ids_are_unique(self):
        # A copy button and a link in the page reach the first element with the id only.
        for path, page in self.pages.items():
            with self.subTest(page=path.parent.name):
                self.assertEqual(page.repeated_ids, [])

    def test_links_inside_the_site_work_and_nothing_loads_from_elsewhere(self):
        for path, page in self.pages.items():
            for link in page.links + page.loaded:
                with self.subTest(page=path.parent.name, link=link):
                    if link.startswith("#"):
                        self.assertIn(link[1:], page.ids)
                    elif link.startswith("https://"):
                        self.assertNotIn(link, page.loaded)
                    else:
                        target = path.parent / link
                        self.assertTrue((target / "index.html" if link.endswith("/") else target).is_file())


class RecordedOutputTest(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_recorded_output_still_holds(self):
        blocks = Page(PAGES[0]).blocks
        for name, (_, command, code) in EXAMPLES.items():
            with self.subTest(file=name):
                proc = run_xiryu(*command, name, cwd=SITE)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertTrue(verdict(blocks[name]))
                self.assertEqual(verdict(proc.stdout), verdict(blocks[name]))

    @requires_cadical
    @requires_kernel
    def test_statements_about_the_examples_hold(self):
        """The Compose fix passes, the repaired payment can still be completed, and a check of two steps misses the
        double charge."""
        compose = (SITE / "compose.yml").read_text(encoding="utf-8")
        charge = (SITE / "charge-fixed.dsl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            fixed, probe = Path(td, "compose.yml"), Path(td, "probe.dsl")
            fixed.write_text(compose.replace('"5432:5432"', '"127.0.0.1:5432:5432"'), encoding="utf-8")
            proc = run_xiryu("guard", "compose", str(fixed))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("[guard] Result: PASS", proc.stdout)
            probe.write_text(charge.replace("forbid charges > 1", "forbid state == paid"), encoding="utf-8")
            proc = run_xiryu("check", "--domain", "workflow", str(probe))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            short = (SITE / "charge.dsl").read_text(encoding="utf-8")
            short = short.replace("mode induction\nhorizon 3\n", "mode bmc\nhorizon 2\n")
            self.assertIn("mode bmc", short)
            probe.write_text(short, encoding="utf-8")
            proc = run_xiryu("check", "--domain", "workflow", str(probe))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("[xiryu] Scope: bounded: runs of <= 2 steps", proc.stdout)


class PublishWorkflowTest(unittest.TestCase):
    def test_published_by_hand_from_main_with_pinned_actions(self):
        text = (REPO / ".github/workflows/site.yml").read_text(encoding="utf-8")
        self.assertIn("\non:\n  workflow_dispatch:\n\npermissions:\n  contents: read\n", text)
        package, publish = text.split("\n  package:\n", 1)[1].split("\n  publish:\n", 1)
        self.assertIn("    if: github.ref == 'refs/heads/main'\n", package)
        self.assertIn("test_site.PagesTest\n", package)
        self.assertIn("          path: site\n", package)
        self.assertNotIn("permissions:", package)
        self.assertIn("    needs: package\n", publish)
        for action in re.findall(r"uses: (\S+)", text):
            self.assertRegex(action, r"@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
