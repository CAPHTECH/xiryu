# The xiryu website

Static pages in English (`index.html`, `security/index.html`) and Japanese (`ja/index.html`, `ja/security/index.html`). There is no build step: edit both language pairs by hand and keep them in step.

Preview: `python3 -m http.server -d site 8000`, then open <http://localhost:8000/> (or <http://localhost:8000/security/>).

- Main page examples are `deploy.dsl` and `deploy-fixed.dsl` (`xiryu check --domain cluster`), `charge.dsl` and `charge-fixed.dsl` (`xiryu check --domain workflow`), and `compose.yml` (`xiryu guard compose`). Both pages show their full text, offer them as downloads and quote the recorded output.
- Security page examples live under `security/`: `oauth-mixup.dsl` and `oauth-mixup-fixed.dsl` (`xiryu check --domain security_protocol`), `iam-escalation.json` (`xiryu guard aws_iam`), and `openapi-unsafe.yaml` (`xiryu guard openapi`). The pages also cover layer-by-layer positioning against SAST/DAST/Checkov/Trivy/Verus/plain-text checklists, audit/tamper resistance (`Scope`, `judgment --baseline`, `--proof-bundle`), and the 18-case evaluation in [`research/security-eval/README.md`](../research/security-eval/README.md) (including the 3 documented blind spots).
- **Counterexample replay demos** (`#replay-deploy`, `#replay-charge`, and `#replay-oauth`) step through the recorded `xiryu` counterexample traces (`First` / `Prev` / `Next` / `Last`, keyboard `ArrowLeft` / `ArrowRight` / `Home` / `End`, and an `aria-live` status region) and compare the broken and fixed models side by side. They replay recorded output only; nothing runs verification in the browser. Each step keeps the exact recorded `Step N:` line inside `code[data-replay-trace][data-step]`.
- **Evaluation results** (`#eval`) summarize published benchmark findings neutrally (comparison conditions, costs, misses/false alarms, limits) and link out to [`docs/dsfl-adoption.ja.md`](../docs/dsfl-adoption.ja.md) and [`research/`](../research/README.md) (including [`research/contract-gate-v2/README.md`](../research/contract-gate-v2/README.md)) as single sources of truth.
- **Documentation links**: the Japanese page links to [`docs/domain-dsl.ja.md`](../docs/domain-dsl.ja.md) as the Japanese beginner guide for declarative DSFLs, alongside the English references [`docs/declarative-dsfl.en.md`](../docs/declarative-dsfl.en.md) and [`docs/guard.en.md`](../docs/guard.en.md).
- `tests/test_site.py` checks that the pages match these files, that both languages quote the same output and replay trace lines, that links inside the site work, and that the current build still gives the same verdict, exit code and steps.
- The page names the release the output was recorded with (`v0.12.0`). To move to a new release, run these commands with that release, replace the output and replay lines in both pages (elapsed times as `0.00s`), and change the version in the text and in the GitHub links.
- `fonts/` holds the Latin subset of Overpass (SIL Open Font License, see `fonts/OFL.txt`). Japanese text uses the reader's own fonts. The pages load nothing from other sites.

## Publishing

Once published, the address is <https://caphtech.github.io/xiryu/>. Merging to `main` does not change it.

- **First time only:** in the repository settings, under Pages, set the source to "GitHub Actions".
- **Publish or update:** merge to `main`, wait for a green CI run, then start Actions → Publish website → Run workflow on `main`. The run checks the pages and their links, then publishes `site/` as it is in that commit. Open both languages and download both example files afterwards.
- **Go back:** revert the change on `main` and publish again.
- **Take the site down:** in the repository settings, under Pages, choose "Unpublish site".
