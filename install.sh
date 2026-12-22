#!/bin/sh
# One-command installer for xiryu (犀龍) — zero Python required for native binaries.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh
#   ./install.sh [OPTIONS]
set -eu

REPO_URL="${XIRYU_REPO_URL:-https://github.com/CAPHTECH/xiryu.git}"
PREFIX="${XIRYU_PREFIX:-$HOME/.local}"
INSTALL_DIR=""
GIT_REF="${XIRYU_REF:-main}"
BUILD_MODE="auto"
NO_BUILD=0
INSTALL_SKILL=0
UNINSTALL=0
STAGED_DIR=""

usage() {
  cat <<'EOF'
xiryu (犀龍) installer

Usage:
  install.sh [OPTIONS]

Options:
  --prefix DIR         Install the `xiryu` CLI entrypoint into DIR/bin/xiryu
                       (default: ${XIRYU_PREFIX:-$HOME/.local})
  --install-dir DIR    Directory that holds the installed files in remote mode
                       (default: <prefix>/share/xiryu)
  --ref GIT_REF        Release tag to install (vX.Y.Z); any other value installs the latest
                       release. With a source build: the branch or tag to clone
                       (default: ${XIRYU_REF:-main})
  --prebuilt           Download the SHA-256-verified single release archive (xiryu, kernels,
                       a static CaDiCaL, the Python sources and the agent skill) from GitHub
                       Releases. No git clone, except for releases up to v0.8.1, whose
                       archives hold only the binaries
  --build-from-source  Build release kernels locally with `cargo build --release`
                       (clones the repository in remote mode)
  --debug              Build debug kernels (`cargo build`) instead of release
  --no-build           Skip installing or building the Rust binaries
  --install-skill      Also install the AI agent skill to ${XIRYU_SKILL_DIR:-$HOME/.agents/skills/xiryu}
  --uninstall          Remove <prefix>/bin/xiryu (and the install directory if created by install.sh)
  -h, --help           Show this help message and exit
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

detect_platform() {
  os_name="$(uname -s 2>/dev/null || echo "")"
  arch_name="$(uname -m 2>/dev/null || echo "")"
  case "$os_name:$arch_name" in
    Linux:x86_64|Linux:amd64)
      printf 'linux-x86_64'
      ;;
    Linux:aarch64|Linux:arm64)
      printf 'linux-aarch64'
      ;;
    Darwin:arm64|Darwin:aarch64)
      printf 'darwin-aarch64'
      ;;
    *)
      printf ''
      ;;
  esac
}

sha256_of_file() {
  target_file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target_file" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$target_file" | awk '{print tolower($1)}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$target_file" | awk '{print tolower($NF)}'
  else
    die "Missing SHA-256 verification tool (need sha256sum, shasum, or openssl)"
  fi
}

# Print validated expected lowercase SHA-256 digest on stdout; exit 10 if absent, exit 2 on malformed manifest.
lookup_sha256_entry() {
  sums_path="$1"
  archive_name="$2"
  awk -v target="$archive_name" '
    {
      line = $0
      sub(/\r$/, "", line)
      if (match(line, /^[ \t]*([^ \t]+)[ \t]+(.+)$/)) {
        # Split manually in POSIX awk
        sub(/^[ \t]+/, "", line)
        idx = index(line, " ")
        tidx = index(line, "\t")
        if (tidx > 0 && (idx == 0 || tidx < idx)) idx = tidx
        if (idx > 0) {
          digest = tolower(substr(line, 1, idx - 1))
          fname = substr(line, idx + 1)
          sub(/^[ \t]+/, "", fname)
          if (substr(fname, 1, 1) == "*") fname = substr(fname, 2)
          sub(/^[ \t]+/, "", fname)
          sub(/[ \t]+$/, "", fname)
          n = length(fname)
          tn = length(target)
          if (fname == target || (n > tn + 1 && substr(fname, n - tn) == "/" target)) {
            count++
            found = digest
          }
        }
      }
    }
    END {
      if (count == 0) exit 10
      if (count > 1) {
        printf "[xiryu-install] ERROR: multiple SHA-256 entries for %s in SHA256SUMS.txt\n", target > "/dev/stderr"
        exit 2
      }
      if (length(found) != 64 || found !~ /^[0-9a-f]+$/) {
        printf "[xiryu-install] ERROR: invalid SHA-256 digest for %s in SHA256SUMS.txt\n", target > "/dev/stderr"
        exit 2
      }
      print found
    }
  ' "$sums_path"
}

verify_archive_sha256() {
  sums_path="$1"
  archive_path="$2"
  archive_name="$3"

  entry_rc=0
  expected="$(lookup_sha256_entry "$sums_path" "$archive_name")" || entry_rc=$?
  if [ "$entry_rc" -eq 10 ]; then
    printf '[xiryu-install] ERROR: missing SHA-256 entry for %s in SHA256SUMS.txt\n' "$archive_name" >&2
    return 2
  elif [ "$entry_rc" -ne 0 ]; then
    return 2
  fi

  actual="$(sha256_of_file "$archive_path")"
  if [ "$actual" != "$expected" ]; then
    printf '[xiryu-install] ERROR: SHA-256 checksum mismatch for %s: expected %s, got %s\n' "$archive_name" "$expected" "$actual" >&2
    return 3
  fi
  return 0
}

csv_sort_unique() {
  printf '%s\n' "$1" | tr ',' '\n' | awk 'NF > 0 && !seen[$0]++ { print $0 }' | sort | tr '\n' ',' | sed 's/,$//'
}

safe_extract_binaries() {
  archive_path="$1"
  out_dir="$2"
  allowed_primary="$3"
  allowed_alt="${4:-}"
  # 1: also accept regular files below share/xiryu/ (the Python sources and the agent skill).
  allow_bundle="${5:-0}"

  norm_primary="$(csv_sort_unique "$allowed_primary")"
  norm_alt=""
  if [ -n "$allowed_alt" ]; then
    norm_alt="$(csv_sort_unique "$allowed_alt")"
  fi

  list_file="$(mktemp "${TMPDIR:-/tmp}/xiryu-tarlist.XXXXXX")" || return 4
  vlist_file="$(mktemp "${TMPDIR:-/tmp}/xiryu-tarv.XXXXXX")" || { rm -f -- "$list_file"; return 4; }
  clean_file="$(mktemp "${TMPDIR:-/tmp}/xiryu-tarclean.XXXXXX")" || { rm -f -- "$list_file" "$vlist_file"; return 4; }
  stage_dir="$out_dir/.xiryu-stage.$$"

  cleanup_extract() {
    rm -f -- "$list_file" "$vlist_file" "$clean_file"
    rm -rf -- "$stage_dir"
  }

  if ! tar -ztf "$archive_path" >"$list_file" 2>/dev/null || ! tar -ztvf "$archive_path" >"$vlist_file" 2>/dev/null; then
    cleanup_extract
    printf '[xiryu-install] ERROR: unreadable tar archive %s\n' "$archive_path" >&2
    return 4
  fi

  # Verify tar member types (no symlinks, hardlinks, devices, FIFOs, or subdirs)
  if ! awk '
    {
      ft = substr($1, 1, 1)
      if (ft != "-" && ft != "d") exit 1
    }
  ' "$vlist_file"; then
    cleanup_extract
    printf '[xiryu-install] ERROR: unexpected archive member in %s (non-regular entry)\n' "$archive_path" >&2
    return 4
  fi

  # Validate member paths & record accepted member list BEFORE sorting so awk exit 4 is never masked
  awk -v vfile="$vlist_file" -v allow_bundle="$allow_bundle" '
    BEGIN {
      vi = 0
      while ((getline vl < vfile) > 0) {
        vi++
        vtype[vi] = substr(vl, 1, 1)
      }
      close(vfile)
      early_exit = 0
    }
    {
      raw = $0
      sub(/\r$/, "", raw)
      if (raw == "" || raw == "." || raw == "./") next
      clean = raw
      if (substr(clean, 1, 2) == "./") clean = substr(clean, 3)
      if (clean == "" || clean == ".") next
      in_bundle = (allow_bundle == 1 && clean ~ /^share\/xiryu\/[A-Za-z0-9_]/ &&
        clean !~ /[^A-Za-z0-9._\/-]/ && clean !~ /\/[.\/-]/ && clean !~ /\/$/)
      if (!in_bundle && (index(clean, "/") > 0 || clean == "..")) {
        printf "[xiryu-install] ERROR: unexpected archive member: %s\n", raw > "/dev/stderr"
        early_exit = 4
        exit 4
      }
      if (vtype[NR] != "-") {
        printf "[xiryu-install] ERROR: unexpected archive member: %s\n", raw > "/dev/stderr"
        early_exit = 4
        exit 4
      }
      if (seen[clean]++) {
        printf "[xiryu-install] ERROR: unexpected archive member: %s\n", raw > "/dev/stderr"
        early_exit = 4
        exit 4
      }
      if (!in_bundle) members[++n] = clean
    }
    END {
      if (early_exit != 0) exit early_exit
      if (NR != vi) {
        printf "[xiryu-install] ERROR: archive member count mismatch\n" > "/dev/stderr"
        exit 4
      }
      for (i = 1; i <= n; i++) printf "%s\n", members[i]
    }
  ' "$list_file" >"$clean_file" || {
    cleanup_extract
    return 4
  }
  seen_csv="$(sort "$clean_file" | tr '\n' ',' | sed 's/,$//')"

  # Verify every listed path was accepted against either primary or alt allowed set
  matched_set=""
  if [ "$seen_csv" = "$norm_primary" ]; then
    matched_set="$norm_primary"
  elif [ -n "$norm_alt" ] && [ "$seen_csv" = "$norm_alt" ]; then
    matched_set="$norm_alt"
  else
    # Determine exact rejection message matching contract: unexpected member first, else missing.
    bad_member=""
    all_allowed="$norm_primary${norm_alt:+,$norm_alt}"
    old_ifs="$IFS"
    IFS=','
    for m in $seen_csv; do
      is_allowed=0
      for a in $all_allowed; do
        if [ "$m" = "$a" ]; then
          is_allowed=1
          break
        fi
      done
      if [ "$is_allowed" -eq 0 ]; then
        bad_member="$m"
        break
      fi
    done
    IFS="$old_ifs"
    cleanup_extract
    if [ -n "$bad_member" ]; then
      printf '[xiryu-install] ERROR: unexpected archive member: %s\n' "$bad_member" >&2
    else
      printf '[xiryu-install] ERROR: incomplete binary archive (got: %s)\n' "$seen_csv" >&2
    fi
    return 4
  fi

  rm -rf -- "$stage_dir"
  mkdir -p "$stage_dir"
  if ! tar -zxf "$archive_path" -C "$stage_dir"; then
    cleanup_extract
    return 4
  fi

  # Member types were checked above; check again what tar wrote.
  if [ -n "$(find "$stage_dir" ! -type f ! -type d)" ]; then
    cleanup_extract
    printf '[xiryu-install] ERROR: unexpected archive member in %s (non-regular entry)\n' "$archive_path" >&2
    return 4
  fi

  old_ifs="$IFS"
  IFS=','
  for m in $matched_set; do
    if [ ! -f "$stage_dir/$m" ] || [ -L "$stage_dir/$m" ]; then
      IFS="$old_ifs"
      cleanup_extract
      printf '[xiryu-install] ERROR: unexpected archive member: %s\n' "$m" >&2
      return 4
    fi
    chmod 755 "$stage_dir/$m"
  done
  for m in $matched_set; do
    mv -f "$stage_dir/$m" "$out_dir/$m"
  done
  IFS="$old_ifs"
  if [ -d "$stage_dir/share" ]; then
    rm -rf -- "$out_dir/share"
    mv "$stage_dir/share" "$out_dir/share" || { cleanup_extract; return 4; }
  fi

  cleanup_extract
  return 0
}

# Refuse to touch an existing directory that install.sh did not create, or a managed clone with
# edited or added files.
require_replaceable_install_dir() {
  [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ] || return 0
  [ -f "$INSTALL_DIR/.xiryu-managed-install" ] ||
    die "Install directory $INSTALL_DIR already exists and is not a managed xiryu install; remove it or pass --install-dir"
  # Domains added under domains/ are carried over by swap_install_dir.
  if [ -d "$INSTALL_DIR/.git" ] && command -v git >/dev/null 2>&1 &&
    git -C "$INSTALL_DIR" status --porcelain 2>/dev/null |
      grep -v -e '^?? \.xiryu-managed-install$' -e '^?? domains/' | grep -q .; then
    die "$INSTALL_DIR has edited or added files (see \`git -C $INSTALL_DIR status\`); save or revert them first"
  fi
}

# Replace the managed install with the prepared directory $1. DSFLs that the user added with
# `xiryu domain new` live in the install's domains/; copy them to $2 before the old files go.
swap_install_dir() {
  new_dir="$1"
  new_domains="$2"
  : >"$new_dir/.xiryu-managed-install" || die "Cannot write to $new_dir"
  for dom in "$INSTALL_DIR"/domains/* "$INSTALL_DIR"/share/xiryu/domains/*; do
    dom_name="${dom##*/}"
    if [ -d "$dom" ] && [ "$dom_name" != "__pycache__" ] && [ ! -e "$new_domains/$dom_name" ]; then
      cp -R "$dom" "$new_domains/$dom_name" || die "Could not keep the added domain $dom"
      say "Kept added domain: $dom_name"
    fi
  done
  old_dir="$INSTALL_DIR.old.$$"
  if [ -e "$INSTALL_DIR" ]; then
    mv "$INSTALL_DIR" "$old_dir" || die "Could not replace $INSTALL_DIR"
  fi
  if ! mv "$new_dir" "$INSTALL_DIR"; then
    if [ -e "$old_dir" ]; then mv "$old_dir" "$INSTALL_DIR"; fi
    die "Could not write $INSTALL_DIR"
  fi
  STAGED_DIR=""
  rm -rf -- "$old_dir"
}

# Clone or update the sources in remote mode: needed for source builds and for releases whose
# archive has no share/xiryu. A local checkout is used as it is.
ensure_source() {
  [ "$LOCAL_CHECKOUT" -eq 0 ] || return 0
  command -v git >/dev/null 2>&1 || die "git is required to fetch the xiryu sources"
  require_replaceable_install_dir
  if [ -d "$INSTALL_DIR/.git" ]; then
    say "Updating managed install in $INSTALL_DIR (ref: $GIT_REF)..."
    git -C "$INSTALL_DIR" fetch --depth 1 origin "$GIT_REF" || die "Could not fetch $GIT_REF"
    git -C "$INSTALL_DIR" checkout -q FETCH_HEAD || die "Could not check out $GIT_REF"
  else
    say "Cloning xiryu ($GIT_REF) into $INSTALL_DIR..."
    mkdir -p "$(dirname -- "$INSTALL_DIR")"
    STAGED_DIR="$INSTALL_DIR.new.$$"
    git clone --depth 1 --branch "$GIT_REF" "$REPO_URL" "$STAGED_DIR" || die "Could not clone $REPO_URL ($GIT_REF)"
    swap_install_dir "$STAGED_DIR" "$STAGED_DIR/domains"
  fi
}

# Single release archive (Issue #24): xiryu-<platform>.tar.gz with xiryu, xiryu-forge,
# xiryu-kernel, xiryu-tt, a static `cadical`, THIRD_PARTY_LICENSES and LICENSE, and since the
# release after v0.8.1 share/xiryu/ (Python sources and the agent skill).
# Remote mode installs that tree as it is. In a local checkout, or with an older archive on top of
# a clone, kernels land in xiryu-kernel/target/release and the CLI in xiryu-forge-rs/target/release
# (the layout the Python runner and the native CLI already resolve); `cadical` goes next to
# both, so it is found without PATH or XIRYU_CADICAL.
install_single_archive() {
  tmp_dl="$1"
  platform="$2"
  base_url="$3"
  archive_name="xiryu-${platform}.tar.gz"

  say "Downloading prebuilt release archive ($archive_name)..."
  if ! curl -fsSL "$base_url/$archive_name" -o "$tmp_dl/$archive_name"; then
    die "Could not download $base_url/$archive_name"
  fi
  # SHA-256 mismatch is strictly fatal (never fall back silently).
  if ! verify_archive_sha256 "$tmp_dl/SHA256SUMS.txt" "$tmp_dl/$archive_name" "$archive_name"; then
    die "SHA-256 checksum verification failed for $archive_name"
  fi

  stage="$tmp_dl/single"
  mkdir -p "$stage"
  if ! safe_extract_binaries "$tmp_dl/$archive_name" "$stage" \
      "xiryu,xiryu-forge,xiryu-kernel,xiryu-tt,cadical,THIRD_PARTY_LICENSES,LICENSE" "" 1; then
    die "Failed to safely extract prebuilt binaries from $archive_name"
  fi
  chmod 644 "$stage/THIRD_PARTY_LICENSES" "$stage/LICENSE"

  if [ -d "$stage/share" ]; then
    for f in xiryu-forge/delegate.py skills/xiryu/SKILL.md; do
      [ -f "$stage/share/xiryu/$f" ] || die "incomplete binary archive: $archive_name has no share/xiryu/$f"
    done
    if [ "$LOCAL_CHECKOUT" -eq 0 ]; then
      require_replaceable_install_dir
      mkdir -p "$(dirname -- "$INSTALL_DIR")"
      STAGED_DIR="$INSTALL_DIR.new.$$"
      cp -R "$stage" "$STAGED_DIR" || die "Could not write $STAGED_DIR"
      swap_install_dir "$STAGED_DIR" "$STAGED_DIR/share/xiryu/domains"
      say "Verified SHA-256 and installed prebuilt xiryu + bundled CaDiCaL ($platform) to $INSTALL_DIR"
      return 0
    fi
  elif [ "$LOCAL_CHECKOUT" -eq 0 ]; then
    say "This release has no bundled Python sources; fetching them with git"
  fi
  ensure_source

  kernel_out="$INSTALL_DIR/xiryu-kernel/target/release"
  forge_out="$INSTALL_DIR/xiryu-forge-rs/target/release"
  mkdir -p "$kernel_out" "$forge_out"
  for f in xiryu-kernel xiryu-tt cadical; do
    cp -f "$stage/$f" "$kernel_out/$f"
  done
  for f in xiryu xiryu-forge cadical THIRD_PARTY_LICENSES LICENSE; do
    cp -f "$stage/$f" "$forge_out/$f"
  done
  say "Verified SHA-256 and installed prebuilt xiryu + bundled CaDiCaL ($platform) to $forge_out and $kernel_out"
}

install_legacy_split_archives() {
  tmp_dl="$1"
  platform="$2"
  base_url="$3"

  archive_name="xiryu-kernels-${platform}.tar.gz"
  say "Downloading prebuilt kernels ($archive_name)..."
  if ! curl -fsSL "$base_url/$archive_name" -o "$tmp_dl/$archive_name"; then
    warn "Could not download $base_url/$archive_name"
    return 1
  fi

  # SHA-256 mismatch or missing entry is strictly fatal (never fall back silently).
  if ! verify_archive_sha256 "$tmp_dl/SHA256SUMS.txt" "$tmp_dl/$archive_name" "$archive_name"; then
    die "SHA-256 checksum verification failed for $archive_name"
  fi

  ensure_source
  out_dir="$INSTALL_DIR/xiryu-kernel/target/release"
  mkdir -p "$out_dir"
  if ! safe_extract_binaries "$tmp_dl/$archive_name" "$out_dir" "xiryu-kernel,xiryu-tt"; then
    die "Failed to safely extract prebuilt kernels from $archive_name"
  fi
  say "Verified SHA-256 and installed prebuilt kernels ($platform) to $out_dir"

  forge_archive="xiryu-forge-${platform}.tar.gz"
  forge_rc=0
  lookup_sha256_entry "$tmp_dl/SHA256SUMS.txt" "$forge_archive" >/dev/null || forge_rc=$?
  if [ "$forge_rc" -eq 10 ]; then
    warn "No prebuilt xiryu-forge entry in SHA256SUMS.txt for $platform; the native xiryu binary is not installed"
  elif [ "$forge_rc" -ne 0 ]; then
    die "SHA-256 manifest validation failed for $forge_archive"
  else
    say "Downloading prebuilt xiryu-forge ($forge_archive)..."
    if ! curl -fsSL "$base_url/$forge_archive" -o "$tmp_dl/$forge_archive"; then
      die "Could not download $base_url/$forge_archive"
    fi
    if ! verify_archive_sha256 "$tmp_dl/SHA256SUMS.txt" "$tmp_dl/$forge_archive" "$forge_archive"; then
      die "SHA-256 checksum verification failed for $forge_archive"
    fi
    forge_out_dir="$INSTALL_DIR/xiryu-forge-rs/target/release"
    mkdir -p "$forge_out_dir"
    if ! safe_extract_binaries "$tmp_dl/$forge_archive" "$forge_out_dir" "xiryu,xiryu-forge" "xiryu-forge"; then
      die "Failed to safely extract prebuilt xiryu binaries from $forge_archive"
    fi
    say "Verified SHA-256 and installed prebuilt xiryu binaries ($platform) to $forge_out_dir"
  fi

  return 0
}

install_prebuilt_kernels() {
  platform="$(detect_platform)"
  if [ -z "$platform" ]; then
    warn "No prebuilt kernels available for $(uname -s 2>/dev/null || echo unknown)/$(uname -m 2>/dev/null || echo unknown)"
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    warn "curl is not installed; cannot download prebuilt kernels"
    return 1
  fi

  if [ -n "${XIRYU_RELEASE_BASE_URL:-}" ]; then
    base_url="${XIRYU_RELEASE_BASE_URL%/}"
  else
    case "$GIT_REF" in
      v*)
        base_url="https://github.com/CAPHTECH/xiryu/releases/download/$GIT_REF"
        ;;
      *)
        base_url="https://github.com/CAPHTECH/xiryu/releases/latest/download"
        ;;
    esac
  fi

  tmp_dl="$(mktemp -d "${TMPDIR:-/tmp}/xiryu-dl.XXXXXX")" || return 1
  # Removed on every exit path, including `die` inside the helpers below.
  trap 'rm -rf -- "$tmp_dl" ${STAGED_DIR:+"$STAGED_DIR"}' EXIT

  if ! curl -fsSL "$base_url/SHA256SUMS.txt" -o "$tmp_dl/SHA256SUMS.txt"; then
    warn "Could not download $base_url/SHA256SUMS.txt"
    rm -rf -- "$tmp_dl"
    trap 'rm -rf -- ${STAGED_DIR:+"$STAGED_DIR"}' EXIT
    return 1
  fi

  single_rc=0
  lookup_sha256_entry "$tmp_dl/SHA256SUMS.txt" "xiryu-${platform}.tar.gz" >/dev/null || single_rc=$?
  inst_rc=0
  if [ "$single_rc" -eq 0 ]; then
    install_single_archive "$tmp_dl" "$platform" "$base_url" || inst_rc=$?
  elif [ "$single_rc" -eq 10 ]; then
    # Releases up to v0.3.2 ship split xiryu-kernels-* / xiryu-forge-* archives without CaDiCaL.
    say "No single xiryu-${platform}.tar.gz in this release; using legacy split archives"
    install_legacy_split_archives "$tmp_dl" "$platform" "$base_url" || inst_rc=$?
  else
    die "SHA-256 manifest validation failed for xiryu-${platform}.tar.gz"
  fi
  rm -rf -- "$tmp_dl"
  trap 'rm -rf -- ${STAGED_DIR:+"$STAGED_DIR"}' EXIT
  return "$inst_rc"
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
    --prebuilt)
      BUILD_MODE="prebuilt"
      shift
      ;;
    --build-from-source)
      BUILD_MODE="source"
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
  if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/xiryu-forge/delegate.py" ] && [ -f "$SCRIPT_DIR/xiryu-kernel/Cargo.toml" ]; then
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

if [ "$NO_BUILD" -eq 0 ] && { [ "$BUILD_MODE" = "debug" ] || [ "$BUILD_MODE" = "source" ]; }; then
  command -v cargo >/dev/null 2>&1 || die "Rust \`cargo\` is required for --build-from-source / --debug (install via https://rustup.rs)"
fi

if [ "$LOCAL_CHECKOUT" -eq 1 ]; then
  say "Installing from local checkout: $INSTALL_DIR"
else
  require_replaceable_install_dir
  if [ "$NO_BUILD" -eq 1 ]; then
    [ -e "$INSTALL_DIR" ] || die "--no-build needs an existing install in $INSTALL_DIR"
  elif [ "$BUILD_MODE" = "debug" ] || [ "$BUILD_MODE" = "source" ]; then
    ensure_source
  else
    case "$GIT_REF" in
      main|v*) ;;
      *) warn "--ref $GIT_REF is not a release tag; installing the latest release (use --build-from-source for a branch)" ;;
    esac
  fi
fi

BIN_SUBDIR="release"
if [ "$NO_BUILD" -eq 0 ]; then
  case "$BUILD_MODE" in
    debug)
      say "Building Rust kernels (debug mode)..."
      (cd "$INSTALL_DIR/xiryu-kernel" && cargo build)
      if [ -f "$INSTALL_DIR/xiryu-forge-rs/Cargo.toml" ]; then
        (cd "$INSTALL_DIR/xiryu-forge-rs" && cargo build) || die "Building the native xiryu binary (xiryu-forge-rs) failed; there is no pure-Python fallback"
      fi
      BIN_SUBDIR="debug"
      ;;
    source)
      say "Building Rust kernels from source (release mode)..."
      (cd "$INSTALL_DIR/xiryu-kernel" && cargo build --release)
      if [ -f "$INSTALL_DIR/xiryu-forge-rs/Cargo.toml" ]; then
        (cd "$INSTALL_DIR/xiryu-forge-rs" && cargo build --release) || die "Building the native xiryu binary (xiryu-forge-rs) failed; there is no pure-Python fallback"
      fi
      BIN_SUBDIR="release"
      ;;
    prebuilt)
      install_prebuilt_kernels || die "Failed to install prebuilt kernels (--prebuilt specified)"
      BIN_SUBDIR="release"
      ;;
    auto)
      if [ "$LOCAL_CHECKOUT" -eq 1 ]; then
        if command -v cargo >/dev/null 2>&1; then
          say "Building Rust kernels from local checkout (release mode)..."
          (cd "$INSTALL_DIR/xiryu-kernel" && cargo build --release)
          if [ -f "$INSTALL_DIR/xiryu-forge-rs/Cargo.toml" ]; then
            (cd "$INSTALL_DIR/xiryu-forge-rs" && cargo build --release) || die "Building the native xiryu binary (xiryu-forge-rs) failed; there is no pure-Python fallback"
          fi
          BIN_SUBDIR="release"
        elif install_prebuilt_kernels; then
          BIN_SUBDIR="release"
        else
          die "Rust \`cargo\` is not installed and prebuilt kernel download failed (install Rust via https://rustup.rs)"
        fi
      else
        if install_prebuilt_kernels; then
          BIN_SUBDIR="release"
        elif command -v cargo >/dev/null 2>&1; then
          warn "Prebuilt kernels unavailable; falling back to local \`cargo build --release\`..."
          ensure_source
          (cd "$INSTALL_DIR/xiryu-kernel" && cargo build --release)
          if [ -f "$INSTALL_DIR/xiryu-forge-rs/Cargo.toml" ]; then
            (cd "$INSTALL_DIR/xiryu-forge-rs" && cargo build --release) || die "Building the native xiryu binary (xiryu-forge-rs) failed; there is no pure-Python fallback"
          fi
          BIN_SUBDIR="release"
        else
          die "Prebuilt kernels are unavailable for this platform/ref and Rust \`cargo\` is not installed (install Rust via https://rustup.rs)"
        fi
      fi
      ;;
  esac
fi

mkdir -p "$PREFIX/bin"
PREFIX="$(cd "$PREFIX" && pwd -P)"
INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"

if [ -f "$INSTALL_DIR/share/xiryu/xiryu-forge/delegate.py" ]; then
  # Installed from a release archive.
  FORGE_BIN_DIR="$INSTALL_DIR"
  KERNEL_BIN_DIR="$INSTALL_DIR"
  XIRYU_FILES="$INSTALL_DIR/share/xiryu"
else
  FORGE_BIN_DIR="$INSTALL_DIR/xiryu-forge-rs/target/$BIN_SUBDIR"
  KERNEL_BIN_DIR="$INSTALL_DIR/xiryu-kernel/target/$BIN_SUBDIR"
  XIRYU_FILES="$INSTALL_DIR"
fi
NATIVE_XIRYU="$FORGE_BIN_DIR/xiryu"
ESCAPED_XIRYU_FILES="$(printf '%s' "$XIRYU_FILES" | sed "s/'/'\\\\''/g")"
WRAPPER_PATH="$PREFIX/bin/xiryu"
WRAPPER_TMP="$PREFIX/bin/.xiryu.tmp.$$"

if [ -x "$NATIVE_XIRYU" ]; then
  ESCAPED_NATIVE_XIRYU="$(printf '%s' "$NATIVE_XIRYU" | sed "s/'/'\\\\''/g")"
  cat >"$WRAPPER_TMP" <<EOF
#!/bin/sh
export XIRYU_HOME='${ESCAPED_XIRYU_FILES}'
exec '${ESCAPED_NATIVE_XIRYU}' "\$@"
EOF
else
  # The native binary is mandatory (Issue #137 P1b): `xiryu-forge/delegate.py` alone no longer runs every command.
  die "Native xiryu binary not found at $NATIVE_XIRYU; build it (\`cd xiryu-forge-rs && cargo build --release\`), rerun with --build-from-source, or use a release that ships xiryu-forge archives"
fi
chmod 755 "$WRAPPER_TMP"
mv -f "$WRAPPER_TMP" "$WRAPPER_PATH"
say "Installed CLI entrypoint: $WRAPPER_PATH"

VER_OUT="$("$WRAPPER_PATH" --version)"
say "Verified CLI: $VER_OUT"

# Same lookup order as the CLI: XIRYU_CADICAL, then the bundled `cadical` next to the
# installed binaries (single release archive), then PATH.
HAS_CADICAL=0
BUNDLED_CADICAL="$FORGE_BIN_DIR/cadical"
if [ -n "${XIRYU_CADICAL:-}" ]; then
  if [ -f "$XIRYU_CADICAL" ] && [ -x "$XIRYU_CADICAL" ]; then
    HAS_CADICAL=1
  else
    warn "XIRYU_CADICAL=$XIRYU_CADICAL is not executable"
  fi
elif [ -x "$NATIVE_XIRYU" ] && [ -f "$BUNDLED_CADICAL" ] && [ -x "$BUNDLED_CADICAL" ]; then
  HAS_CADICAL=1
  say "Using bundled CaDiCaL: $BUNDLED_CADICAL"
elif command -v cadical >/dev/null 2>&1; then
  HAS_CADICAL=1
fi

if [ "$HAS_CADICAL" -eq 0 ]; then
  warn "CaDiCaL SAT solver was not found (XIRYU_CADICAL, bundled next to xiryu, or PATH)."
  warn "Install CaDiCaL before running verification commands:"
  warn "  macOS:         brew install cadical"
  warn "  Debian/Ubuntu: sudo apt install cadical"
  warn "  Custom path:   export XIRYU_CADICAL=/path/to/cadical"
fi

if [ "$NO_BUILD" -eq 0 ]; then
  "$KERNEL_BIN_DIR/xiryu-kernel" --protocol >/dev/null
  "$KERNEL_BIN_DIR/xiryu-tt" --protocol >/dev/null
  if [ -x "$FORGE_BIN_DIR/xiryu-forge" ]; then
    "$FORGE_BIN_DIR/xiryu-forge" --protocol >/dev/null
  fi
  say "Verified Rust kernel protocols ($BIN_SUBDIR)"
  if [ "$HAS_CADICAL" -eq 1 ] && [ -f "$XIRYU_FILES/examples/poc_rbac/policy.xry" ]; then
    "$WRAPPER_PATH" check "$XIRYU_FILES/examples/poc_rbac/policy.xry" >/dev/null
    say "Smoke check PASSED: $XIRYU_FILES/examples/poc_rbac/policy.xry"
  fi
fi

if [ "$INSTALL_SKILL" -eq 1 ]; then
  SKILL_DIR="${XIRYU_SKILL_DIR:-$HOME/.agents/skills/xiryu}"
  case "$SKILL_DIR" in
    ""|"/"|"$HOME"|"$HOME/")
      die "Refusing unsafe skill directory path: $SKILL_DIR"
      ;;
  esac
  [ -d "$XIRYU_FILES/skills/xiryu" ] || die "Missing skills/xiryu in $XIRYU_FILES"
  mkdir -p "$(dirname -- "$SKILL_DIR")"
  rm -rf -- "$SKILL_DIR"
  cp -R "$XIRYU_FILES/skills/xiryu" "$SKILL_DIR"
  say "Installed AI agent skill to $SKILL_DIR"
fi

case ":$PATH:" in
  *":$PREFIX/bin:"*) ;;
  *)
    say "Add $PREFIX/bin to your PATH to invoke \`xiryu\` directly:"
    printf '  export PATH="%s/bin:$PATH"\n' "$PREFIX"
    ;;
esac

if [ "$INSTALL_SKILL" -eq 1 ]; then
  say "Done! Ask your AI agent to check a PR, migration, Terraform plan, or workflow with xiryu (or run: xiryu check \"$XIRYU_FILES/examples/poc_rbac/policy.xry\")."
else
  say "Done! Try: xiryu check \"$XIRYU_FILES/examples/poc_rbac/policy.xry\""
fi
