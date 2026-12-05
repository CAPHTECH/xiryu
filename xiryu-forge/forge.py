import subprocess
from pathlib import Path
from bmc_compiler import XrySpecError
from runner import InputFileError, ToolError, XiryuError, _read_input, print_check_result, verify_text

PROMPT_PATH = Path(__file__).parent / "prompts/forge_system.md"


def forge_from_requirements(
    req_path: Path, out_xry_path: Path, llm_cmd: list[str]
) -> int:
    """Generate a spec with the LLM command, write it to `out_xry_path` and verify exactly
    the generated text. Usage, file and tool failures raise XiryuError (the CLI prints one
    `[xiryu] ERROR:` line, exit 2); an invalid generated spec prints
    `[forge] Generated .xry is invalid: ...` and returns 2."""
    if not llm_cmd:
        raise XiryuError("--llm-cmd is empty; give the LLM command line (default: 'claude -p')")
    system_prompt = _read_input(PROMPT_PATH)
    req_text = _read_input(req_path)
    full_prompt = f"{system_prompt}\n\n---\n# Requirements\n\n{req_text}\n"

    print(f"[forge] Generating .xry via: {' '.join(llm_cmd)}")
    try:
        proc = subprocess.run(llm_cmd, input=full_prompt.encode("utf-8"), capture_output=True)
    except FileNotFoundError as e:
        raise ToolError(f"LLM command not found: {llm_cmd[0]}") from e
    except OSError as e:
        raise ToolError(f"cannot run LLM command {llm_cmd[0]}: {e.strerror or e}") from e
    # Both streams are decoded strictly, as for every other tool (runner._run_tool):
    # non-UTF-8 stdout or stderr is an ERROR, whatever the exit code.
    try:
        stdout, stderr = proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ToolError(f"LLM command wrote non-UTF-8 output: {llm_cmd[0]}") from e
    if proc.returncode != 0:
        last = stderr.strip().splitlines()[-1:] or [""]
        how = f"was killed by signal {-proc.returncode}" if proc.returncode < 0 else f"exited with code {proc.returncode}"
        raise ToolError(f"LLM command failed ({llm_cmd[0]} {how})" + (f": {last[0]}" if last[0] else ""))

    lines = [l for l in stdout.strip().splitlines() if not l.strip().startswith("```")]
    generated = "\n".join(lines) + "\n"
    # The file gets the UTF-8 bytes of exactly the text verified below (never the platform
    # default encoding), so `check` on it reads the same text back.
    data = generated.encode("utf-8")
    try:
        out_xry_path.write_bytes(data)
    except OSError as e:
        raise InputFileError(f"cannot write {out_xry_path}: {e.strerror or e}") from e
    print(f"[forge] Wrote: {out_xry_path}")

    try:
        res = verify_text(data.decode("utf-8"))
    except XrySpecError as e:
        print(f"[forge] Generated .xry is invalid: {e}")
        return 2
    return print_check_result(res)
