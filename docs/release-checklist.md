# Release checklist (first single-archive release and distribution follow-ups)

Issue #34. This page lists what to check when the first release with the single per-platform
archive (Issue #24 / PR #30) is cut, and what is still needed for mise, aqua and Apple
signing. Nothing here has been run against a published release yet: the release, the
registry submissions and the signing setup are owner steps.

Markers: **[U]** not confirmed, **[R]** inferred (the reason is given next to it).

Files this page is based on: `.github/workflows/release.yml`, `packaging/package_release.py`,
`packaging/build_cadical.sh`, `packaging/THIRD_PARTY_LICENSES`, `packaging/aqua/registry.yaml`,
`install.sh`, `install.ps1`, `.pre-commit-hooks.yaml`. The repository has no `mise.toml` /
`.mise.toml`; mise is only used as a client (`mise use github:CAPHTECH/xiryu`).

## 1. Before tagging

### 1.1 Version bump

`release.yml` checks the version that the built `xiryu` prints, so the tag, the sources and the
workflow must agree. Places that currently say `0.3.2` (from `git grep -n '0\.3\.2'`):

| File | What |
| :--- | :--- |
| `xiryu-kernel/Cargo.toml`, `xiryu-forge-rs/Cargo.toml`, `xiryu-forge-rs/crates/*/Cargo.toml` | crate versions (then `cargo update -w` or a build to refresh both `Cargo.lock` files) |
| `xiryu-forge-rs/src/cli/tools.rs` | `pub const VERSION` (`xiryu --version`) |
| `xiryu.py` | `VERSION` |
| `.github/workflows/release.yml` | step "Verify built binaries": `= "xiryu 0.3.2"` |
| `.github/workflows/ci.yml` | two Windows checks `-ne "xiryu 0.3.2"` |
| `tests/test_install.py` | several `xiryu 0.3.2` expectations |
| `packaging/aqua/registry.yaml` | `version_constraint: semver(">= 0.3.3")` assumes the first single-archive release is v0.3.3; change it if the tag differs |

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
  `package` on each of the five platforms, a new Rust toolchain that links another crate stops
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

`release.yml` does not run on pull requests ([docs/ci.en.md](ci.en.md)). It runs all five builds and their
checks on every push to `main`, and by hand (**Actions → Release → Run workflow**, tag left empty) on any
branch, e.g. a PR branch that touches `.github/workflows/release.yml` or `packaging/**`. In both cases the
`release` job (it runs only for a `v*` tag push or a dispatch with a tag) does not publish anything. Before
tagging, confirm that the Release run for `main`'s head is green for all five platforms.

## 2. First release: what to verify per platform

Tag push `v*` → `build` (5-way matrix) → `release` (downloads the five archives, checks that
there are exactly 5, writes `SHA256SUMS.txt` with `sha256sum`, then `gh release create
--generate-notes` or `gh release upload --clobber`).

What CI already checks for each platform (from `release.yml`):

| Platform | Runner / target | Checked in CI | Not checked in CI (do it by hand) |
| :--- | :--- | :--- | :--- |
| `linux-x86_64` | ubuntu-latest / `x86_64-unknown-linux-musl` | `--protocol` / `--version`; static `cadical` (`file … static`); `package_release.py verify` + `smoke`; archive E2E `tests/archive_e2e.py --home .` ([e2e-tests.en.md](e2e-tests.en.md)); all 5 binaries static; `xiryu check` in `alpine:3.20` and `ubuntu:16.04` | mise install on a real machine |
| `linux-aarch64` | ubuntu-24.04-arm / `aarch64-unknown-linux-musl` | same as linux-x86_64 | mise install on a real aarch64 machine |
| `darwin-aarch64` | macos-latest / `aarch64-apple-darwin` | `--protocol` / `--version`; `cadical` is universal (`lipo -archs`); `verify` + `smoke`; archive E2E (`--home .`) | Gatekeeper behaviour of a downloaded archive; mise |
| `darwin-x86_64` | macos-latest (arm64 host) / `x86_64-apple-darwin` | `native_exec: false` skips the `--protocol` / `--version` checks of "Verify built binaries" and the native smoke step. Instead: `cadical` is universal (`lipo -archs`); `verify`; step "Archive E2E under Rosetta 2": `xiryu` and `xiryu-kernel` are x86_64 only (`lipo -archs`), then `smoke` (includes the `--protocol` handshakes and a `xiryu --version` starting with `xiryu `) and `tests/archive_e2e.py --home . --emulated`: the archive's x86_64 binaries run under Rosetta 2, while the harness and the commands handed to `xiryu.py` run on the runner's own Python [R: `release.yml` uses setup-python's `python` on the arm64 runner]; whether `smoke` runs the x86_64 slice of the universal `cadical` is not known [U] | real Intel hardware (CI runs only under Rosetta 2 translation); the exact `xiryu --version` string; the full `approval_flow` gate on this archive (`--emulated` runs two `domain check --case` runs instead, [e2e-tests.en.md](e2e-tests.en.md)) |
| `windows-x86_64` | windows-latest / `x86_64-pc-windows-msvc` | `--protocol` / `--version`; `verify` + `smoke`; archive E2E (`--home .`) | that `xiryu.exe` and `cadical.exe` start on a clean Windows without MSYS2 or the VC++ redistributable [U] (see below) |

Checks after the release is published. Run them from the root of a checkout of the released
tag, because `verify` compares the archived notice files with the checkout's:

```bash
TAG=v0.3.3
REPO_DIR="$PWD"                            # checkout of $TAG
REL=/tmp/xiryu-rel
mkdir -p "$REL"
gh release download "$TAG" -R CAPHTECH/xiryu -D "$REL"
ls "$REL"                                  # 5 archives + SHA256SUMS.txt, nothing else
(cd "$REL" && sha256sum -c SHA256SUMS.txt) # macOS: shasum -a 256 -c SHA256SUMS.txt
for a in "$REL"/xiryu-*.tar.gz "$REL"/xiryu-*.zip; do
  python3 "$REPO_DIR/packaging/package_release.py" verify "$a"   # exact flat member list + notice files
done
```

Then on each platform (host matching the archive), still from the checkout root. Use
`xiryu-<platform>.tar.gz` on Linux / macOS and `xiryu-windows-x86_64.zip` on Windows:

```bash
python3 packaging/package_release.py smoke "$REL/xiryu-<platform>.tar.gz" \
  --examples examples --version 0.3.3
```

`smoke` runs the protocol handshakes, `xiryu --version` (with `--version` it also compares the
version), `xiryu check` on `examples/poc_rbac/policy.xry` (exit 0, VERIFIED) and on a
one-line violating spec (exit 1), and finally removes the bundled `cadical` and expects exit 2
with "CaDiCaL SAT solver not found". `release.yml` does not pass `--version`, so this is the
first place where the version is compared against the tag.

Per-platform extras:

- **Linux**: `file xiryu xiryu-forge xiryu-kernel xiryu-tt cadical` → `statically linked` or
  `static-pie linked` for all five.
- **macOS**: `otool -L xiryu xiryu-forge xiryu-kernel xiryu-tt` → only
  `/usr/lib/libSystem.B.dylib`; `otool -L cadical` → system `libc++` + `libSystem`;
  `lipo -archs cadical` → `x86_64 arm64`; `codesign -dv xiryu` (ad-hoc until §5 is done).
  Download the archive once **with a browser** and confirm that the README's
  `xattr -dr com.apple.quarantine …` workaround is enough.
- **Windows** (PowerShell, in the extracted directory): `.\xiryu.exe --version`,
  `.\xiryu.exe check policy.xry; $LASTEXITCODE`. Check the DLL imports:
  `dumpbin /dependents xiryu.exe cadical.exe` (VS developer prompt) or
  `objdump -p cadical.exe | grep 'DLL Name'` (MSYS2). [U] The MSVC build may import
  `VCRUNTIME140.dll`, which a clean Windows does not always have. `cadical.exe` should import
  only system DLLs: the CI smoke runs with MSYS2 possibly on `PATH`, so a dynamically linked
  `libstdc++-6.dll` would not be noticed there [R]. Run once in Windows Sandbox or a fresh VM.
- **install.sh** (Linux, macOS): `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --prebuilt`.
  Without `--ref`, it downloads from `releases/latest/download`. Expect the log line for the
  single archive, not "using legacy split archives".
- **install.ps1** (Windows): `.\install.ps1 -Prebuilt -Ref v0.3.3` (without `-Prebuilt`, a checkout
  with `cargo` builds from source instead, `install.ps1` line 144); expect
  `Verified native Windows CLI: xiryu 0.3.3`.

## 3. mise on real machines (Linux / macOS / Windows)

PR #30 checked `mise use github:CAPHTECH/xiryu` only once, on Linux x86_64, against a fake
GitHub API. Do this once per OS (ideally Linux x86_64, Linux aarch64, macOS arm64, macOS
x86_64, Windows x86_64) after the release is public. Use a scratch project directory so that
`mise use` writes `./mise.toml` and leaves the global config alone.

Linux / macOS:

```bash
mkdir -p ~/tmp/xiryu-mise-check && cd ~/tmp/xiryu-mise-check
command -v cadical || echo "no cadical on PATH (good: the bundled one must be used)"
mise use -v github:CAPHTECH/xiryu@0.3.3          # writes ./mise.toml; -v shows installer output
mise ls github:CAPHTECH/xiryu
X="$(mise which xiryu)"; echo "$X"
ls -l "$(dirname "$X")"     # xiryu xiryu-forge xiryu-kernel xiryu-tt cadical THIRD_PARTY_LICENSES LICENSE
mise exec -- xiryu --version                     # xiryu 0.3.3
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
mise use -v github:CAPHTECH/xiryu@0.3.3
$X = mise which xiryu; $X                               # ...\xiryu.exe
Get-ChildItem (Split-Path $X)                          # 5 .exe + THIRD_PARTY_LICENSES + LICENSE
mise exec -- xiryu --version
Copy-Item C:\path\to\xiryu\examples\poc_rbac\policy.xry .
mise exec -- xiryu check policy.xry; $LASTEXITCODE     # 0
```

Record for each run: OS / arch, `mise --version`, the commands' output and exit codes. Also check
these [U] points:

- [ ] whether mise picked the right asset by itself (the README says it selects by OS/arch name);
- [ ] whether mise verified the download against `SHA256SUMS.txt` (the README says so; look for
      a checksum line in the `-v` output);
- [ ] whether `mise which xiryu` resolves into the flat install directory (no `bin/` in the
      archive) on every OS;
- [ ] that `mise use github:CAPHTECH/xiryu@v0.3.2` (split archives) fails clearly, as the README
      says it does.

Cleanup: `mise uninstall github:CAPHTECH/xiryu@0.3.3` and remove the scratch directory.

## 4. aqua-registry and mise registry (drafts, not submitted)

Both need the published single-archive release first.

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
  - name: CAPHTECH/xiryu@v0.3.3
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
    - name: CAPHTECH/xiryu@v0.3.3
  ```

Title: `feat(CAPHTECH/xiryu): add CAPHTECH/xiryu`

Body:

```markdown
[CAPHTECH/xiryu](https://github.com/CAPHTECH/xiryu): AI-forged DSFLs verified by minimal
trusted proof kernels (DRAT and dependent types).

- From v0.3.3, each release has one flat archive per platform:
  `xiryu-{linux,darwin}-{x86_64,aarch64}.tar.gz` and `xiryu-windows-x86_64.zip`, plus
  `SHA256SUMS.txt` (used as the checksum file).
- The archive contains `xiryu`, `xiryu-forge`, `xiryu-kernel`, `xiryu-tt` and a bundled
  `cadical` (SAT solver; static on Linux and Windows, linked only against system libraries on
  macOS). `xiryu` finds `cadical` next to itself, so `cadical` is not exposed
  through `files`.
- Releases up to v0.3.2 only have split archives and are marked `no_asset`.
- Supported: linux/amd64, linux/arm64, darwin/amd64, darwin/arm64, windows/amd64.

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

Checked: `mise use xiryu@0.3.3 && xiryu --version` on <OS list>.
```

After both are merged: check `mise use xiryu` with the procedure in §3, replacing
`github:CAPHTECH/xiryu@0.3.3` with `xiryu@0.3.3`. Then the README can drop "short name needs
the registry entry".

## 5. Apple code signing and notarization (macOS archives)

Current state (README "macOS Gatekeeper"): the binaries are not signed or notarized. arm64
slices carry only the linker's ad-hoc signature. `build_cadical.sh` deliberately does not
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
used only by tag builds. Untagged builds (pushes to `main`, dispatches without a tag) must not see them,
and they must keep working unsigned.

### 5.2 Steps (to add to `release.yml`, macOS matrix entries only; not implemented)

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

   `dist/cadical/cadical` is the universal binary built for both darwin jobs. Each job signs
   its own copy, and `codesign` signs both slices.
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

Do this for an archive downloaded with a browser (quarantined) on both arm64 and x86_64 Macs.
Then update the README's "macOS Gatekeeper" section (owner).

## 6. Summary of owner-only steps

- [ ] Re-check the items in §1.2 (Rust toolchain version vs. the listed crate texts, the
      MSYS2 mingw-w64 commit, winpthreads).
- [ ] Version bump (§1.1), tag `v0.3.3` (or the chosen version), watch `release.yml`.
- [ ] Per-platform checks (§2), including darwin-x86_64 and a clean Windows.
- [ ] mise on real Linux / macOS / Windows (§3); tick Issue #34's second box with the recorded output.
- [ ] Local aqua check, then the aqua-registry PR, then the mise registry PR (§4).
- [ ] Apple Developer ID certificate + API key, secrets (§5.1), the `release.yml` steps (§5.2),
      verification (§5.3).
