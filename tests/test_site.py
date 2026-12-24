"""The website (site/) shows the example files as they are and quotes output that xiryu really gives."""

from __future__ import annotations

import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

SITE = REPO / "site"
PAGES = (SITE / "index.html", SITE / "ja/index.html")
EXAMPLES = {"deploy.dsl": ("model", 1), "deploy-fixed.dsl": ("fixed", 0)}


class Page(HTMLParser):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.blocks: dict[str, str] = {}
        self.ids: set[str] = set()
        self.links: list[str] = []
        self.loaded: list[str] = []
        self._pre: str | None = None
        self.feed(path.read_text(encoding="utf-8"))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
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
    return re.findall(r"^\[xiryu\] Result: .*|^  Step \d+: .*", text, re.M)


class PagesTest(unittest.TestCase):
    """Needs no build: .github/workflows/site.yml runs this class before it publishes."""

    def setUp(self) -> None:
        self.pages = {path: Page(path) for path in PAGES}

    def test_pages_show_the_example_files_unchanged(self):
        for path, page in self.pages.items():
            for name, (block, _) in EXAMPLES.items():
                with self.subTest(page=path.parent.name, file=name):
                    self.assertEqual(page.blocks[block], (SITE / name).read_text(encoding="utf-8"))

    def test_both_languages_show_the_same_code_and_output(self):
        en, ja = (self.pages[path].blocks for path in PAGES)
        self.assertEqual(en, ja)
        self.assertEqual(self.pages[PAGES[0]].ids, self.pages[PAGES[1]].ids)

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
        for name, (_, code) in EXAMPLES.items():
            with self.subTest(file=name):
                proc = run_xiryu("check", "--domain", "cluster", str(SITE / name))
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertTrue(verdict(blocks[name]))
                self.assertEqual(verdict(proc.stdout), verdict(blocks[name]))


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
