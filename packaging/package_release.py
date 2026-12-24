#!/usr/bin/env python3
"""Build, verify and smoke-test the single per-platform xiryu release archive (Issue #24).

One archive per platform carries everything needed to verify specs without Python, Cargo
or a separately installed solver:

    xiryu, xiryu-forge, xiryu-kernel, xiryu-tt, cadical   (`.exe` on Windows)
    THIRD_PARTY_LICENSES                                  (CaDiCaL, Rust std, musl, ... licenses)
    LICENSE                                               (xiryu, Apache-2.0)
    share/xiryu/                                          (Python sources and the agent skill)

``share/xiryu`` holds the files tracked by git under BUNDLE_PATHS. ``xiryu`` finds it next to itself
and runs the delegated commands from it (they need Python 3.11+), so no checkout is needed.

Archive names: ``xiryu-<platform>.tar.gz`` (Linux / macOS) and ``xiryu-<platform>.zip``
(Windows). ``xiryu`` finds ``cadical``, ``xiryu-kernel`` and ``xiryu-tt`` next to itself,
so extracting the archive anywhere (``mise use github:CAPHTECH/xiryu``, ``install.sh``,
``install.ps1`` or by hand) is enough.

Subcommands:
    package  --platform P --kernel-dir D --forge-dir D --cadical F [--out-dir dist]
    verify   ARCHIVE [--platform P]       exact member set, regular files, modes
    smoke    ARCHIVE --examples DIR       extract, then run the CLI with no PATH/env solver
    sums     DIR                          write DIR/SHA256SUMS.txt over the release archives

Pure standard library; runs on the Linux, macOS and Windows release runners.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

PLATFORMS = (
    "linux-x86_64",
    "linux-aarch64",
    "darwin-aarch64",
    "windows-x86_64",
)
BINARIES = ("xiryu", "xiryu-forge", "xiryu-kernel", "xiryu-tt", "cadical")
TEXT_FILES = ("THIRD_PARTY_LICENSES", "LICENSE")
BUNDLE_PREFIX = "share/xiryu/"
# The example is the installer's smoke check.
BUNDLE_PATHS = (
    "xiryu-forge",
    "domains",
    "scripts",
    "skills/xiryu",
    "examples/poc_rbac/policy.xry",
)
# install.sh and install.ps1 accept only these characters in member names.
_BUNDLE_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)+")
THIRD_PARTY_LICENSES = HERE / "THIRD_PARTY_LICENSES"
CADICAL_SHA = "f13d74439a5b5c963ac5b02d05ce93a8098018b8"
# Third-party components the release binaries bundle or statically link (Issue #34). Each must
# have a section in THIRD_PARTY_LICENSES whose heading line starts with the name and whose body
# carries a license text. See docs/release-checklist.md.
LICENSE_COMPONENTS = (
    "CaDiCaL SAT solver",
    "Rust standard library",
    "Rust compiler-builtins",
    "Rust standard library dependencies",
    "musl libc",
    "LLVM libunwind",
    "GCC runtime libraries",
    "MinGW-w64 runtime",
)
# A license text that could not be obtained is marked with this string; packaging fails while
# any such marker remains (fail closed instead of shipping an incomplete notice file).
LICENSE_TEXT_MISSING = "[LICENSE-TEXT-MISSING]"
# Phrases of the license grants the sections quote; every section and `=== ` entry needs one.
_LICENSE_GRANTS = (
    "Permission is hereby granted",
    "Apache License",
    "Redistribution and use in source and binary forms",
    "GCC RUNTIME LIBRARY EXCEPTION",
)
_MIN_SECTION_LINES = 15

# Fixed timestamp so the same inputs give byte-identical archives (SOURCE_DATE_EPOCH wins).
DEFAULT_EPOCH = 315532800  # 1980-01-01, the earliest time a zip entry can carry

EXPECTED_PROTOCOLS = {
    "xiryu-kernel": ("--protocol", "xiryu-kernel protocol 2"),
    "xiryu-tt": ("--protocol", "xiryu-tt protocol 2"),
    "xiryu-forge": ("--protocol", "xiryu-forge protocol 9"),
}


class PackagingError(RuntimeError):
    pass


def is_windows(platform: str) -> bool:
    return platform.startswith("windows-")


def archive_name(platform: str) -> str:
    if platform not in PLATFORMS:
        raise PackagingError(f"unknown platform {platform!r} (expected one of {', '.join(PLATFORMS)})")
    return f"xiryu-{platform}.zip" if is_windows(platform) else f"xiryu-{platform}.tar.gz"


def platform_of_archive(name: str) -> str:
    for p in PLATFORMS:
        if name == archive_name(p):
            return p
    raise PackagingError(f"not a xiryu release archive name: {name!r}")


def binary_names(platform: str) -> list[str]:
    exe = ".exe" if is_windows(platform) else ""
    return [f"{b}{exe}" for b in BINARIES]


def bundle_sources() -> dict[str, Path]:
    """{archive member: checkout file} for `share/xiryu`. Only files tracked by git, so local domains,
    caches and build output never reach a release. A file with CRLF line endings is refused: every
    archive must hold the bytes of the tag, also when it is built on Windows."""
    proc = subprocess.run(["git", "ls-files", "-z", "--", *BUNDLE_PATHS], cwd=REPO, capture_output=True)
    if proc.returncode != 0:
        raise PackagingError(f"git ls-files failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    names = [n for n in proc.stdout.decode("utf-8").split("\0") if n]
    for path in BUNDLE_PATHS:
        if not any(n == path or n.startswith(path + "/") for n in names):
            raise PackagingError(f"no tracked files for bundled path {path}")
    out: dict[str, Path] = {}
    for n in names:
        if not _BUNDLE_NAME_RE.fullmatch(n):
            raise PackagingError(f"bundled file name the installers would refuse: {n!r}")
        src = REPO / n
        if src.is_symlink() or not src.is_file():
            raise PackagingError(f"bundled path is not a regular file: {n}")
        if b"\r\n" in src.read_bytes():
            raise PackagingError(f"bundled file has CRLF line endings: {n} (set eol=lf in .gitattributes and check it out again)")
        out[BUNDLE_PREFIX + n] = src
    return out


def expected_members(platform: str) -> list[str]:
    return sorted(binary_names(platform) + list(TEXT_FILES) + list(bundle_sources()))


def _epoch() -> int:
    raw = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    return int(raw) if raw else DEFAULT_EPOCH


def license_sections(text: str) -> dict[str, list[str]]:
    """Split THIRD_PARTY_LICENSES into {component: body lines}. A section starts at a line whose
    text before two spaces + "(" is a LICENSE_COMPONENTS name and runs to the next such line
    (license texts contain their own ---- / ==== rulers, so rulers are not used as delimiters)."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.replace("\r\n", "\n").split("\n"):
        name = line.split("  (")[0].strip()
        if name in LICENSE_COMPONENTS:
            if name in sections:
                raise PackagingError(f"{THIRD_PARTY_LICENSES}: duplicate section {name!r}")
            current = name
            sections[name] = []
        elif current is not None:
            sections[current].append(line)
    return sections


def check_license_file(text: str) -> None:
    """Fail closed unless every component has a section with a license text in it."""
    if LICENSE_TEXT_MISSING in text:
        raise PackagingError(
            f"{THIRD_PARTY_LICENSES} still contains {LICENSE_TEXT_MISSING}: a required license text is missing"
        )
    sections = license_sections(text)
    missing = [c for c in LICENSE_COMPONENTS if c not in sections]
    if missing:
        raise PackagingError(f"{THIRD_PARTY_LICENSES} has no section for: {', '.join(missing)}")
    for name, body in sections.items():
        joined = "\n".join(body)
        if len([l for l in body if l.strip()]) < _MIN_SECTION_LINES or not any(g in joined for g in _LICENSE_GRANTS):
            raise PackagingError(f"{THIRD_PARTY_LICENSES}: section {name!r} has no license text")
        entries = re.split(r"(?m)^(=== .*)$", joined)
        for head, entry in zip(entries[1::2], entries[2::2]):
            if not any(g in entry for g in _LICENSE_GRANTS):
                raise PackagingError(f"{THIRD_PARTY_LICENSES}: entry {head!r} has no license text")


_CRATE_DIR_RE = re.compile(
    rb"(?:[/\\]rust[/\\]deps|[/\\]\.?cargo[/\\]registry[/\\](?:src[/\\])?[^/\\\x00-\x20\"'*<>|]+)"
    rb"[/\\]([^/\\\x00-\x20\"'*<>|]*)"
)
_LIBRARY_DIR_RE = re.compile(
    rb"[/\\]rustc[/\\][0-9a-f]{40}[/\\]library[/\\]([^/\\\x00-\x20\"'*<>|]*)"
    rb"(?:[/\\][^/\\\x00-\x20\"'*<>|]+[/\\]\.\.[/\\]\.\.[/\\]([^/\\\x00-\x20\"'*<>|]*))?"
)
_CRATE_RE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_-]*?)-(\d+\.\d+\.\d+)(?:[-+][0-9A-Za-z.+-]*)?")
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


def embedded_rust_sources(data: bytes) -> tuple[set[str], set[str], set[str]]:
    """Source paths the Rust toolchain embedded in a binary (panic locations, symbols).

    Returns (crates.io crate names, rustc library/ component names, unparseable segments).
    Recognizes remapped `/rust/deps/<crate>-<ver>`, `/cargo/registry/<hash>/<crate>-<ver>`,
    unremapped `.../.cargo/registry/src/<index>/<crate>-<ver>`, `/rustc/<sha>/library/<dir>`
    (including `library/std/src/../../backtrace`), with `/` or `\\` separators."""
    crates: set[str] = set()
    library: set[str] = set()
    bad: set[str] = set()
    for m in _CRATE_DIR_RE.finditer(data):
        seg = m.group(1).decode("latin-1")
        c = _CRATE_RE.match(seg)
        if c:
            crates.add(c.group(1))
        else:
            bad.add(m.group(0).decode("latin-1"))
    for m in _LIBRARY_DIR_RE.finditer(data):
        for g in m.groups():
            if g is None:
                continue
            seg = g.decode("latin-1")
            n = _NAME_RE.match(seg)
            if n and n.group(0) == seg:
                library.add(seg)
            else:
                bad.add(m.group(0).decode("latin-1"))
    return crates, library, bad


def licensed_rust_sources(text: str) -> tuple[set[str], set[str]]:
    """(crate names with a `=== <name> ` entry, library/ dirs named on `Covers library/:` lines)."""
    crates = set(re.findall(r"(?m)^=== ([A-Za-z0-9_-]+) ", text))
    library: set[str] = set()
    for line in re.findall(r"(?m)^Covers library/:(.*)$", text):
        library.update(x.strip() for x in line.split(",") if x.strip())
    return crates, library


def audit_rust_binaries(binaries: list[Path], text: str) -> None:
    """Fail closed if a binary embeds a crate / library component without a license entry, or a
    crate path this parser cannot read."""
    lic_crates, lic_library = licensed_rust_sources(text)
    problems: list[str] = []
    for b in binaries:
        crates, library, bad = embedded_rust_sources(b.read_bytes())
        for c in sorted(crates - lic_crates):
            problems.append(f"{b.name}: crate {c!r} is not in THIRD_PARTY_LICENSES")
        for d in sorted(library - lic_library):
            problems.append(f"{b.name}: library/{d} is not covered by THIRD_PARTY_LICENSES")
        for x in sorted(bad):
            problems.append(f"{b.name}: unparseable embedded source path {x!r}")
    if problems:
        raise PackagingError("license audit failed:\n  " + "\n  ".join(problems))


def _check_license_text(cadical: Path) -> None:
    """THIRD_PARTY_LICENSES must quote the built CaDiCaL revision's LICENSE verbatim and have a
    license text for every component."""
    text = THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
    check_license_file(text)
    if CADICAL_SHA not in text:
        raise PackagingError(f"{THIRD_PARTY_LICENSES} does not name pinned CaDiCaL revision {CADICAL_SHA}")
    lic = cadical.with_name(cadical.name + ".LICENSE")
    if lic.is_file():
        upstream = lic.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        if upstream not in text.replace("\r\n", "\n"):
            raise PackagingError(
                f"{THIRD_PARTY_LICENSES} does not contain the CaDiCaL LICENSE from {lic} verbatim"
            )


def package(platform: str, kernel_dir: Path, forge_dir: Path, cadical: Path, out_dir: Path) -> Path:
    exe = ".exe" if is_windows(platform) else ""
    sources = {
        f"xiryu{exe}": forge_dir / f"xiryu{exe}",
        f"xiryu-forge{exe}": forge_dir / f"xiryu-forge{exe}",
        f"xiryu-kernel{exe}": kernel_dir / f"xiryu-kernel{exe}",
        f"xiryu-tt{exe}": kernel_dir / f"xiryu-tt{exe}",
        f"cadical{exe}": cadical,
        "THIRD_PARTY_LICENSES": THIRD_PARTY_LICENSES,
        "LICENSE": REPO / "LICENSE",
        **bundle_sources(),
    }
    for name, src in sources.items():
        if not src.is_file():
            raise PackagingError(f"missing input for {name}: {src}")
    _check_license_text(cadical)
    rust_bins = [sources[n] for n in sorted(sources) if n in set(binary_names(platform)) and not n.startswith("cadical")]
    audit_rust_binaries(rust_bins, THIRD_PARTY_LICENSES.read_text(encoding="utf-8"))

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / archive_name(platform)
    epoch = _epoch()
    binaries = set(binary_names(platform))
    names = sorted(sources)
    if is_windows(platform):
        import time

        date_time = time.gmtime(max(epoch, DEFAULT_EPOCH))[:6]
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                info = zipfile.ZipInfo(name, date_time=date_time)
                info.compress_type = zipfile.ZIP_DEFLATED
                mode = 0o755 if name in binaries else 0o644
                info.external_attr = (stat.S_IFREG | mode) << 16
                info.create_system = 3  # unix, so the mode bits above are honored by unzip
                zf.writestr(info, sources[name].read_bytes())
    else:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for name in names:
                data = sources[name].read_bytes()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = epoch
                info.mode = 0o755 if name in binaries else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.type = tarfile.REGTYPE
                tf.addfile(info, io.BytesIO(data))
        with open(out, "wb") as fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=fh, mtime=epoch, compresslevel=9) as gz:
                gz.write(buf.getvalue())
    return out


def verify(archive: Path, platform: str | None = None) -> list[str]:
    """Exact member set, regular files only, executable binaries, bundled files identical to this
    checkout's. Returns members."""
    plat = platform or platform_of_archive(archive.name)
    if archive.name != archive_name(plat):
        raise PackagingError(f"archive name {archive.name!r} does not match platform {plat!r}")
    expected = expected_members(plat)
    binaries = set(binary_names(plat))
    seen: list[str] = []
    if is_windows(plat):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    raise PackagingError(f"unexpected directory member: {info.filename}")
                mode = (info.external_attr >> 16) & 0o170000
                if mode not in (0, stat.S_IFREG):
                    raise PackagingError(f"non-regular member: {info.filename}")
                seen.append(info.filename)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            for m in tf.getmembers():
                if not m.isreg():
                    raise PackagingError(f"non-regular member: {m.name}")
                if m.name in binaries and (m.mode & 0o111) != 0o111:
                    raise PackagingError(f"binary member is not executable: {m.name} ({oct(m.mode)})")
                seen.append(m.name)
    for name in seen:
        if "\\" in name or any(part in ("", ".", "..") for part in name.split("/")):
            raise PackagingError(f"unexpected archive member: {name}")
    if len(seen) != len(set(seen)):
        raise PackagingError(f"duplicate archive member in {archive.name}: {sorted(seen)}")
    if sorted(seen) != expected:
        extra = sorted(set(seen) - set(expected))
        missing = sorted(set(expected) - set(seen))
        raise PackagingError(
            f"{archive.name}: member set mismatch (unexpected: {extra or 'none'}, missing: {missing or 'none'})"
        )
    _verify_license_members(archive, plat)
    _verify_bundle_members(archive, plat)
    return sorted(seen)


def _read_member(archive: Path, plat: str, name: str) -> bytes:
    if is_windows(plat):
        with zipfile.ZipFile(archive) as zf:
            return zf.read(name)
    with tarfile.open(archive, "r:gz") as tf:
        f = tf.extractfile(name)
        assert f is not None
        return f.read()


def _verify_license_members(archive: Path, plat: str) -> None:
    """The archived notice files must be byte-identical to this checkout's and complete."""
    for name, src in (("THIRD_PARTY_LICENSES", THIRD_PARTY_LICENSES), ("LICENSE", REPO / "LICENSE")):
        if _read_member(archive, plat, name) != src.read_bytes():
            raise PackagingError(f"{archive.name}: {name} differs from {src}")
    check_license_file(_read_member(archive, plat, "THIRD_PARTY_LICENSES").decode("utf-8"))


def _verify_bundle_members(archive: Path, plat: str) -> None:
    sources = bundle_sources()
    if is_windows(plat):
        with zipfile.ZipFile(archive) as zf:
            got = {n: zf.read(n) for n in sources}
    else:
        with tarfile.open(archive, "r:gz") as tf:
            got = {m.name: tf.extractfile(m).read() for m in tf if m.name in sources}
    for name, src in sources.items():
        if got[name] != src.read_bytes():
            raise PackagingError(f"{archive.name}: {name} differs from {src}")


def _extract(archive: Path, dest: Path) -> None:
    plat = platform_of_archive(archive.name)
    verify(archive, plat)
    if is_windows(plat):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            for m in tf.getmembers():
                f = tf.extractfile(m)
                assert f is not None
                target = dest / m.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f.read())
                os.chmod(target, m.mode & 0o777)


def _solver_free_env(extract_dir: Path) -> dict[str, str]:
    """Environment with no XIRYU_* overrides, no repo home, and no `cadical` on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("XIRYU_")}
    cad_names = ("cadical", "cadical.exe")
    keep = [
        d
        for d in env.get("PATH", "").split(os.pathsep)
        if d and not any((Path(d) / n).exists() for n in cad_names)
    ]
    env["PATH"] = os.pathsep.join(keep)
    return env


def _python_free_env(env: dict[str, str]) -> dict[str, str]:
    """`env` with every PATH directory that holds a Python interpreter removed, so the native
    binary cannot reach Python and a delegated command would fail."""
    py_names = ("python", "python3", "python.exe", "python3.exe")
    out = dict(env)
    out["PATH"] = os.pathsep.join(
        d for d in env.get("PATH", "").split(os.pathsep) if d and not any((Path(d) / n).exists() for n in py_names)
    )
    for k in [k for k in out if k.startswith("PYTHON")]:
        del out[k]
    return out


def _run(cmd: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=300)


def smoke(archive: Path, examples: Path, version: str | None = None) -> None:
    """Extract into an empty directory outside any checkout and verify with the bundled solver.

    Checks (each must hold, else PackagingError):
      1. every bundled binary answers its protocol/version handshake;
      2. `xiryu check` on a VERIFIED spec exits 0 with only the archive's files available
         (no XIRYU_CADICAL, no cadical on PATH, no XIRYU_HOME);
      3. `xiryu check` on a VIOLATION spec exits 1 (CaDiCaL produced a model);
      4. without Python on PATH (so nothing can be handed to xiryu-forge/delegate.py): a declarative DSFL (`check --domain cluster`, VERIFIED 0 / VIOLATION 1), its
         acceptance gate (`domain check cluster`, exit 0) and the dependent-type proof bridge
         (`prove --equiv ... --domain workflow`, exit 0 with QED from the bundled xiryu-tt);
         with Python, `trace refine --help` runs from the bundled share/xiryu (exit 0);
      5. fault injection: with the bundled cadical removed the same check exits 2 with the
         solver-not-found error, proving step 2 used the adjacent binary; with the bundled
         xiryu-tt removed, `prove` exits 2, proving step 4 used the adjacent proof kernel.
    """
    plat = platform_of_archive(archive.name)
    exe = ".exe" if is_windows(plat) else ""
    policy = examples / "poc_rbac" / "policy.xry"
    dsl_specs = [examples / "infra" / f"rolling_deploy_{k}.dsl" for k in ("safe", "unsafe")]
    for spec in (policy, *dsl_specs):
        if not spec.is_file():
            raise PackagingError(f"missing smoke spec {spec}")
    with tempfile.TemporaryDirectory(prefix="xiryu-smoke-") as td:
        root = Path(td)
        dist = root / "dist"
        dist.mkdir()
        _extract(archive, dist)
        work = root / "work"
        work.mkdir()
        shutil.copy2(policy, work / "policy.xry")
        for spec in dsl_specs:
            shutil.copy2(spec, work / spec.name)
        (work / "violation.xry").write_text("steps 0\nvar a\nforbid a\n", encoding="utf-8")
        env = _solver_free_env(dist)
        xiryu = str(dist / f"xiryu{exe}")

        for tool, (flag, want) in EXPECTED_PROTOCOLS.items():
            p = _run([str(dist / f"{tool}{exe}"), flag], env, work)
            if p.returncode != 0 or p.stdout.strip() != want:
                raise PackagingError(f"{tool} {flag}: exit {p.returncode}, got {p.stdout.strip()!r}, want {want!r}")
        p = _run([xiryu, "--version"], env, work)
        if p.returncode != 0 or not p.stdout.startswith("xiryu "):
            raise PackagingError(f"xiryu --version: exit {p.returncode}: {p.stdout!r} {p.stderr!r}")
        if version is not None and p.stdout.strip() != f"xiryu {version}":
            raise PackagingError(f"xiryu --version gave {p.stdout.strip()!r}, want 'xiryu {version}'")
        p = _run([str(dist / f"cadical{exe}"), "--version"], env, work)
        if p.returncode != 0:
            raise PackagingError(f"bundled cadical --version failed: exit {p.returncode} {p.stderr!r}")

        p = _run([xiryu, "check", "policy.xry"], env, work)
        if p.returncode != 0 or "VERIFIED" not in p.stdout:
            raise PackagingError(
                f"xiryu check policy.xry with bundled cadical: exit {p.returncode}\n{p.stdout}\n{p.stderr}"
            )
        p = _run([xiryu, "check", "violation.xry"], env, work)
        if p.returncode != 1 or "VIOLATION" not in p.stdout:
            raise PackagingError(
                f"xiryu check violation.xry with bundled cadical: exit {p.returncode}\n{p.stdout}\n{p.stderr}"
            )

        p = _run([xiryu, "trace", "refine", "--help"], dict(env, XIRYU_PYTHON=sys.executable), work)
        if p.returncode != 0 or "usage:" not in p.stdout:
            raise PackagingError(f"xiryu trace refine --help from the bundle: exit {p.returncode}\n{p.stderr}")

        no_py = _python_free_env(env)
        prove = [xiryu, "prove", "--equiv", "require_before(paid, approved)", "not paid or approved",
                 "--domain", "workflow", "--name", "req_before_law"]
        for argv, want_rc, want_text in (
            ([xiryu, "check", "--domain", "cluster", "rolling_deploy_safe.dsl"], 0, "[xiryu] Result: VERIFIED"),
            ([xiryu, "check", "--domain", "cluster", "rolling_deploy_unsafe.dsl"], 1, "[xiryu] Result: VIOLATION"),
            ([xiryu, "domain", "check", "cluster"], 0, "Declarative gate PASSED: cluster"),
            (prove, 0, "QED [req_before_law]"),
        ):
            p = _run(argv, no_py, work)
            if p.returncode != want_rc or want_text not in p.stdout + p.stderr:
                raise PackagingError(
                    f"without Python: {' '.join(argv[1:])}: exit {p.returncode} (want {want_rc}, "
                    f"{want_text!r})\n{p.stdout}\n{p.stderr}"
                )

        (dist / f"cadical{exe}").unlink()
        p = _run([xiryu, "check", "policy.xry"], env, work)
        if p.returncode != 2 or "CaDiCaL SAT solver not found" not in p.stderr:
            raise PackagingError(
                "fault injection: without the bundled cadical `xiryu check` should exit 2 with "
                f"'CaDiCaL SAT solver not found', got exit {p.returncode}\n{p.stdout}\n{p.stderr}"
            )
        (dist / f"xiryu-tt{exe}").unlink()
        p = _run(prove, no_py, work)
        if p.returncode != 2 or "xiryu-tt" not in p.stderr:
            raise PackagingError(
                "fault injection: without the bundled xiryu-tt `xiryu prove` should exit 2 naming "
                f"xiryu-tt, got exit {p.returncode}\n{p.stdout}\n{p.stderr}"
            )


def write_sums(directory: Path) -> Path:
    archives = sorted(
        p.name for p in directory.iterdir() if p.is_file() and p.name in {archive_name(x) for x in PLATFORMS}
    )
    if not archives:
        raise PackagingError(f"no release archives in {directory}")
    lines = [f"{hashlib.sha256((directory / a).read_bytes()).hexdigest()}  {a}\n" for a in archives]
    out = directory / "SHA256SUMS.txt"
    out.write_text("".join(lines), encoding="utf-8", newline="\n")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pkg = sub.add_parser("package")
    p_pkg.add_argument("--platform", required=True, choices=PLATFORMS)
    p_pkg.add_argument("--kernel-dir", required=True, type=Path)
    p_pkg.add_argument("--forge-dir", required=True, type=Path)
    p_pkg.add_argument("--cadical", required=True, type=Path)
    p_pkg.add_argument("--out-dir", default=Path("dist"), type=Path)

    p_ver = sub.add_parser("verify")
    p_ver.add_argument("archive", type=Path)
    p_ver.add_argument("--platform", choices=PLATFORMS)

    p_smoke = sub.add_parser("smoke")
    p_smoke.add_argument("archive", type=Path)
    p_smoke.add_argument("--examples", default=REPO / "examples", type=Path)
    p_smoke.add_argument("--version")

    p_sums = sub.add_parser("sums")
    p_sums.add_argument("directory", type=Path)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "package":
            out = package(args.platform, args.kernel_dir, args.forge_dir, args.cadical, args.out_dir)
            print(out)
        elif args.cmd == "verify":
            for m in verify(args.archive, args.platform):
                print(m)
        elif args.cmd == "smoke":
            smoke(args.archive, args.examples, args.version)
            print(f"smoke OK: {args.archive.name}")
        elif args.cmd == "sums":
            out = write_sums(args.directory)
            sys.stdout.write(out.read_text(encoding="utf-8"))
    except PackagingError as e:
        print(f"[package_release] ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
