"""LLM-assisted generator (`domain new`) for domain DSL packages under `domains/<name>/`."""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from domain_engine import (
    DEFAULT_FRESH_COUNT,
    DEFAULT_GATE_COUNT,
    DEFAULT_GATE_SEED,
    DOMAINS_DIR,
    MIN_FRESH_COUNT,
    MIN_GATE_COUNT,
    REQUIRED_FILES,
    run_domain_gate,
    validate_domain_name,
)
from runner import ToolError, XiryuError, _read_input

DOMAIN_PROMPT_PATH = Path(__file__).resolve().parent / "prompts/domain_forge_system.md"

_FILE_START_RE = re.compile(r"^=== FILE:\s*(.+?)\s*===\s*$")
_FILE_END_RE = re.compile(r"^=== END ===\s*$")


def _sanitize_relpath(raw_path: str) -> str:
    p = PurePosixPath(raw_path.strip())
    if not raw_path.strip() or p.is_absolute() or "\\" in raw_path:
        raise XiryuError(f"invalid file path in LLM bundle: {raw_path!r}")
    parts = p.parts
    if not parts or any(part in ("", ".", "..", "__pycache__") for part in parts):
        raise XiryuError(f"unsafe file path in LLM bundle: {raw_path!r}")
    norm = p.as_posix()
    if norm == ".gate.json":
        raise XiryuError("LLM bundle cannot supply '.gate.json'")
    allowed_top = {"spec.md", "translator.py", "reference.py", "generator.py", "faults.py"}
    if norm not in allowed_top and parts[0] != "examples":
        raise XiryuError(
            f"unexpected file {norm!r} in LLM bundle (allowed: {sorted(allowed_top)} and examples/*)"
        )
    return norm


def _strip_outer_fences(content: str) -> str:
    lines = content.splitlines()
    if len(lines) >= 2 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    text = "\n".join(lines)
    return text + ("\n" if text and not text.endswith("\n") else "")


def parse_domain_bundle(stdout: str) -> dict[str, str]:
    """Parse `=== FILE: <relpath> ===` ... `=== END ===` sections from LLM stdout."""
    files: dict[str, str] = {}
    cur_path: str | None = None
    cur_lines: list[str] = []

    for line in stdout.splitlines():
        m_start = _FILE_START_RE.match(line)
        if m_start:
            if cur_path is not None:
                files[cur_path] = _strip_outer_fences("\n".join(cur_lines))
            rel = _sanitize_relpath(m_start.group(1))
            if rel in files:
                raise XiryuError(f"duplicate file in LLM bundle: {rel!r}")
            cur_path = rel
            cur_lines = []
            continue
        if _FILE_END_RE.match(line):
            if cur_path is not None:
                files[cur_path] = _strip_outer_fences("\n".join(cur_lines))
                cur_path = None
                cur_lines = []
            continue
        if cur_path is not None:
            cur_lines.append(line)

    if cur_path is not None:
        files[cur_path] = _strip_outer_fences("\n".join(cur_lines))

    if not files:
        raise XiryuError("LLM output contained no '=== FILE: <path> ===' sections")

    missing = [rel for rel in REQUIRED_FILES if rel not in files]
    if missing:
        raise XiryuError(f"LLM bundle missing required file(s): {', '.join(missing)}")

    has_example = any(
        k.startswith("examples/") and k != "examples/manifest.json" for k in files
    )
    if not has_example:
        raise XiryuError("LLM bundle must include at least one example file under examples/")

    return files


def forge_domain(
    name: str,
    req_path: Path,
    llm_cmd_str: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    force: bool = False,
    domains_dir: Path = DOMAINS_DIR,
) -> int:
    """Invoke `llm_cmd_str` with requirements, materialize `domains/<name>/`, and run the gate."""
    validate_domain_name(name)
    if count < MIN_GATE_COUNT:
        raise XiryuError(f"gate --count ({count}) must be >= {MIN_GATE_COUNT}")
    if fresh_count is not None and fresh_count < MIN_FRESH_COUNT:
        raise XiryuError(f"gate --fresh-count ({fresh_count}) must be >= {MIN_FRESH_COUNT}")
    try:
        llm_cmd = shlex.split(llm_cmd_str)
    except ValueError as e:
        raise XiryuError(f"--llm-cmd cannot be split into a command line ({e}): {llm_cmd_str!r}") from e
    if not llm_cmd:
        raise XiryuError("--llm-cmd is empty; give the LLM command line (default: 'claude -p')")

    domain_dir = domains_dir / name
    if domain_dir.exists() and not force:
        raise XiryuError(f"domain '{name}' already exists at {domain_dir} (use --force to overwrite)")

    system_prompt = _read_input(DOMAIN_PROMPT_PATH)
    req_text = _read_input(req_path)
    full_prompt = (
        f"{system_prompt}\n\n---\n# Target Domain Name: {name}\n\n"
        f"# Domain Requirements\n\n{req_text}\n"
    )

    print(f"[domain-forge] Generating domain '{name}' via: {' '.join(llm_cmd)}")
    try:
        proc = subprocess.run(llm_cmd, input=full_prompt.encode("utf-8"), capture_output=True)
    except FileNotFoundError as e:
        raise ToolError(f"LLM command not found: {llm_cmd[0]}") from e
    except OSError as e:
        raise ToolError(f"cannot run LLM command {llm_cmd[0]}: {e.strerror or e}") from e

    try:
        stdout, stderr = proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ToolError(f"LLM command wrote non-UTF-8 output: {llm_cmd[0]}") from e

    if proc.returncode != 0:
        last = stderr.strip().splitlines()[-1:] or [""]
        how = (
            f"was killed by signal {-proc.returncode}"
            if proc.returncode < 0
            else f"exited with code {proc.returncode}"
        )
        raise ToolError(
            f"LLM command failed ({llm_cmd[0]} {how})" + (f": {last[0]}" if last[0] else "")
        )

    files = parse_domain_bundle(stdout)

    if domain_dir.exists() and force:
        shutil.rmtree(domain_dir)
    domain_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in sorted(files.items()):
        dest = domain_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content.encode("utf-8"))
    print(f"[domain-forge] Wrote {len(files)} files to {domain_dir}")
    print(
        "[domain-forge] WARNING: Immediately running the acceptance gate, which executes "
        "AI-generated Python (translator.py, reference.py, generator.py, faults.py) "
        "locally without sandboxing."
    )

    passed, _ = run_domain_gate(
        name,
        count=count,
        seed=seed,
        fresh_seed=fresh_seed,
        fresh_count=fresh_count if fresh_count is not None else (DEFAULT_FRESH_COUNT if count == DEFAULT_GATE_COUNT else None),
        domains_dir=domains_dir,
    )
    return 0 if passed else 1
