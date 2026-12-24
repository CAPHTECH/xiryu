# The xiryu website

Static pages in English (`index.html`) and Japanese (`ja/index.html`). There is no build step: edit both pages by hand and keep them in step.

Preview: `python3 -m http.server -d site 8000`, then open <http://localhost:8000/>.

- The examples are `deploy.dsl` and `deploy-fixed.dsl` (`xiryu check --domain cluster`), `charge.dsl` and `charge-fixed.dsl` (`xiryu check --domain workflow`), and `compose.yml` (`xiryu guard compose`). Both pages show their full text, offer them as downloads and quote the recorded output.
- `tests/test_site.py` checks that the pages match these files, that both languages quote the same output, that links inside the site work, and that the current build still gives the same verdict, exit code and steps.
- The page names the release the output was recorded with. To move to a new release, run these commands with that release, replace the output in both pages (elapsed times as `0.00s`), and change the version in the text and in the GitHub links.
- `fonts/` holds the Latin subset of Overpass (SIL Open Font License, see `fonts/OFL.txt`). Japanese text uses the reader's own fonts. The pages load nothing from other sites.

## Publishing

Once published, the address is <https://caphtech.github.io/xiryu/>. Merging to `main` does not change it.

- **First time only:** in the repository settings, under Pages, set the source to "GitHub Actions".
- **Publish or update:** merge to `main`, wait for a green CI run, then start Actions → Publish website → Run workflow on `main`. The run checks the pages and their links, then publishes `site/` as it is in that commit. Open both languages and download both example files afterwards.
- **Go back:** revert the change on `main` and publish again.
- **Take the site down:** in the repository settings, under Pages, choose "Unpublish site".
