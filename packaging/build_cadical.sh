#!/bin/sh
# Build a pinned, portable `cadical` binary for the single release archive (Issue #24).
#
# Usage: packaging/build_cadical.sh <linux|darwin|windows> <output-path>
#
#   linux    run inside an Alpine (musl) container: fully static (`g++ -static`), so the
#            binary runs on any Linux kernel without a matching glibc (old distros, Alpine).
#   darwin   universal (arm64 + x86_64) Mach-O linked only against system libc++/libSystem,
#            with a fixed minimum macOS version; one build serves both darwin archives and
#            configure's hello-world probe runs natively on either runner architecture.
#   windows  MSYS2 UCRT64 `g++ -static` (same recipe as ci.yml's Windows jobs).
#
# The CaDiCaL revision is pinned by full commit SHA; packaging/THIRD_PARTY_LICENSES must
# carry that revision's LICENSE verbatim (checked by packaging/package_release.py).
set -eu

CADICAL_REPO="https://github.com/arminbiere/cadical.git"
CADICAL_SHA="f13d74439a5b5c963ac5b02d05ce93a8098018b8"

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <linux|darwin|windows> <output-path>" >&2
  exit 2
fi
flavor="$1"
out="$2"

case "$flavor" in
  linux|windows) cxx="g++ -static" ;;
  darwin) cxx="clang++ -arch arm64 -arch x86_64 -mmacosx-version-min=11.0" ;;
  *)
    echo "unknown flavor: $flavor" >&2
    exit 2
    ;;
esac

src="${CADICAL_SRC_DIR:-${TMPDIR:-/tmp}/xiryu-cadical-src.$$}"
rm -rf "$src"
git init -q "$src"
git -C "$src" fetch -q --depth 1 "$CADICAL_REPO" "$CADICAL_SHA"
git -C "$src" checkout -q --detach FETCH_HEAD
got="$(git -C "$src" rev-parse HEAD)"
if [ "$got" != "$CADICAL_SHA" ]; then
  echo "pinned CaDiCaL revision mismatch: expected $CADICAL_SHA, got $got" >&2
  exit 1
fi

(
  cd "$src"
  CXX="$cxx" ./configure
  make -j"${CADICAL_JOBS:-4}" cadical
)

exe=""
[ "$flavor" = "windows" ] && exe=".exe"
mkdir -p "$(dirname -- "$out")"
cp "$src/build/cadical$exe" "$out"
# Not on macOS: stripping a linked arm64 Mach-O invalidates its ad-hoc linker signature, and
# an unsigned arm64 binary is killed by the kernel on Apple silicon.
if [ "$flavor" != "darwin" ] && command -v strip >/dev/null 2>&1; then strip "$out"; fi
cp "$src/LICENSE" "$out.LICENSE"
chmod 755 "$out"
rm -rf "$src"
"$out" --version
