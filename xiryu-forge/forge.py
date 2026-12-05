import subprocess
from pathlib import Path
from runner import format_trace, run_pipeline

PROMPT_PATH = Path(__file__).parent / "prompts/forge_system.md"


def forge_from_requirements(
    req_path: Path, out_xry_path: Path, llm_cmd: list[str]
) -> int:
    system_prompt = PROMPT_PATH.read_text()
    req_text = req_path.read_text()
    full_prompt = f"{system_prompt}\n\n---\n# Requirements\n\n{req_text}\n"

    print(f"[forge] Generating .xry via: {' '.join(llm_cmd)}")
    try:
        proc = subprocess.run(
            llm_cmd,
            input=full_prompt,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        print(f"[forge] LLM command not found: {llm_cmd[0]}")
        return 2
    if proc.returncode != 0:
        print(f"[forge] LLM command failed:\n{proc.stderr}")
        return 2

    lines = [
        l for l in proc.stdout.strip().splitlines() if not l.strip().startswith("```")
    ]
    out_xry_path.write_text("\n".join(lines) + "\n")
    print(f"[forge] Wrote: {out_xry_path}")

    try:
        res = run_pipeline(out_xry_path)
    except ValueError as e:
        print(f"[forge] Generated .xry is invalid: {e}")
        return 2
    print(f"[xiryu] Result: {res.status}")
    if res.trace:
        print(format_trace(res.trace, res.loop_start))
    if res.detail:
        print(f"[xiryu] Detail: {res.detail}")
    return 0 if res.status == "VERIFIED" else 1
