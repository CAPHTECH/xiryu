"""Replay captured CaDiCaL UNSAT pairs and synthetic workloads on release binaries."""
import hashlib
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def cases(directory):
    for cnf in sorted(directory.glob("*.cnf")):
        yield cnf, cnf.with_suffix(".drat")
    with tempfile.TemporaryDirectory() as tmp:
        for n in (1500, 3000):
            edges = [f"-{i} {i+1} 0\n" for i in range(1, 2*n) if i != n]
            for direction in (1, -1):
                cnf = Path(tmp) / f"chain-{2*n}-{direction}.cnf"
                cnf.write_text(f"p cnf {2*n} {2*n+1}\n1 0\n{n+1} 0\n"
                               + "".join(edges[::direction]) + f"-{n} -{2*n} 0\n")
                proof = cnf.with_suffix(".drat")
                proof.write_text("0\n")
                yield cnf, proof
        # One long clause loses successive watches as the implication chain fires.
        for n in (5000, 10000, 20000):
            cnf = Path(tmp) / f"long-{n}.cnf"
            cnf.write_text(f"p cnf {n} {n+1}\n-1 0\n" + " ".join(map(str, range(1, n+1)))
                           + " 0\n" + "".join(f"{i} -{i+1} 0\n" for i in range(1, n)))
            proof = cnf.with_suffix(".drat")
            proof.write_text("0\n")
            yield cnf, proof

        # Each deletion moves the last unit into the first slot.
        for n in (10000, 20000, 40000):
            cnf = Path(tmp) / f"units-{n}.cnf"
            cnf.write_text(f"p cnf {n+3} {n+3}\n1 2 0\n3 0\n-3 0\n"
                           + "".join(f"{i} 0\n" for i in range(4, n+4)))
            proof = cnf.with_suffix(".drat")
            proof.write_text("d 1 2 0\n" + "".join(f"d {i} 0\n" for i in range(n+3, 3, -1)) + "0\n")
            yield cnf, proof

        for n in (10000, 1000000):
            cnf = Path(tmp) / f"absent-{n}.cnf"
            cnf.write_text("p cnf 3 2\n1 0\n-1 0\n")
            proof = cnf.with_suffix(".drat")
            proof.write_text("".join(f"d {i} 0\n" for i in range(4, n+4)) + "2 3 0\n0\n")
            yield cnf, proof

        for n in (10000, 500000):
            cnf = Path(tmp) / f"stream-{n}.cnf"
            cnf.write_text("p cnf 2 2\n1 0\n-1 0\n")
            proof = cnf.with_suffix(".drat")
            proof.write_text("2 0\nd 2 0\n" * n + "0\n")
            yield cnf, proof


def measure(cnf, proof, binaries):
    samples = {b: [] for b in binaries}
    for i in range(5):
        for b in binaries[::(-1 if i % 2 else 1)]:
            start = time.perf_counter_ns()
            output = subprocess.check_output([b, cnf, proof])
            samples[b].append((time.perf_counter_ns() - start) / 1e6)
            if output.strip() != b"VERIFIED (UNSAT)":
                raise ValueError((cnf, b, output))
    for b, times in samples.items():
        # Linux zsh reports the child's peak RSS in MiB. Measure separately
        # to exclude shell startup from the wall time.
        rss = subprocess.check_output(
            ["zsh", "-fc", 'TIMEFMT=%M; time "$@" >/dev/null', "bench", b, cnf, proof],
            stderr=subprocess.STDOUT, text=True).strip()
        print(f"  {b}: {statistics.median(times):.3f} ms "
              f"[{min(times):.3f}, {max(times):.3f}] RSS {rss} MiB")


if __name__ == "__main__":
    if len(sys.argv) < 4:
        sys.exit("usage: bench.py PAIRS_DIR BASELINE CANDIDATE [CANDIDATE ...]")
    for cnf, proof in cases(Path(sys.argv[1])):
        data = proof.read_bytes()
        deleted = data.count(b"d ")
        print(cnf.name, cnf.read_text().splitlines()[0],
              "adds", data.count(b"\n") - deleted, "deletes", deleted,
              hashlib.sha256(cnf.read_bytes()).hexdigest(), hashlib.sha256(data).hexdigest())
        measure(cnf, proof, sys.argv[2:])
