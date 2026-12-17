---
name: xiryu-release
description: "Prepare, verify and publish a CAPHTECH/xiryu release, or check an existing release. Use for リリース前検査, QA runs, archive dry runs, version tags and post-release verification. Ordinary PR checks and end-user installs are outside this workflow."
---

# Xiryu release

Work in the CAPHTECH/xiryu checkout. Read [CI policy](../../docs/ci.en.md#red-main),
[release checklist](../../docs/release-checklist.md) §§1–2 and the candidate's
[CI](../../.github/workflows/ci.yml) and [Release](../../.github/workflows/release.yml) workflows.
Use the requested scope. A readiness report can use existing evidence. A request for checks alone
ends before tagging. For an existing published version, go directly to the download checks.

## Identify the candidate

- Confirm the remote repository. Fetch `main` and record the full candidate SHA. Use a clean checkout
  of that commit for inspections, keeping unrelated local edits intact.
- Match the requested `vX.Y.Z` to the source version without the leading `v`. Check both Cargo workspaces,
  locks and member crates, the Rust and Python CLI versions, workflow assertions, installer tests, and
  the `--version` golden in `tests/golden/messages.golden.json`.
  Follow §1.1 for historical pins and §1.2 for bundled licenses. Do not derive the next version from the
  checklist's examples. If a bump is needed, prepare it through the normal PR process before qualifying
  the merged commit.
- Check remote tags and GitHub Releases for the proposed tag. If it already exists, inspect its target
  and publication state before doing anything else. Never move a published tag.

## Run QA and archive checks on the same commit

For a release from `main`, require successful **manual** QA and **manual** four-platform archive checks
on the same candidate. PR and push checks alone do not qualify it. Check for matching completed or
active runs before dispatching. For a requested dry run on another branch, report its scope separately.

```bash
repo=CAPHTECH/xiryu
git fetch origin main
candidate=$(git rev-parse 'origin/main^{commit}')
gh run list -R "$repo" --commit "$candidate" --event workflow_dispatch \
  --json databaseId,workflowName,headBranch,headSha,status,conclusion,url
```

Start only missing checks within the requested scope. Use the branch `main` and an empty tag input.
**Selecting a tag as the workflow ref can publish even with an empty input.** A nonempty tag input
can also check out a different commit from the run's head SHA. Verify the dispatch inputs or checkout
logs and the skipped publish job when reusing a dry run.

```bash
gh workflow run ci.yml -R "$repo" --ref main
gh workflow run release.yml -R "$repo" --ref main -f tag=''
```

Identify each run by workflow, event, branch and SHA. Wait with `gh run watch "$run_id" -R "$repo" --exit-status`
and inspect its jobs. Record both URLs and SHAs.

- QA must cover Lean, TCB differential checks, Linux and macOS suites, Windows and all 11 domain gates.
  Check the Python summaries for zero skips. PR-only jobs are intentionally skipped.
- Release must pass the archive checks for Linux x86_64 and aarch64, macOS arm64 and Windows x86_64.
  Confirm that **Publish GitHub Release Assets** was skipped.
- A failed, cancelled, incomplete or mismatched run cannot qualify the candidate. Report the failing
  job and logs. Reuse passing results for the same unchanged candidate. After fixes, qualify the new SHA.
  If only verification was requested, report readiness and stop here.

## Publish an authorized version

Confirm publication is authorized for the exact tag and commit. Recheck remote `main`, the two successful
runs and remote tag availability immediately before pushing. If the candidate changed, reconcile the
target and checks first. Set `tag` to the agreed version. Push only that tag, pointing at the verified SHA.

```bash
git tag -a "$tag" "$candidate" -m "xiryu $tag"
git push origin "refs/tags/$tag"
```

Watch the tag-push Release run through all four builds and publication. The tag workflow rebuilds the
archives. Do not also dispatch a tagged run. On a failed or uncertain push or publication, inspect
the remote tag, runs and release assets first. A tagged retry can replace assets via `--clobber`.
Resolve the failure and confirm authorization for any replacement before retrying.

## Verify what users can download

Set `tag` to the requested published version. Resolve the remote tag to its commit (peel an annotated
tag). For a new release, compare it with the qualified candidate. For an existing release, use that
tag's commit as the reference. Confirm the release is public. In a clean checkout of the tag, check
the exact asset list and recompute all four checksums before archive verification.

```bash
set -eu
repo=CAPHTECH/xiryu
gh release view "${tag:?set the requested tag}" -R "$repo" --json url,isDraft,assets
dist=$(mktemp -d)
gh release download "$tag" -R "$repo" -D "$dist"
PYTHONPATH=packaging python3 -B - "$dist" <<'PY'
from hashlib import sha256
from pathlib import Path
import sys
from package_release import PLATFORMS, archive_name

root = Path(sys.argv[1])
names = [archive_name(p) for p in PLATFORMS]
if {p.name for p in root.iterdir()} != set(names) | {"SHA256SUMS.txt"}:
    sys.exit("Unexpected release asset set")
actual = [f"{sha256((root / name).read_bytes()).hexdigest()}  {name}" for name in names]
if sorted(actual) != sorted((root / "SHA256SUMS.txt").read_text().splitlines()):
    sys.exit("Checksum or archive list mismatch")
PY
for archive in "$dist"/xiryu-*.tar.gz "$dist"/xiryu-*.zip; do
  python3 packaging/package_release.py verify "$archive"
done
```

On each available matching host run
`python3 packaging/package_release.py smoke "$archive" --examples examples --version "${tag#v}"`
with its specific archive. Use §§2–3 for installer, mise and Guard checks. Report the version, SHA,
run and release links, asset checks and any untested platforms. If a download check fails, distinguish
a published release from a verified one and report the affected asset without silently overwriting it.
