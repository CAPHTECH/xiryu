#!/bin/sh
# Side-by-side live demo: plain AI review vs. AI agent with the xiryu skill.
# Usage:
#   ./scripts/demo_side_by_side.sh            # paced playback for recording (asciinema / VHS / screen capture)
#   ./scripts/demo_side_by_side.sh --no-pause # immediate run (for verification / CI)
set -eu

NO_PAUSE=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-pause)
      NO_PAUSE=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: demo_side_by_side.sh [--no-pause]

Run the live side-by-side comparison demo (plain AI review vs. AI agent + xiryu skill).

Options:
  --no-pause  Run immediately without pauses (for verification / CI)
  -h, --help  Show this help message and exit

Environment:
  XIRYU_BIN   Explicit path to the xiryu executable (fails closed if not executable)
EOF
      exit 0
      ;;
    *)
      printf '[demo] ERROR: unknown option: %s (run with --help for usage)\n' "$1" >&2
      exit 2
      ;;
  esac
done

pause_sec() {
  if [ "$NO_PAUSE" -eq 0 ]; then
    sleep "$1"
  fi
}

SCRIPT_DIR="$(cd "$(dirname -- "$0")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"

if [ "${XIRYU_BIN+set}" = "set" ]; then
  if [ -n "$XIRYU_BIN" ] && [ -x "$XIRYU_BIN" ]; then
    XIRYU="$XIRYU_BIN"
  else
    printf '[demo] ERROR: XIRYU_BIN=%s is not an executable file\n' "$XIRYU_BIN" >&2
    exit 2
  fi
elif [ -x "$REPO_ROOT/xiryu-forge-rs/target/release/xiryu" ]; then
  XIRYU="$REPO_ROOT/xiryu-forge-rs/target/release/xiryu"
elif command -v xiryu >/dev/null 2>&1; then
  XIRYU="$(command -v xiryu)"
else
  printf '[demo] ERROR: xiryu binary not found (build xiryu-forge-rs or install xiryu on PATH)\n' >&2
  exit 2
fi

cd "$REPO_ROOT"

printf '========================================================================\n'
printf '  xiryu (犀龍) Side-by-Side Demo: Plain AI vs. AI Agent + xiryu Skill\n'
printf '========================================================================\n\n'
pause_sec 1

# Scenario 1: Rolling deploy quorum loss
printf '[Scenario 1] Prompt: "Can this 3-node rolling deploy break quorum?"\n'
printf -- '------------------------------------------------------------------------\n'
printf '  LEFT  (Plain AI review):\n'
printf '    "Each action only drains one healthy v1 node and brings it back.\n'
printf '     Looks safe!"  <-- misses the 2-step interleaving\n\n'
printf '  RIGHT (AI agent + xiryu skill — runs check behind the scenes):\n'
pause_sec 1

UNSAFE_EXIT=0
"$XIRYU" check --domain cluster examples/infra/rolling_deploy_unsafe.dsl || UNSAFE_EXIT=$?
if [ "$UNSAFE_EXIT" -ne 1 ]; then
  printf '[demo] ERROR: expected exit 1 for rolling_deploy_unsafe.dsl, got %s\n' "$UNSAFE_EXIT" >&2
  exit 1
fi
printf '\n  -> Caught 2-step interleaving: begin_upgrade__2 -> begin_upgrade__1\n'
printf '  -> Agent adds guard: count(m in nodes: m.healthy) > 2\n\n'
pause_sec 1

QUORUM_EXIT=0
"$XIRYU" check --domain cluster examples/infra/rolling_deploy_quorum.dsl || QUORUM_EXIT=$?
if [ "$QUORUM_EXIT" -ne 0 ]; then
  printf '[demo] ERROR: expected exit 0 for rolling_deploy_quorum.dsl, got %s\n' "$QUORUM_EXIT" >&2
  exit 1
fi
printf '\n  -> Quorum holds at any depth. Next: does every node finish upgrading?\n\n'
pause_sec 1

SAFE_EXIT=0
"$XIRYU" check --domain cluster examples/infra/rolling_deploy_safe.dsl || SAFE_EXIT=$?
if [ "$SAFE_EXIT" -ne 0 ]; then
  printf '[demo] ERROR: expected exit 0 for rolling_deploy_safe.dsl, got %s\n' "$SAFE_EXIT" >&2
  exit 1
fi
printf '\n'
pause_sec 1

# Scenario 2: Split Terraform security groups
printf '[Scenario 2] Prompt: "Does this Terraform plan expose the orders DB?"\n'
printf -- '------------------------------------------------------------------------\n'
printf '  LEFT  (Plain AI review):\n'
printf '    "publicly_accessible = false, encrypted = true, no 0.0.0.0/0 rule.\n'
printf '     Looks safe!"  <-- misses 0.0.0.0/1 union 128.0.0.0/1 = 0.0.0.0/0\n\n'
printf '  RIGHT (AI agent + xiryu skill — runs guard behind the scenes):\n'
pause_sec 1

TF_EXIT=0
"$XIRYU" guard terraform examples/infra/fixtures/tf_plan_split_sg.json || TF_EXIT=$?
if [ "$TF_EXIT" -ne 1 ]; then
  printf '[demo] ERROR: expected exit 1 for tf_plan_split_sg.json, got %s\n' "$TF_EXIT" >&2
  exit 1
fi
printf '\n'
pause_sec 1

# Scenario 3: Honest PR verification summary
cat <<'EOF'
[PR Summary your teammate sees]
------------------------------------------------------------------------
**Verified with [xiryu](https://github.com/CAPHTECH/xiryu)**
- **Result:** `[xiryu] Result: VERIFIED` (exit 0)
- **Command / Mode:** `xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl` (`induction`, steps=2)
- **Evidence:** `declarative+tv+explore` (1-step DRAT TV kernel-checked + explicit search agreed)
- **Scope:** `unbounded: every reachable state (k-induction, k=3, kernel-certified)`
- **Unmodeled:** `anything not declared in the spec or not modeled by the DSFL, rule/assume are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)`
- **Caught & fixed before merge:** 2-step quorum loss (`begin_upgrade__2 -> begin_upgrade__1`), fixed with `count(m in nodes: m.healthy) > 2`
========================================================================
EOF
