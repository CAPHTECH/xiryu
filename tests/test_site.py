"""The website (site/) shows the example files as they are and quotes output that xiryu really gives."""

from __future__ import annotations

import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

SITE = REPO / "site"
SECURITY_DIR = SITE / "security"
PAGES = (SITE / "index.html", SITE / "ja/index.html")
SECURITY_PAGES = (SITE / "security/index.html", SITE / "ja/security/index.html")
ALL_PAGES = PAGES + SECURITY_PAGES
# File shown on both pages: (id of its block, command that checks it, exit code).
CLUSTER = ("check", "--domain", "cluster")
WORKFLOW = ("check", "--domain", "workflow")
SECURITY_PROTOCOL = ("check", "--domain", "security_protocol")
EXAMPLES = {
    "deploy.dsl": ("model", CLUSTER, 1),
    "deploy-fixed.dsl": ("fixed", CLUSTER, 0),
    "charge.dsl": ("charge", WORKFLOW, 1),
    "charge-fixed.dsl": ("charge-fixed", WORKFLOW, 0),
    "compose.yml": ("compose", ("guard", "compose"), 1),
}
SECURITY_EXAMPLES = {
    "oauth-mixup.dsl": ("oauth-mixup", SECURITY_PROTOCOL, 1),
    "oauth-mixup-fixed.dsl": ("oauth-mixup-fixed", SECURITY_PROTOCOL, 0),
    "iam-escalation.json": ("iam-escalation", ("guard", "aws_iam"), 1),
    "openapi-unsafe.yaml": ("openapi-unsafe", ("guard", "openapi"), 1),
}
PAGE_GROUPS = (
    ("main", PAGES, SITE, EXAMPLES, ("deploy.dsl", "charge.dsl"), 2),
    ("security", SECURITY_PAGES, SECURITY_DIR, SECURITY_EXAMPLES, ("oauth-mixup.dsl",), 1),
)


class Page(HTMLParser):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.blocks: dict[str, str] = {}
        self.replay_steps: dict[str, list[str]] = {}
        self.ids: set[str] = set()
        self.repeated_ids: list[str] = []
        self.links: list[str] = []
        self.loaded: list[str] = []
        self._pre: str | None = None
        self._replay: str | None = None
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
        if tag == "code" and "data-replay-trace" in a:
            self._replay = a["data-replay-trace"]
            self.replay_steps.setdefault(self._replay, []).append("")

    def handle_endtag(self, tag):
        if tag == "pre":
            self._pre = None
        if tag == "code" and self._replay is not None:
            self._replay = None

    def handle_data(self, data):
        if self._pre is not None:
            self.blocks[self._pre] += data
        if self._replay is not None:
            self.replay_steps[self._replay][-1] += data


def verdict(text: str) -> list[str]:
    return re.findall(r"^\[(?:xiryu|guard)\] Result: .*|^  Step \d+: .*|^\[guard\] (?:FAIL|  hint:) .*", text, re.M)


def step_lines(text: str) -> list[str]:
    return [line.strip() for line in re.findall(r"^  Step \d+: .*", text, re.M)]


class PagesTest(unittest.TestCase):
    """Needs no build: .github/workflows/site.yml runs this class before it publishes."""

    def setUp(self) -> None:
        self.pages = {path: Page(path) for path in ALL_PAGES}

    def test_pages_show_the_example_files_unchanged(self):
        for group, paths, base_dir, examples, _, _ in PAGE_GROUPS:
            for path in paths:
                page = self.pages[path]
                for name, (block, _, _) in examples.items():
                    with self.subTest(group=group, page=path.relative_to(SITE), file=name):
                        self.assertEqual(page.blocks[block], (base_dir / name).read_text(encoding="utf-8"))

    def test_both_languages_show_the_same_code_and_output(self):
        for group, paths, _, _, _, _ in PAGE_GROUPS:
            with self.subTest(group=group):
                en, ja = (self.pages[path] for path in paths)
                self.assertEqual(en.blocks, ja.blocks)
                self.assertEqual(en.replay_steps, ja.replay_steps)
                self.assertEqual(en.ids, ja.ids)

    def test_replay_steps_match_recorded_counterexamples(self):
        for group, paths, _, _, expected_replays, _ in PAGE_GROUPS:
            for path in paths:
                page = self.pages[path]
                self.assertEqual(set(page.replay_steps), set(expected_replays))
                for name in expected_replays:
                    with self.subTest(group=group, page=path.relative_to(SITE), file=name):
                        recorded = step_lines(page.blocks[name])
                        replayed = [s.strip() for s in page.replay_steps[name]]
                        self.assertTrue(recorded)
                        self.assertEqual(replayed, recorded)

    def test_ids_are_unique(self):
        # A copy button and a link in the page reach the first element with the id only.
        for path, page in self.pages.items():
            with self.subTest(page=path.relative_to(SITE)):
                self.assertEqual(page.repeated_ids, [])

    def test_replay_controls_focus_and_notes(self):
        css = (SITE / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.replay-controls\[hidden\]\s*\{\s*display:\s*none\s*;?\s*\}")

        js = (SITE / "site.js").read_text(encoding="utf-8")
        self.assertRegex(
            js,
            r"if\s*\(\s*event\.shiftKey\s*\|\|\s*event\.ctrlKey\s*\|\|\s*event\.altKey\s*\|\|\s*event\.metaKey\s*\)\s*return;",
        )
        self.assertIn("document.activeElement", js)
        self.assertIn("widget.focus(", js)

        for group, (en_path, ja_path), _, _, _, note_count in PAGE_GROUPS:
            en_text = en_path.read_text(encoding="utf-8")
            ja_text = ja_path.read_text(encoding="utf-8")
            with self.subTest(group=group):
                self.assertEqual(en_text.count("illustrative summary"), note_count)
                self.assertEqual(ja_text.count("説明用サマリー"), note_count)
        en_text = (SITE / "index.html").read_text(encoding="utf-8")
        ja_text = (SITE / "ja/index.html").read_text(encoding="utf-8")
        self.assertIn("Could not determine a difference.", en_text)
        self.assertIn("複数リポジトリ", ja_text)
        self.assertIn("security/", self.pages[PAGES[0]].links)
        self.assertIn("security/", self.pages[PAGES[1]].links)

        sec_en_text = (SITE / "security/index.html").read_text(encoding="utf-8")
        sec_ja_text = (SITE / "ja/security/index.html").read_text(encoding="utf-8")
        self.assertIn("../", self.pages[SECURITY_PAGES[0]].links)
        self.assertIn("../ja/security/", self.pages[SECURITY_PAGES[0]].links)
        self.assertIn("../", self.pages[SECURITY_PAGES[1]].links)
        self.assertIn("../../security/", self.pages[SECURITY_PAGES[1]].links)
        for token in ("9 / 9", "2 / 2", "0 / 4", "3 / 3", "prompt injection"):
            self.assertIn(token, sec_en_text)
        for token in ("9 / 9", "2 / 2", "0 / 4", "3 / 3", "プロンプトインジェクション"):
            self.assertIn(token, sec_ja_text)

    def test_links_inside_the_site_work_and_nothing_loads_from_elsewhere(self):
        for path, page in self.pages.items():
            for link in page.links + page.loaded:
                with self.subTest(page=path.relative_to(SITE), link=link):
                    if link.startswith("#"):
                        self.assertIn(link[1:], page.ids)
                    elif link.startswith("https://"):
                        self.assertNotIn(link, page.loaded)
                    else:
                        rel, _, frag = link.partition("#")
                        target = path.parent / rel
                        target_file = target / "index.html" if rel.endswith("/") else target
                        self.assertTrue(target_file.is_file())
                        if frag:
                            resolved = target_file.resolve()
                            target_page = self.pages.get(resolved) or Page(resolved)
                            self.assertIn(frag, target_page.ids)


class RecordedOutputTest(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_recorded_output_still_holds(self):
        for group, paths, base_dir, examples, _, _ in PAGE_GROUPS:
            page = Page(paths[0])
            blocks = page.blocks
            for name, (_, command, code) in examples.items():
                with self.subTest(group=group, file=name):
                    proc = run_xiryu(*command, name, cwd=base_dir)
                    self.assertEqual(proc.returncode, code, proc.stderr)
                    self.assertTrue(verdict(blocks[name]))
                    self.assertEqual(verdict(proc.stdout), verdict(blocks[name]))
                    if name in page.replay_steps:
                        replayed = [s.strip() for s in page.replay_steps[name]]
                        self.assertEqual(step_lines(proc.stdout), replayed)

    @requires_cadical
    @requires_kernel
    def test_statements_about_the_examples_hold(self):
        """The Compose fix passes, the repaired payment can still be completed, a check of two steps misses the
        double charge, the fixed OAuth flow can still issue a valid session, and 2-step BMC misses the OAuth mix-up."""
        compose = (SITE / "compose.yml").read_text(encoding="utf-8")
        charge = (SITE / "charge-fixed.dsl").read_text(encoding="utf-8")
        oauth_fixed = (SECURITY_DIR / "oauth-mixup-fixed.dsl").read_text(encoding="utf-8")
        oauth_unsafe = (SECURITY_DIR / "oauth-mixup.dsl").read_text(encoding="utf-8")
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
            probe.write_text(
                oauth_fixed.replace(
                    "forbid_boundary_bypass session_issued and callback_iss != expected_idp",
                    "forbid_boundary_bypass session_issued",
                ),
                encoding="utf-8",
            )
            proc = run_xiryu("check", "--domain", "security_protocol", str(probe))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            short_oauth = oauth_unsafe.replace("mode induction\nsteps 3\n", "mode bmc\nsteps 2\n")
            self.assertIn("mode bmc", short_oauth)
            probe.write_text(short_oauth, encoding="utf-8")
            proc = run_xiryu("check", "--domain", "security_protocol", str(probe))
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
