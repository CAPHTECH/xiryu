#!/usr/bin/env bash
# Steps of the `xiryu contract gate` composite action (contract/action.yml).
# Inputs arrive as environment variables only (never interpolated into shell code).
#
#   contract-action.sh install   install the pinned release (INPUT_VERSION) with install.sh --prebuilt
#   contract-action.sh run       run `xiryu contract check`; write outputs to $GITHUB_OUTPUT, exit 0
set -euo pipefail

die() { printf '::error title=xiryu contract::%s\n' "$*" >&2; exit 2; }
out() { if [ -n "${GITHUB_OUTPUT:-}" ]; then printf '%s=%s\n' "$1" "$2" >>"$GITHUB_OUTPUT"; fi; }

action_dir="$(cd "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"

cmd_install() {
  local version="${INPUT_VERSION:-}"
  [[ "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || die "input 'version' must be a pinned release tag such as v0.14.1 (got '${version}'); ranges, branches and 'latest' are refused"
  case "$(uname -s)" in Linux|Darwin) ;; *) die "this action supports Linux and macOS runners" ;; esac
  local prefix="$tmp/xiryu-contract-$version"
  local installer="$tmp/xiryu-contract-install-$$.sh"
  cp "$action_dir/install.sh" "$installer"
  sh "$installer" --prebuilt --ref "$version" --prefix "$prefix" --install-dir "$prefix/share/xiryu"
  rm -f "$installer"
  local bin="$prefix/bin/xiryu"
  local got
  got="$("$bin" --version)"
  [ "$got" = "xiryu ${version#v}" ] || die "installed '$got' but input version is $version"
  if [ -n "${GITHUB_ENV:-}" ]; then printf 'XIRYU_CONTRACT_BIN=%s\n' "$bin" >>"$GITHUB_ENV"; fi
  out xiryu-path "$bin"
  printf '[xiryu-contract-action] installed %s at %s\n' "$got" "$bin"
}

cmd_run() {
  local bin="${INPUT_XIRYU_PATH:-}"
  [ -n "$bin" ] || bin="${XIRYU_CONTRACT_BIN:-}"
  [ -n "$bin" ] || die "no xiryu executable: run the install step or set input 'xiryu-path'"
  [ -x "$bin" ] || die "xiryu executable '$bin' not found or not executable"

  local manifest="${INPUT_MANIFEST:-xiryu-contract.toml}"
  local base="${INPUT_BASE_REF:-${PR_BASE_SHA:-}}"
  local allow_exec="${INPUT_ALLOW_EXEC:-false}"
  local json_file="${INPUT_JSON_FILE:-xiryu-contract.json}"
  local evidence_file="${INPUT_EVIDENCE_FILE:-xiryu-contract-evidence.json}"
  local sarif_file="${INPUT_SARIF_FILE:-xiryu-contract.sarif}"
  local markdown_file="${INPUT_MARKDOWN_FILE:-xiryu-contract.md}"

  local -a args=(contract check)
  case "$allow_exec" in
    true) args+=(--allow-exec) ;;
    false|"") ;;
    *) die "input 'allow-exec' must be 'true' or 'false' (got '$allow_exec')" ;;
  esac
  if [ -n "$base" ]; then
    case "$base" in
      -*) die "base-ref must not start with '-' (got '$base')" ;;
    esac
    git rev-parse --verify --quiet "$base^{commit}" >/dev/null \
      || die "base-ref '$base' is not in the checkout; use actions/checkout with fetch-depth: 0"
    args+=(--base-ref "$base")
  fi
  [ -n "$json_file" ] && args+=(--json-out "$json_file") && rm -f -- "$json_file"
  [ -n "$evidence_file" ] && args+=(--evidence-out "$evidence_file") && rm -f -- "$evidence_file"
  [ -n "$sarif_file" ] && args+=(--sarif-out "$sarif_file") && rm -f -- "$sarif_file"
  [ -n "$markdown_file" ] && args+=(--markdown-out "$markdown_file") && rm -f -- "$markdown_file"
  args+=(-- "$manifest")

  local log="$tmp/xiryu-contract-stdout-$$.txt"
  set +e
  "$bin" "${args[@]}" | tee "$log"
  local code=${PIPESTATUS[0]}
  set -e
  if [ "$code" -eq 0 ] && ! grep -qx '\[contract\] Result: PASS' "$log"; then
    printf '::error title=xiryu contract::xiryu exited 0 without a "[contract] Result: PASS" line; treating it as an error\n' >&2
    code=2
  fi

  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    if [ -n "$markdown_file" ] && [ -f "$markdown_file" ]; then
      {
        cat "$markdown_file"
        printf '\n'
      } >>"$GITHUB_STEP_SUMMARY"
    else
      printf '### xiryu contract gate — exit %s\n\nInspect the step log / JSON / SARIF report for Scope and unmodeled boundaries.\n\n' "$code" >>"$GITHUB_STEP_SUMMARY"
    fi
  fi

  rm -f -- "$log"
  out exit-code "$code"
  [ -n "$json_file" ] && [ -f "$json_file" ] && out json-file "$json_file"
  [ -n "$evidence_file" ] && [ -f "$evidence_file" ] && out evidence-file "$evidence_file"
  [ -n "$sarif_file" ] && [ -f "$sarif_file" ] && out sarif-file "$sarif_file"
  [ -n "$markdown_file" ] && [ -f "$markdown_file" ] && out markdown-file "$markdown_file"
  printf '[xiryu-contract-action] xiryu contract check exited %s\n' "$code"
  return 0
}

case "${1:-}" in
  install) cmd_install ;;
  run) cmd_run ;;
  *) die "usage: contract-action.sh install|run" ;;
esac
