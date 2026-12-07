#!/bin/sh
# One-command installer for xiryu (犀龍)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh
#   ./install.sh [OPTIONS]
set -eu

REPO_URL="${XIRYU_REPO_URL:-https://github.com/CAPHTECH/xiryu.git}"
PREFIX="${XIRYU_PREFIX:-$HOME/.local}"
INSTALL_DIR=""
GIT_REF="${XIRYU_REF:-main}"
BUILD_MODE="release"
NO_BUILD=0
INSTALL_SKILL=0
UNINSTALL=0

usage() {
  cat <<'EOF'
xiryu (犀龍) installer

Usage:
  install.sh [OPTIONS]

Options:
  --prefix DIR       Install the `xiryu` CLI wrapper into DIR/bin/xiryu
                     (default: ${XIRYU_PREFIX:-$HOME/.local})
  --install-dir DIR  Clone/update directory for remote installs
                     (default: <prefix>/share/xiryu)
  --ref GIT_REF      Branch or tag to clone/update in remote mode
                     (default: ${XIRYU_REF:-main})
  --debug            Build debug kernels (`cargo build`) instead of `--release`
  --no-build         Skip building the Rust kernels
  --install-skill    Also install the AI agent skill to ${XIRYU_SKILL_DIR:-$HOME/.agents/skills/xiryu}
  --uninstall        Remove <prefix>/bin/xiryu (and managed clone if created by install.sh)
  -h, --help         Show this help message and exit
EOF
}

say() {
  printf '[xiryu-install] %s\n' "$*"
}

warn() {
  printf '[xiryu-install] WARNING: %s\n' "$*" >&2
}

die() {
  printf '[xiryu-install] ERROR: %s\n' "$*" >&2
  exit 1
}

require_opt_arg() {
  if [ "$#" -lt 2 ] || [ -z "$2" ]; then
    die "Option $1 requires a non-empty argument"
  fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --prefix)
      require_opt_arg "$@"
      PREFIX="$2"
      shift 2
      ;;
    --prefix=*)
      PREFIX="${1#*=}"
      [ -n "$PREFIX" ] || die "Option --prefix requires a non-empty argument"
      shift
      ;;
    --install-dir)
      require_opt_arg "$@"
      INSTALL_DIR="$2"
      shift 2
      ;;
    --install-dir=*)
      INSTALL_DIR="${1#*=}"
      [ -n "$INSTALL_DIR" ] || die "Option --install-dir requires a non-empty argument"
      shift
      ;;
    --ref)
      require_opt_arg "$@"
      GIT_REF="$2"
      shift 2
      ;;
    --ref=*)
      GIT_REF="${1#*=}"
      [ -n "$GIT_REF" ] || die "Option --ref requires a non-empty argument"
      shift
      ;;
    --debug)
      BUILD_MODE="debug"
      shift
      ;;
    --no-build)
      NO_BUILD=1
      shift
      ;;
    --install-skill)
      INSTALL_SKILL=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (run with --help for usage)"
      ;;
  esac
done

case "$PREFIX" in
  /*) ;;
  *)
    PREFIX="$(pwd -P)/$PREFIX"
    ;;
esac

LOCAL_CHECKOUT=0
if [ -f "$0" ]; then
  SCRIPT_DIR="$(cd "$(dirname -- "$0")" 2>/dev/null && pwd -P)" || SCRIPT_DIR=""
  if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/xiryu.py" ] && [ -f "$SCRIPT_DIR/xiryu-kernel/Cargo.toml" ]; then
    LOCAL_CHECKOUT=1
    INSTALL_DIR="$SCRIPT_DIR"
  fi
fi

if [ "$LOCAL_CHECKOUT" -eq 0 ]; then
  if [ -z "$INSTALL_DIR" ]; then
    INSTALL_DIR="$PREFIX/share/xiryu"
  else
    case "$INSTALL_DIR" in
      /*) ;;
      *)
        INSTALL_DIR="$(pwd -P)/$INSTALL_DIR"
        ;;
    esac
  fi
fi

if [ "$UNINSTALL" -eq 1 ]; then
  WRAPPER_PATH="$PREFIX/bin/xiryu"
  if [ -e "$WRAPPER_PATH" ] || [ -L "$WRAPPER_PATH" ]; then
    rm -f -- "$WRAPPER_PATH"
    say "Removed $WRAPPER_PATH"
  else
    say "Wrapper not found at $WRAPPER_PATH (nothing to remove)"
  fi

  if [ "$LOCAL_CHECKOUT" -eq 0 ] && [ -d "$INSTALL_DIR" ] && [ -f "$INSTALL_DIR/.xiryu-managed-install" ]; then
    case "$INSTALL_DIR" in
      ""|"/"|"$HOME"|"$HOME/")
        die "Refusing unsafe uninstall target: $INSTALL_DIR"
        ;;
    esac
    rm -rf -- "$INSTALL_DIR"
    say "Removed managed installation directory $INSTALL_DIR"
  elif [ "$LOCAL_CHECKOUT" -eq 1 ]; then
    say "Local checkout preserved at $INSTALL_DIR"
  fi
  exit 0
fi

command -v python3 >/dev/null 2>&1 || die "python3 (>= 3.10) is required but was not found on PATH"
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo "unknown")"
  die "Python 3.10+ is required (found Python $PY_VER)"
fi

if [ "$NO_BUILD" -eq 0 ]; then
  command -v cargo >/dev/null 2>&1 || die "Rust `cargo` is required to build xiryu-kernel (install via https://rustup.rs)"
fi

if [ "$LOCAL_CHECKOUT" -eq 1 ]; then
  say "Installing from local checkout: $INSTALL_DIR"
else
  command -v git >/dev/null 2>&1 || die "git is required for remote installation"
  if [ -d "$INSTALL_DIR/.git" ] && [ -f "$INSTALL_DIR/.xiryu-managed-install" ]; then
    say "Updating managed install in $INSTALL_DIR (ref: $GIT_REF)..."
    git -C "$INSTALL_DIR" fetch --depth 1 origin "$GIT_REF"
    git -C "$INSTALL_DIR" checkout -q FETCH_HEAD
  elif [ -e "$INSTALL_DIR" ]; then
    die "Install directory $INSTALL_DIR already exists and is not a managed xiryu install; remove it or pass --install-dir"
  else
    say "Cloning xiryu ($GIT_REF) into $INSTALL_DIR..."
    mkdir -p "$(dirname -- "$INSTALL_DIR")"
    git clone --depth 1 --branch "$GIT_REF" "$REPO_URL" "$INSTALL_DIR"
    : >"$INSTALL_DIR/.xiryu-managed-install"
  fi
fi

if [ "$NO_BUILD" -eq 0 ]; then
  if [ "$BUILD_MODE" = "debug" ]; then
    say "Building Rust kernels (debug mode)..."
    (cd "$INSTALL_DIR/xiryu-kernel" && cargo build)
    BIN_SUBDIR="debug"
  else
    say "Building Rust kernels (release mode)..."
    (cd "$INSTALL_DIR/xiryu-kernel" && cargo build --release)
    BIN_SUBDIR="release"
  fi
fi

mkdir -p "$PREFIX/bin"
PREFIX="$(cd "$PREFIX" && pwd -P)"
INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"

ESCAPED_INSTALL_DIR="$(printf '%s' "$INSTALL_DIR" | sed "s/'/'\\\\''/g")"
WRAPPER_PATH="$PREFIX/bin/xiryu"
WRAPPER_TMP="$PREFIX/bin/.xiryu.tmp.$$"
cat >"$WRAPPER_TMP" <<EOF
#!/bin/sh
exec python3 '${ESCAPED_INSTALL_DIR}/xiryu.py' "\$@"
EOF
chmod 755 "$WRAPPER_TMP"
mv -f "$WRAPPER_TMP" "$WRAPPER_PATH"
say "Installed CLI wrapper: $WRAPPER_PATH"

VER_OUT="$("$WRAPPER_PATH" --version)"
say "Verified CLI: $VER_OUT"

HAS_CADICAL=0
if [ -n "${XIRYU_CADICAL:-}" ]; then
  if [ -f "$XIRYU_CADICAL" ] && [ -x "$XIRYU_CADICAL" ]; then
    HAS_CADICAL=1
  else
    warn "XIRYU_CADICAL=$XIRYU_CADICAL is not executable"
  fi
elif command -v cadical >/dev/null 2>&1; then
  HAS_CADICAL=1
fi

if [ "$HAS_CADICAL" -eq 0 ]; then
  warn "CaDiCaL SAT solver was not found on PATH or XIRYU_CADICAL."
  warn "Install CaDiCaL before running verification commands:"
  warn "  macOS:         brew install cadical"
  warn "  Debian/Ubuntu: sudo apt install cadical"
  warn "  Custom path:   export XIRYU_CADICAL=/path/to/cadical"
fi

if [ "$NO_BUILD" -eq 0 ]; then
  "$INSTALL_DIR/xiryu-kernel/target/$BIN_SUBDIR/xiryu-kernel" --protocol >/dev/null
  "$INSTALL_DIR/xiryu-kernel/target/$BIN_SUBDIR/xiryu-tt" --protocol >/dev/null
  say "Verified Rust kernel protocols ($BIN_SUBDIR)"
  if [ "$HAS_CADICAL" -eq 1 ]; then
    "$WRAPPER_PATH" check "$INSTALL_DIR/examples/poc_rbac/policy.xry" >/dev/null
    say "Smoke check PASSED: $INSTALL_DIR/examples/poc_rbac/policy.xry"
  fi
fi

if [ "$INSTALL_SKILL" -eq 1 ]; then
  SKILL_DIR="${XIRYU_SKILL_DIR:-$HOME/.agents/skills/xiryu}"
  case "$SKILL_DIR" in
    ""|"/"|"$HOME"|"$HOME/")
      die "Refusing unsafe skill directory path: $SKILL_DIR"
      ;;
  esac
  [ -d "$INSTALL_DIR/skills/xiryu" ] || die "Missing skills/xiryu in $INSTALL_DIR"
  mkdir -p "$(dirname -- "$SKILL_DIR")"
  rm -rf -- "$SKILL_DIR"
  cp -R "$INSTALL_DIR/skills/xiryu" "$SKILL_DIR"
  say "Installed AI agent skill to $SKILL_DIR"
fi

case ":$PATH:" in
  *":$PREFIX/bin:"*) ;;
  *)
    say "Add $PREFIX/bin to your PATH to invoke \`xiryu\` directly:"
    printf '  export PATH="%s/bin:$PATH"\n' "$PREFIX"
    ;;
esac

say "Done! Try: xiryu check \"$INSTALL_DIR/examples/poc_rbac/policy.xry\""
