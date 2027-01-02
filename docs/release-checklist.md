# Release checklist (first single-archive release and distribution follow-ups)

[v0.3.3](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.3) was the first release with
one archive per supported platform (#24, #34). This page records the results and the remaining
registry, signing and clean-machine checks.

## Published v0.3.5 results

v0.3.5 is the first release with forge protocol 9 (#122, #1). The [QA run](https://github.com/CAPHTECH/xiryu/actions/runs/49217260973)
passed all 12 jobs for [`b0d275c`](https://github.com/CAPHTECH/xiryu/commit/b0d275c12ede56615a5bc20656fc26270f3d38c9).
The [release run](https://github.com/CAPHTECH/xiryu/actions/runs/49222513263) built and published
all four archives in §2 and `SHA256SUMS.txt`. On Linux x86_64, the four downloaded archives passed
`sha256sum -c SHA256SUMS.txt` and `packaging/package_release.py verify` against that tag.
The Linux x86_64 archive also passed `package_release.py smoke --version 0.3.5`. `file` reported
its four Rust binaries as `static-pie linked` and `cadical` as `statically linked`, and
`xiryu-forge --protocol` printed `xiryu-forge protocol 9`. `objdump -p` listed the same imported
DLL names as the v0.3.4 ZIP for all five Windows executables (§2). The
[mise and Guard Action run](https://github.com/CAPHTECH/xiryu/actions/runs/49224074123) passed all five jobs (§3).

## Published v0.3.4 results

The [QA run](https://github.com/CAPHTECH/xiryu/actions/runs/49178515123) passed all 12 jobs for
[`c03e09a`](https://github.com/CAPHTECH/xiryu/commit/c03e09aebffd8506103887d2f9ab01a678357e49).
The [release run](https://github.com/CAPHTECH/xiryu/actions/runs/49183416246) built and published
all four archives in §2 and `SHA256SUMS.txt`. On Linux x86_64, the four downloaded archives passed
`sha256sum -c SHA256SUMS.txt` and `packaging/package_release.py verify` against that tag.
The Linux x86_64 archive also passed `package_release.py smoke --version 0.3.4`, and `file` reported
its four Rust binaries as `static-pie linked` and `cadical` as `statically linked`. `objdump -p` listed the same imported DLL names as the v0.3.3 ZIP for all
five Windows executables (§2). The [mise and Guard Action run](https://github.com/CAPHTECH/xiryu/actions/runs/49185600062)
passed all five jobs (§3).

## Published v0.3.3 results

The [QA run](https://github.com/CAPHTECH/xiryu/actions/runs/49098894668) passed for
[`3df9fed`](https://github.com/CAPHTECH/xiryu/commit/3df9fed2f95c07475b4ee281f1f51572d017cb43).
The [release run](https://github.com/CAPHTECH/xiryu/actions/runs/49102995715) built and published
all four archives in §2 and `SHA256SUMS.txt`. The four downloaded archives passed
`sha256sum -c SHA256SUMS.txt` and `packaging/package_release.py verify` against that tag.
The Linux x86_64 download also passed phases A, B and C of `tests/archive_e2e.py`.

On Linux x86_64, the mise-installed CLI ran all four commands from the 60-second demo in both
READMEs with an empty `PATH` and no `XIRYU_*` variables (#27). The exit codes were 1, 0, 0 and 1
in order. Output matched after timing normalization, and the extracted Terraform DSL matched
the checked-in file byte for byte. See [the Guard Action results](guard-corpus.md#public-release-action-check-78)
for the installation via `version: v0.3.3`.

Markers: **[U]** not confirmed, **[R]** inferred (the reason is given next to it).

Files this page is based on: `.github/workflows/release.yml`, `packaging/package_release.py`,
`packaging/build_cadical.sh`, `packaging/THIRD_PARTY_LICENSES`, `packaging/aqua/registry.yaml`,
`install.sh`, `install.ps1`, `.pre-commit-hooks.yaml`. The repository has no `mise.toml` /
`.mise.toml`; mise is only used as a client (`mise use github:CAPHTECH/xiryu`).

## 1. Before tagging

The [xiryu-release skill](../skills/xiryu-release/SKILL.md) gives the commands for manual QA,
archive verification, tagging and checking the published downloads.

### 1.1 Version bump

`release.yml` checks the version that the built `xiryu` prints, so the tag, the sources and the
workflow must agree. For release 0.3.5, check the following locations.

| File | What |
| :--- | :--- |
| `xiryu-kernel/Cargo.toml`, `xiryu-forge-rs/Cargo.toml`, `xiryu-forge-rs/crates/*/Cargo.toml` | crate versions (then `cargo update -w` or a build to refresh both `Cargo.lock` files) |
| `tests/tokimori/Cargo.lock` | the four xiryu crates (CI uses `--locked`) |
| `xiryu-forge-rs/src/cli/tools.rs` | `pub const VERSION` (`xiryu --version`) |
| `xiryu-forge/delegate.py` | `VERSION` |
| `.github/workflows/release.yml` | step "Verify built binaries": `= "xiryu 0.3.5"` |
| `.github/workflows/ci.yml` | two Windows checks `-ne "xiryu 0.3.5"` |
| `tests/test_install.py` | several `xiryu 0.3.5` expectations |
| `tests/golden/messages.golden.json` | `xiryu --version` golden stdout (`tests/golden/regen.py --corpus messages --update --reason ...`) |
| `tests/golden/guard.golden.json` | tool version in the SARIF reports (`regen.py --corpus guard --update --reason ...`) |
| `action.yml`, `contract/action.yml` | example tag in `inputs.version.description` |
| `action/guard-action.sh`, `action/contract-action.sh` | example tag in the error message |
| `skills/xiryu/references/contract-gate.md` | `version:` in the workflow example |
| `packaging/aqua/registry.yaml` | `version_constraint: semver(">= 0.3.3")` marks the first single-archive release and stays at v0.3.3 |

Mentions of "v0.3.2" as the last split-archive release (README, `install.sh`, `install.ps1`,
`registry.yaml` comment) stay as they are.

### 1.2 THIRD_PARTY_LICENSES

`packaging/THIRD_PARTY_LICENSES` has a section for every component that the archives bundle
or link statically: CaDiCaL, the Rust standard library, Rust compiler-builtins (with its libm
module), the standard library's crates.io dependencies, musl libc, LLVM libunwind, the GCC
runtime in `cadical`, and the MinGW-w64 runtime (CRT, winpthreads) in `cadical.exe`.
`packaging/package_release.py` fails closed:

- `package` refuses the file if a component in `LICENSE_COMPONENTS` has no section, if a section
  or a `=== <crate>` entry has no license text, or if the marker `[LICENSE-TEXT-MISSING]`
  appears anywhere. Mark a text you cannot obtain with that marker: the release then cannot be
  packaged until the text is added. There is no "ship without it" path.
- `package` scans the four Rust binaries it is given for the source paths the toolchain embeds
  (`/rust/deps/<crate>-<ver>`, `/cargo/registry/<hash>/<crate>-<ver>`,
  `.cargo/registry/src/<index>/<crate>-<ver>`, `/rustc/<sha>/library/<dir>`, with `/` or `\`).
  It refuses a crate without a `=== <crate> ` entry, a `library/<dir>` not named on a
  `Covers library/:` line, and any crate path it cannot parse. Because `release.yml` runs
  `package` on each of the four platforms, a new Rust toolchain that links another crate stops
  the release until THIRD_PARTY_LICENSES lists it.
- `verify` (also run by `smoke`) refuses an archive whose `THIRD_PARTY_LICENSES` or `LICENSE`
  is not byte-identical to the checkout's, so run it from a checkout of the released tag.

How the list was made:

- `cargo metadata` / `Cargo.lock`: xiryu's own crates (`xiryu-kernel`, `xiryu-forge-rs`,
  `xiryu-decl-*`, all Apache-2.0) have **no crates.io dependencies**.
- The v0.3.2 `linux-x86_64` release binaries (built by Rust 1.100.1, downloaded with
  `gh release download v0.3.2`) and a local Rust 1.99.1 build were inspected with `nm` /
  `strings`. They contain std/core/alloc/backtrace, addr2line, gimli, hashbrown, miniz_oxide,
  rustc-demangle, memchr, libc, object and adler2 (by symbol name), musl internals
  (`__libc_start_main`, `__stdio_write`) and LLVM libunwind (`libunwind::CFI_Parser`). The
  v0.3.2 `darwin-aarch64` `xiryu-forge` embeds addr2line, gimli, hashbrown and rustc-demangle
  and links only `/usr/lib/libSystem.B.dylib`.
- Versions and texts (each section names its source URL and revision):
  - Rust std deps: `library/Cargo.lock` of rust-lang/rust 1.100.1; crate files from
    static.crates.io, their SHA-256 checked against that lock file.
  - compiler-builtins 0.1.160: `library/compiler-builtins/LICENSE.txt` and `libm/LICENSE.txt`
    at rust-lang/rust 1.100.1 (identical in 1.99.1).
  - musl 1.2.5: Rust's `src/ci/docker/scripts/musl.sh` (`MUSL=musl-1.2.5`) and Alpine 3.20's
    `main/musl/APKBUILD` (`pkgver=1.2.5`); `COPYRIGHT` at musl tag v1.2.5.
  - libunwind: `libunwind/LICENSE.TXT` at the rust-lang/llvm-project commit of Rust 1.100.1's
    `src/llvm-project` submodule.
  - MinGW-w64: the `_commit` of MSYS2's `mingw-w64-crt` / `mingw-w64-winpthreads` PKGBUILDs
    (as of 2026-12-12). MSYS2 updates these packages over time, so re-check the commit at
    release time.
- Local musl static-linking re-audit (2026-12-18, Rust 1.99.1 `x86_64-unknown-linux-musl` + static
  `cadical` 2.1.3):
  - All four built Rust binaries (`xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt`) reported
    `static-pie linked` (`file`) with `NEEDED=[]` (`readelf -d`).
  - `nm --demangle` on musl `xiryu` confirmed every statically linked third-party namespace is
    covered (`addr2line`, `adler2`, `compiler_builtins`, `gimli`, `hashbrown`, `libc`, `memchr`,
    `miniz_oxide`, `object`, `rustc_demangle`, musl `__libc_start_main`/`__stdio_write`, LLVM
    `libunwind`), with zero unlisted crates.
  - `packaging/package_release.py` `audit_rust_binaries` passed on all four musl binaries
    (embedded crate versions `addr2line-0.27.1`, `gimli-0.34.0`, `hashbrown-0.17.1`,
    `miniz_oxide-0.9.1`, `rustc-demangle-0.1.28` match `packaging/THIRD_PARTY_LICENSES`
    verbatim); local Rust sysroot `Unicode-3.0.txt` and `GCC-exception-3.1.txt` matched verbatim.
  - `xiryu-kernel/Cargo.lock` and `xiryu-forge-rs/Cargo.lock` carry zero external crates.io
    dependencies (also enforced by `tests/test_release_packaging.py`).
  - A locally packaged musl `xiryu-linux-x86_64.tar.gz` passed `package_release.py verify`,
    `smoke --version 0.3.5`, `tests/archive_e2e.py --home .` (phases A, B and C), and offline
    `mise 2026.10.13` `mise exec` checks (`--version`, `policy.xry` exit 0, `violation.xry`
    exit 1, `check --domain cluster` exit 0) with clean `PATH=/usr/bin:/bin`. `mise registry`
    confirmed `xiryu` is not yet in upstream `jdx/mise`.

Re-check at release time:

- [ ] `release.yml` uses `dtolnay/rust-toolchain@stable`. If the stable Rust at release time
      differs from 1.100.1, the audit in `package` catches crates that are new or no longer
      listed, but not a changed license text of a crate that is already listed. Compare the
      new toolchain's `library/Cargo.lock` versions with the `=== <crate> <version>` lines and
      update the texts that changed.
- [ ] [U] Whether `cadical.exe` actually links winpthreads is not checked. It is listed anyway,
      because MSYS2's libstdc++ uses the posix thread model.
- [ ] Choosing MIT for components that are offered as "MIT OR Apache-2.0" (or with more
      choices) is a decision. Have it reviewed if the project has a legal reviewer.

### 1.3 Dry run before tagging

Pull requests and branch pushes do not trigger `release.yml` ([docs/ci.en.md](ci.en.md)).
Before tagging, open **Actions → Release → Run workflow**, select `main` and leave the tag field empty.
Confirm that all four builds and archive checks passed for the commit you intend to tag.
This dry run does not publish anything. A manual run on a tag or with a tag input publishes the archives.

## 2. First release: what to verify per platform

Tag push `v*` → `build` (4-way matrix) → `release` (downloads the four archives, checks that
there are exactly 4, writes `SHA256SUMS.txt` with `sha256sum`, then `gh release create
--generate-notes` or `gh release upload --clobber`).

What CI already checks for each platform (from `release.yml`):

| Platform | Runner / target | Checked in CI | Not checked in CI (do it by hand) |
| :--- | :--- | :--- | :--- |
| `linux-x86_64` | ubuntu-latest / `x86_64-unknown-linux-musl` | `--protocol` / `--version`; static `cadical` (`file … static`); `package_release.py verify` + `smoke`; archive E2E `tests/archive_e2e.py --home .` ([e2e-tests.en.md](e2e-tests.en.md)); all 5 binaries static; `xiryu check` in `alpine:3.20` and `ubuntu:16.04` | mise install on a real machine |
| `linux-aarch64` | ubuntu-24.04-arm / `aarch64-unknown-linux-musl` | same as linux-x86_64 | mise install on a real aarch64 machine |
| `darwin-aarch64` | macos-latest / `aarch64-apple-darwin` | `--protocol` / `--version`; `cadical` is arm64 only (`lipo -archs`); `verify` + `smoke`; archive E2E (`--home .`) | Gatekeeper behaviour of a downloaded archive; mise |
| `windows-x86_64` | windows-latest / `x86_64-pc-windows-msvc` | `--protocol` / `--version`; `verify` + `smoke`; archive E2E (`--home .`) | startup on clean Windows with `VCRUNTIME140.dll` available and no MSYS2 [U] (see below) |

Checks after the release is published. Run them from the root of a checkout of the released
tag, because `verify` compares the archived notice files and `share/xiryu` with the checkout's:

```bash
TAG=v0.3.5
REPO_DIR="$PWD"                            # checkout of $TAG
REL=/tmp/xiryu-rel
mkdir -p "$REL"
gh release download "$TAG" -R CAPHTECH/xiryu -D "$REL"
ls "$REL"                                  # 4 archives + SHA256SUMS.txt, nothing else
(cd "$REL" && sha256sum -c SHA256SUMS.txt) # macOS: shasum -a 256 -c SHA256SUMS.txt
for a in "$REL"/xiryu-*.tar.gz "$REL"/xiryu-*.zip; do
  python3 "$REPO_DIR/packaging/package_release.py" verify "$a"   # exact member list, notice files and share/xiryu
done
```

The `share/xiryu` text files of v0.9.0's `windows-x86_64` archive have CRLF line endings, so `verify` on Linux and macOS
reports `share/xiryu/domains/approval_flow/domain.json differs`. Apart from the line endings they match the tag.
Later archives have LF on every platform: `.gitattributes` pins it and `package` refuses a bundled file with CRLF.

Then on each platform (host matching the archive), still from the checkout root. Use
`xiryu-<platform>.tar.gz` on Linux / macOS and `xiryu-windows-x86_64.zip` on Windows:

```bash
python3 packaging/package_release.py smoke "$REL/xiryu-<platform>.tar.gz" \
  --examples examples --version 0.3.5
```

`smoke` runs the protocol handshakes, `xiryu --version` (with `--version` it also compares the
version), the bundled `cadical --version`, and `xiryu check` on `examples/poc_rbac/policy.xry`
(exit 0, VERIFIED) and on a three-line violating spec (exit 1). Without Python on `PATH`, it then
runs the cluster DSL checks (exit 0 and 1), `xiryu domain check cluster` and one `xiryu prove`.
Finally it removes the bundled `cadical` and expects exit 2 with "CaDiCaL SAT solver not found",
then removes `xiryu-tt` and expects `xiryu prove` to exit 2 naming `xiryu-tt`. `release.yml` does
not pass `--version` to `smoke`. Its "Verify built binaries" step compares the built `xiryu --version`
with the version written in the workflow, not with the tag, so this is the first place where the
archive is compared against the tag.

Per-platform extras:

- **Linux**: `file xiryu xiryu-forge xiryu-kernel xiryu-tt cadical` → `statically linked` or
  `static-pie linked` for all five.
- **macOS**: `otool -L xiryu xiryu-forge xiryu-kernel xiryu-tt` → only
  `/usr/lib/libSystem.B.dylib`; `otool -L cadical` → system `libc++` + `libSystem`;
  `lipo -archs cadical` → `arm64`; `codesign -dv xiryu` (ad-hoc until §5 is done).
  Download the archive once **with a browser** and confirm that the README's
  `xattr -dr com.apple.quarantine …` workaround is enough.
- **Windows** (PowerShell, in the extracted directory): `.\xiryu.exe --version`,
  `.\xiryu.exe check policy.xry; $LASTEXITCODE`. Check the DLL imports:
  `dumpbin /dependents xiryu.exe cadical.exe` (VS developer prompt) or
  `objdump -p *.exe | grep 'DLL Name'` (MSYS2). In the published v0.3.3 ZIP, `objdump -p`
  showed that `xiryu.exe`, `xiryu-forge.exe`, `xiryu-kernel.exe` and `xiryu-tt.exe` all
  directly import `VCRUNTIME140.dll`. The v0.3.4 and v0.3.5 ZIPs showed the same imports. The direct imports of `cadical.exe` were limited to
  `KERNEL32.dll` and `api-ms-win-crt-*.dll`. Static linkage of MinGW runtime components
  remains unverified [U]. Startup in Windows Sandbox or a fresh VM also remains unverified [U].
- **install.sh** (Linux, macOS): `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --prebuilt`.
  Without `--ref`, it downloads from `releases/latest/download`. Expect the log line for the
  single archive, not "using legacy split archives" or "This release has no bundled Python sources".
- **install.ps1** (Windows): `.\install.ps1 -Prebuilt -Ref v0.3.5` (without `-Prebuilt`, a checkout
  with `cargo` builds from source instead); expect
  `Verified native Windows CLI: xiryu 0.3.5`.

## 3. mise on real machines (Linux / macOS / Windows)

For v0.3.5, [run 49224074123](https://github.com/CAPHTECH/xiryu/actions/runs/49224074123) passed all
five jobs with the [same workflow](https://github.com/CAPHTECH/xiryu/blob/01e5f69132f45c0b3957dae5773cd1e2a78ed16b/.github/workflows/guard-action.yml)
changed to 0.3.5. On all four runners, the seven installed files matched the archive, `policy.xry` gave
VERIFIED (0) and `violation.xry` gave VIOLATION (1). mise logged `using GitHub API digest for checksum verification`.

For v0.3.4, [run 49185600062](https://github.com/CAPHTECH/xiryu/actions/runs/49185600062) passed all
five jobs. The [test workflow](https://github.com/CAPHTECH/xiryu/blob/1191b057c58a6068d759e05747708af17cf9a776/.github/workflows/guard-action.yml)
is the v0.3.3 workflow with the version changed to 0.3.4. It checked out `v0.3.4` and ran
`mise use -v github:CAPHTECH/xiryu@0.3.4` with mise 2026.10.13. On all four runners in the table below,
the seven installed files matched the archive, `policy.xry` gave VERIFIED (0) and `violation.xry` gave
VIOLATION (1). mise again logged `using GitHub API digest for checksum verification`.

The v0.3.3 results follow.

[Run 49104325867](https://github.com/CAPHTECH/xiryu/actions/runs/49104325867) passed all five jobs.
The [test workflow](https://github.com/CAPHTECH/xiryu/blob/84d6746c7b32dc5bb44b40ed22bc186ea1fde72a/.github/workflows/guard-action.yml)
checked out `v0.3.3` and ran `mise use -v github:CAPHTECH/xiryu@0.3.3` with mise 2026.10.13.
On each hosted runner, `mise which xiryu` located the CLI next to the other six files.
The CLI printed `xiryu 0.3.3`.

| Runner | Selected platform | Files matching the archive | `policy.xry` | `violation.xry` |
|---|---|---:|---|---|
| `ubuntu-latest` | `linux-x86_64` | 7/7 | VERIFIED (0) | VIOLATION (1) |
| `ubuntu-24.04-arm` | `linux-aarch64` | 7/7 | VERIFIED (0) | VIOLATION (1) |
| `macos-latest` | `darwin-aarch64` | 7/7 | VERIFIED (0) | VIOLATION (1) |
| `windows-latest` | `windows-x86_64` | 7/7 | VERIFIED (0) | VIOLATION (1) |

mise logged `using GitHub API digest for checksum verification`. The workflow independently downloaded
each platform archive, checked its SHA-256 against `SHA256SUMS.txt`, then compared all seven installed
files byte for byte with the archive contents.

The [first Windows attempt](https://github.com/CAPHTECH/xiryu/actions/runs/49104200638)
stopped during mise setup because `unzip` was missing. The successful run made `unzip` available on
Windows before `jdx/mise-action`. This hosted-runner check leaves the clean Windows and macOS
browser-download checks in §2 open.

For comparison, on Linux x86_64 `mise use github:CAPHTECH/xiryu@v0.3.2` installed only
`xiryu-forge`. The installation command succeeded, but `mise which xiryu` failed.

### Repeat the checks

Use a scratch project directory so that `mise use` writes `./mise.toml` and leaves the global config alone.

Linux / macOS:

```bash
mkdir -p ~/tmp/xiryu-mise-check && cd ~/tmp/xiryu-mise-check
command -v cadical || echo "no cadical on PATH (good: the bundled one must be used)"
mise use -v github:CAPHTECH/xiryu@0.3.5          # writes ./mise.toml; -v shows installer output
mise ls github:CAPHTECH/xiryu
X="$(mise which xiryu)"; echo "$X"
ls -l "$(dirname "$X")"     # xiryu xiryu-forge xiryu-kernel xiryu-tt cadical THIRD_PARTY_LICENSES LICENSE
mise exec -- xiryu --version                     # xiryu 0.3.5
cp /path/to/xiryu/examples/poc_rbac/policy.xry .
mise exec -- xiryu check policy.xry; echo "exit=$?"          # VERIFIED, exit=0
printf 'steps 0\nvar a\nforbid a\n' > violation.xry
mise exec -- xiryu check violation.xry; echo "exit=$?"       # VIOLATION, exit=1
# macOS only: no quarantine attribute on what mise extracted
xattr -l "$X" "$(dirname "$X")/cadical"
```

Windows (PowerShell):

```powershell
New-Item -ItemType Directory -Force "$env:TEMP\xiryu-mise-check" | Set-Location
Get-Command cadical -ErrorAction SilentlyContinue      # should print nothing
mise use -v github:CAPHTECH/xiryu@0.3.5
$X = mise which xiryu; $X                               # ...\xiryu.exe
Get-ChildItem (Split-Path $X)                          # 5 .exe + THIRD_PARTY_LICENSES + LICENSE
mise exec -- xiryu --version
Copy-Item C:\path\to\xiryu\examples\poc_rbac\policy.xry .
mise exec -- xiryu check policy.xry; $LASTEXITCODE     # 0
```

Record the OS, architecture, mise version, selected asset, checksum source, installed paths,
command output and exit codes for each run. Use the workflow above to repeat the independent
archive and file comparisons.

Cleanup: `mise uninstall github:CAPHTECH/xiryu@0.3.5` and remove the scratch directory.

## 4. aqua-registry and mise registry (drafts, not submitted)

The published v0.3.3–v0.3.5 archives are available for both submissions (`packaging/aqua/registry.yaml`
keeps `version_constraint: semver(">= 0.3.3")` as the first single-archive release, validated against
`packaging/package_release.py` by `tests/test_release_packaging.py::AquaRegistryContractTest`).
Use the latest published tag (`v0.3.5` below) in `pkg.yaml` and verification runs.

### 4.1 Local check of the aqua definition (before submitting)

[U] Check the commands against the aqua documentation of the version you use.

```bash
mkdir -p ~/tmp/aqua-xiryu && cd ~/tmp/aqua-xiryu
cat > aqua.yaml <<'EOF'
registries:
  - name: local
    type: local
    path: /path/to/xiryu/packaging/aqua/registry.yaml
packages:
  - name: CAPHTECH/xiryu@v0.3.5
    registry: local
EOF
aqua i
aqua exec -- xiryu --version
aqua exec -- xiryu check /path/to/xiryu/examples/poc_rbac/policy.xry; echo "exit=$?"
```

`registry.yaml` does not list `cadical` under `files`. aqua runs `xiryu` from the package
directory, where it finds the bundled `cadical` (comment in `registry.yaml`). The last command
confirms this: without a `cadical` on `PATH` it must exit 0.

### 4.2 aqua-registry PR (draft)

Follow `aquaproj/aqua-registry`'s CONTRIBUTING at submission time. The comment in
`registry.yaml` says it runs `cmdx t` / `cmdx s` against the real release. Its title convention
and generated files are [U].

Files:

- `pkgs/CAPHTECH/xiryu/registry.yaml`: the `packages:` block of `packaging/aqua/registry.yaml`
- `pkgs/CAPHTECH/xiryu/pkg.yaml`:

  ```yaml
  packages:
    - name: CAPHTECH/xiryu@v0.3.5
  ```

Title: `feat(CAPHTECH/xiryu): add CAPHTECH/xiryu`

Body:

```markdown
[CAPHTECH/xiryu](https://github.com/CAPHTECH/xiryu): AI-forged DSFLs verified by minimal
trusted proof kernels (DRAT and dependent types).

- From v0.3.3, each release has one flat archive per platform:
  `xiryu-linux-{x86_64,aarch64}.tar.gz`, `xiryu-darwin-aarch64.tar.gz` and
  `xiryu-windows-x86_64.zip`, plus
  `SHA256SUMS.txt` (used as the checksum file).
- The archive contains `xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt` and a bundled
  `cadical` SAT solver. The Windows Rust binaries require `VCRUNTIME140.dll`.
  `xiryu` finds `cadical` next to itself, so `cadical` is not exposed
  through `files`.
- Releases up to v0.3.2 only have split archives and are marked `no_asset`.
- Supported: linux/amd64, linux/arm64, darwin/arm64, windows/amd64.

Tested with `cmdx t CAPHTECH/xiryu` (output below).
```

### 4.3 mise registry PR (draft)

After the aqua package is merged. The entry format below follows the README
(`backends = ["aqua:CAPHTECH/xiryu", "github:CAPHTECH/xiryu"]`). jdx/mise's current registry
layout, required fields (e.g. `description`, `test`) and acceptance policy are [U]: check the
repository at submission time.

```toml
[tools.xiryu]
description = "AI-forged DSFLs verified by minimal trusted proof kernels (DRAT and dependent types)"
backends = ["aqua:CAPHTECH/xiryu", "github:CAPHTECH/xiryu"]
test = ["xiryu --version", "xiryu {{version}}"]
```

Title: `registry: add xiryu`

Body:

```markdown
Adds `xiryu` (https://github.com/CAPHTECH/xiryu), a formal-verification CLI.
Primary backend is the aqua package `CAPHTECH/xiryu` (aquaproj/aqua-registry#<PR>); the GitHub
backend works with the same per-platform release archives.

Checked: `mise use xiryu@0.3.5 && xiryu --version` on <OS list>.
```

After both are merged: check `mise use xiryu` with the procedure in §3, replacing
`github:CAPHTECH/xiryu@0.3.5` with `xiryu@0.3.5`. Then the README can drop "short name needs
the registry entry".

## 5. Apple code signing and notarization (macOS archives)

Current state (README "macOS Gatekeeper"): the binaries are not signed or notarized. The arm64
binaries carry only the linker's ad-hoc signature. `build_cadical.sh` deliberately does not
strip the macOS `cadical`, because stripping would invalidate that ad-hoc signature.

### 5.1 Required repository secrets (names only; proposal)

| Secret | Content |
| :--- | :--- |
| `APPLE_DEVELOPER_ID_P12_BASE64` | "Developer ID Application" certificate + private key, `.p12`, base64 |
| `APPLE_DEVELOPER_ID_P12_PASSWORD` | password of that `.p12` |
| `APPLE_TEAM_ID` | Apple Developer team ID (used in the signing identity and for checks) |
| `APPLE_NOTARY_KEY_ID` | App Store Connect API key ID (for `notarytool`) |
| `APPLE_NOTARY_ISSUER_ID` | App Store Connect API issuer ID |
| `APPLE_NOTARY_KEY_P8_BASE64` | the API key `.p8`, base64 |

(Alternative to the API key: `APPLE_ID` + `APPLE_APP_SPECIFIC_PASSWORD` with `notarytool
--apple-id/--password/--team-id`.) A temporary keychain password can be generated in the job
and does not need to be a secret. [R] Put the secrets in a protected GitHub environment
used only by tag builds. Untagged builds (branch dispatches without a tag) must not see them,
and they must keep working unsigned.

### 5.2 Steps (to add to `release.yml`, macOS matrix entry only; not implemented)

Place them after "Build pinned CaDiCaL (macOS…)" and before "Package single release archive",
so that `package_release.py package` puts signed files into the archive and the `verify` /
`smoke` steps that follow test the signed files. Guard them with
`if: runner.os == 'macOS' && github.event_name != 'pull_request'`.

1. Import the certificate into a temporary keychain (`security create-keychain`,
   `security import … -T /usr/bin/codesign`, `security set-key-partition-list -S
   apple-tool:,apple: …`, `security list-keychains -d user -s …`).
2. Sign the five Mach-O files with hardened runtime and a secure timestamp:

   ```bash
   set -euo pipefail
   TARGET="${{ matrix.target }}"               # as in the existing build steps
   ID="Developer ID Application: <Name> (${{ secrets.APPLE_TEAM_ID }})"
   for f in "xiryu-kernel/target/$TARGET/release/xiryu-kernel" \
            "xiryu-kernel/target/$TARGET/release/xiryu-tt" \
            "xiryu-forge-rs/target/$TARGET/release/xiryu-forge" \
            "xiryu-forge-rs/target/$TARGET/release/xiryu" \
            dist/cadical/cadical; do
     codesign --force --timestamp --options runtime --sign "$ID" "$f"
     codesign --verify --strict --verbose=2 "$f"
   done
   ```
3. Notarize: put the five signed files in a zip (`ditto -c -k` or `zip -j`). [R] notarytool
   takes zip / dmg / pkg, not `.tar.gz`. Then run
   `xcrun notarytool submit notarize.zip --key AuthKey.p8 --key-id "$APPLE_NOTARY_KEY_ID"
   --issuer "$APPLE_NOTARY_ISSUER_ID" --wait` and fail the job unless the status is
   `Accepted` (`xcrun notarytool log <id>` shows why on failure).
4. [R] Stapling is not possible for bare command-line executables or for `.tar.gz`. Gatekeeper
   checks the notarization ticket online when a quarantined file is first run. Keep the
   README's `xattr` note for offline machines.
5. Continue with the existing "Package single release archive", "Verify archive layout" and
   "Smoke-test" steps unchanged.

[R] The hardened runtime should not need entitlements: xiryu only spawns child processes
(`cadical`, kernels, `python3` for delegated commands) and uses no JIT or dynamic code loading.
If a notarized build fails to start anything, check that first.

### 5.3 Verify on a Mac after the signed release

```bash
codesign -dv --verbose=4 xiryu 2>&1 | grep -E 'Authority|TeamIdentifier|flags'   # Developer ID, runtime
spctl --assess --type execute -vv ./xiryu      # [U] expected: accepted, source=Notarized Developer ID
```

Do this for an archive downloaded with a browser (quarantined) on a Mac with Apple Silicon.
Then update the README's "macOS Gatekeeper" section (owner).

## 6. Release status and remaining owner steps

### Completed locally and in CI

- [x] Publish `v0.3.3`, `v0.3.4`, and `v0.3.5` (forge protocol 9), verify all four archives and checksums (§2), and verify `mise use github:CAPHTECH/xiryu` on all four hosted platforms (§3).
- [x] Audit `x86_64-unknown-linux-musl` static-pie linkage (`NEEDED=[]`, `nm` symbol check), zero external `Cargo.lock` dependencies, `packaging/THIRD_PARTY_LICENSES` completeness, `packaging/aqua/registry.yaml` contract (`AquaRegistryContractTest`), `.pre-commit-hooks.yaml`, local musl archive `package`/`verify`/`smoke`/`archive_e2e.py`, and offline `mise exec` (§1.2).

### Remaining external-only owner actions (require external machines, credentials, or upstream PRs)

- [ ] **Release-time license / toolchain re-check (§1.2)**: whenever `dtolnay/rust-toolchain@stable` moves past Rust 1.100.1 or MSYS2 updates `mingw-w64-crt` / `mingw-w64-winpthreads`, compare crate versions and license texts, confirm whether `cadical.exe` links `winpthreads`, and have the MIT license selection reviewed if legal review is required.
- [ ] **Real-machine manual checks (§2)**:
  - Apple Silicon Mac: download `xiryu-darwin-aarch64.tar.gz` via a browser (quarantined) and verify the README's `xattr -dr com.apple.quarantine …` workaround plus `otool -L` / `lipo -archs`.
  - Clean Windows VM / Windows Sandbox (with `VCRUNTIME140.dll` and no MSYS2): verify `xiryu.exe` and `cadical.exe` startup and `install.ps1 -Prebuilt -Ref v0.3.5`.
  - Linux x86_64 / aarch64 physical machine: optional non-CI `mise use github:CAPHTECH/xiryu@0.3.5` check.
- [ ] **Upstream registry submissions (§4)**:
  1. Run local `aqua i` check (§4.1) on a machine with `aqua` + network access.
  2. Submit `pkgs/CAPHTECH/xiryu/{registry.yaml,pkg.yaml}` PR to `aquaproj/aqua-registry` and run `cmdx t CAPHTECH/xiryu` (§4.2).
  3. After `aqua-registry` merges, submit `[tools.xiryu]` PR to `jdx/mise` registry, verify `mise use xiryu@0.3.5`, and drop the README "short name needs the registry entry" note (§4.3).
- [ ] **Apple Developer code signing and notarization (§5)**: obtain Developer ID Application certificate + App Store Connect API key, configure the 6 protected-environment secrets (§5.1), add the macOS signing/notarization step to `.github/workflows/release.yml` (§5.2), verify `codesign -dv` / `spctl --assess` on a quarantined download (§5.3), and update the README's "macOS Gatekeeper" section.
