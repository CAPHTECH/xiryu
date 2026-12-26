#!/usr/bin/env bash
# Steps of the `xiryu guard` composite action (action.yml). Inputs arrive as environment variables only
# (never interpolated into shell code), so a pack name, target or ref cannot inject commands.
#
#   guard-action.sh install   install the pinned release (INPUT_VERSION) with install.sh --prebuilt
#   guard-action.sh run       run `xiryu guard`; write exit-code / sarif-file to $GITHUB_OUTPUT, exit 0
#
# This script runs only xiryu, git (for changed-only) and the installer; nothing from the checked
# repository or from a pack is executed.
set -euo pipefail

die() { printf '::error title=xiryu guard::%s\n' "$*" >&2; exit 2; }
out() { if [ -n "${GITHUB_OUTPUT:-}" ]; then printf '%s=%s\n' "$1" "$2" >>"$GITHUB_OUTPUT"; fi; }

action_dir="$(cd "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"

cmd_install() {
  local version="${INPUT_VERSION:-}"
  [[ "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || die "input 'version' must be a pinned release tag such as v0.12.0 (got '${version}'); ranges, branches and 'latest' are refused"
  case "$(uname -s)" in Linux|Darwin) ;; *) die "this action supports Linux and macOS runners" ;; esac
  local prefix="$tmp/xiryu-guard-$version"
  local installer="$tmp/xiryu-guard-install-$$.sh"
  # Copy the installer out of the action checkout so it runs in remote mode: it downloads the
  # SHA-256-verified release archive of the tag $version (up to v0.8.1 it also clones that tag).
  cp "$action_dir/install.sh" "$installer"
  sh "$installer" --prebuilt --ref "$version" --prefix "$prefix" --install-dir "$prefix/share/xiryu"
  rm -f "$installer"
  local bin="$prefix/bin/xiryu"
  local got
  got="$("$bin" --version)"
  [ "$got" = "xiryu ${version#v}" ] || die "installed '$got' but input version is $version"
  if [ -n "${GITHUB_ENV:-}" ]; then printf 'XIRYU_GUARD_BIN=%s\n' "$bin" >>"$GITHUB_ENV"; fi
  out xiryu-path "$bin"
  printf '[xiryu-guard-action] installed %s at %s\n' "$got" "$bin"
}

cmd_run() {
  local bin="${INPUT_XIRYU_PATH:-}"
  [ -n "$bin" ] || bin="${XIRYU_GUARD_BIN:-}"
  [ -n "$bin" ] || die "no xiryu executable: run the install step or set input 'xiryu-path'"
  [ -x "$bin" ] || die "xiryu executable '$bin' not found or not executable"
  [ -n "${INPUT_PACK:-}" ] || die "input 'pack' is required"

  # Options first; the pack and the targets follow `--`, so an input that looks like an option
  # (`--help`, `--version`, `-v`) is a pack name / target, never an option of xiryu guard.
  local -a args=(guard) positional=("$INPUT_PACK")
  local line
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"; line="${line%"${line##*[![:space:]]}"}"
    [ -n "$line" ] && positional+=("$line")
  done <<<"${INPUT_TARGETS:-.}"
  local sarif="${INPUT_SARIF_FILE:-xiryu-guard.sarif}"
  [ -n "$sarif" ] && args+=(--sarif "$sarif")
  if [ -n "${INPUT_INCLUDE:-}" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line#"${line%%[![:space:]]*}"}"; line="${line%"${line##*[![:space:]]}"}"
      [ -z "$line" ] && continue
      case "$line" in -*) die "input 'include' glob must not start with '-' (got '$line')" ;; esac
      args+=(--include "$line")
    done <<<"$INPUT_INCLUDE"
  fi
  if [ -n "${INPUT_EXCLUDE:-}" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line#"${line%%[![:space:]]*}"}"; line="${line%"${line##*[![:space:]]}"}"
      [ -z "$line" ] && continue
      case "$line" in -*) die "input 'exclude' glob must not start with '-' (got '$line')" ;; esac
      args+=(--exclude "$line")
    done <<<"$INPUT_EXCLUDE"
  fi
  [ -n "${INPUT_WAIVERS:-}" ] && args+=(--waivers "$INPUT_WAIVERS")
  case "${INPUT_STRICT:-false}" in true) args+=(--strict) ;; false|"") ;; *) die "input 'strict' must be true or false" ;; esac
  [ -n "${INPUT_AUDIT_LOG:-}" ] && args+=(--audit-log "$INPUT_AUDIT_LOG")

  case "${INPUT_CHANGED_ONLY:-false}" in
    true)
      local base="${INPUT_BASE_REF:-${PR_BASE_SHA:-}}"
      if [ -z "$base" ]; then
        printf '::notice title=xiryu guard::changed-only: no base commit (not a pull_request event and no base-ref); checking every target\n'
      else
        local changed="$tmp/xiryu-guard-changed-$$.txt"
        git rev-parse --verify --quiet "$base^{commit}" >/dev/null \
          || die "changed-only: base commit '$base' is not in the checkout; use actions/checkout with fetch-depth: 0"
        # All change kinds (a deleted manifest changes its directory's verdict), NUL-separated so that no
        # name is quoted; a name containing a newline cannot be passed on and fails the run.
        local raw="$changed.z"
        git diff -z --name-only --no-renames "$base" HEAD -- >"$raw" \
          || die "changed-only: git diff against '$base' failed"
        local nl
        nl=$(tr -cd '\n' <"$raw" | wc -c)
        if [ $((nl)) -ne 0 ]; then
          die "changed-only: a changed path contains a newline; cannot pass it to --changed-files"
        fi
        tr '\000' '\n' <"$raw" >"$changed"
        printf '[xiryu-guard-action] %s changed file(s) since %s\n' "$(grep -c . "$changed" || true)" "$base"
        args+=(--changed-files "$changed")
      fi
      ;;
    false|"") ;;
    *) die "input 'changed-only' must be true or false" ;;
  esac

  args+=(-- "${positional[@]}")

  # Never report a SARIF file left over from an earlier run.
  if [ -n "$sarif" ]; then rm -f -- "$sarif"; fi
  local log="$tmp/xiryu-guard-stdout-$$.txt"
  set +e
  "$bin" "${args[@]}" | tee "$log"
  local code=${PIPESTATUS[0]}
  set -e
  # Exit 0 counts as a pass only if guard ran its checks and said so; anything else that exits 0
  # (help text, a wrapper that printed nothing) fails the action as an error.
  if [ "$code" -eq 0 ] && ! grep -qx '\[guard\] Result: PASS' "$log"; then
    printf '::error title=xiryu guard::xiryu exited 0 without a "[guard] Result: PASS" line; treating it as an error\n' >&2
    code=2
  fi
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    local status_label="ERROR"
    if [ "$code" -eq 0 ] && grep -qx '\[guard\] Result: PASS' "$log"; then
      if grep -Eq '^\[xiryu\] Scope:.*waived: [1-9][0-9]* violation\(s\)' "$log"; then
        status_label="PASS (with waivers)"
      else
        status_label="PASS"
      fi
    elif [ "$code" -eq 1 ]; then
      status_label="FAIL"
    elif [ "$code" -eq 3 ]; then
      status_label="INCONCLUSIVE / VACUOUS (not a proof)"
    elif [ "$code" -eq 4 ]; then
      status_label="REJECTED (not a proof)"
    fi
    local safe_pack
    safe_pack="$(printf '%s' "$INPUT_PACK" | tr '\r\n`<>[]' '       ')"
    local summary_body="$tmp/xiryu-guard-summary-$$.txt"
    local fail_lines="$tmp/xiryu-guard-fails-$$.txt"
    grep -E '^\[(guard\] (Pack|Summary|Result):|xiryu\] Scope:)' "$log" >"$summary_body" || true
    grep -E '^\[guard\] (FAIL|  hint:|WAIVER EXPIRED)' "$log" >"$fail_lines" || true
    local fail_count
    fail_count=$(wc -l <"$fail_lines" | tr -d '[:space:]')
    if [ "$fail_count" -gt 0 ]; then
      head -n 20 "$fail_lines" >>"$summary_body"
      if [ "$fail_count" -gt 20 ]; then
        printf '... (%s more finding/hint line(s) truncated; see full log or SARIF report)\n' "$((fail_count - 20))" >>"$summary_body"
      fi
    fi
    if [ ! -s "$summary_body" ]; then
      printf 'No guard summary lines emitted on stdout (exit code %s; inspect the step log / stderr).\n' "$code" >"$summary_body"
    fi
    local fence
    fence="$(awk '
      BEGIN { max_run = 3 }
      {
        s = $0
        while (match(s, /`+/)) {
          if (RLENGTH > max_run) max_run = RLENGTH
          s = substr(s, RSTART + RLENGTH)
        }
      }
      END {
        out = ""
        for (i = 0; i <= max_run; i++) out = out "`"
        print out
      }
    ' "$summary_body")"
    {
      printf '### xiryu guard (%s) — %s\n\n' "$safe_pack" "$status_label"
      printf '%stext\n' "$fence"
      cat "$summary_body"
      printf '%s\n\n' "$fence"
      printf 'Checked with [xiryu](https://github.com/CAPHTECH/xiryu) — every verdict states its exact checked scope and unmodeled boundaries.\n\n'
    } >>"$GITHUB_STEP_SUMMARY"
    rm -f -- "$summary_body" "$fail_lines"
  fi
  rm -f -- "$log"
  out exit-code "$code"
  if [ -n "$sarif" ] && [ -f "$sarif" ]; then out sarif-file "$sarif"; fi
  printf '[xiryu-guard-action] xiryu guard exited %s\n' "$code"
  return 0
}

case "${1:-}" in
  install) cmd_install ;;
  run) cmd_run ;;
  *) die "usage: guard-action.sh install|run" ;;
esac
