"""Follow up one persistent warning on a trusted checkout (Python 3.13)."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "relations"))
from relations import inspect_rows
from select_fixes import HEAD, extract


def collect():
    import networkx as nx
    rows = []
    for target in (0, 2):
        for back in (None, 0, 1):
            g = nx.DiGraph()
            g.add_edge(0, 1, weight=0)
            if back is not None:
                g.add_edge(1, 0, weight=back)
            if target:
                g.add_edge(0, target, weight=1)
            paths = list(nx.all_shortest_paths(g, 0, target, weight="weight"))
            rows.append(dict(path=[target, back], observations=dict(
                left=paths, right=[[0, target]] if target else [[0]])))
    return rows


def replay(repo):
    with TemporaryDirectory() as folder:
        extract(repo, HEAD, "networkx", folder)
        # The worker uses a fresh import and the extracted package.
        command = [sys.executable, "-B", str(HERE / "duplicate.py"), "--worker"]
        runs = [subprocess.check_output(command, cwd=folder, timeout=30) for _ in range(2)]
        if runs[0] != runs[1]:
            raise ValueError("unstable observations")
        rows = json.loads(runs[0])
        return dict(revision=HEAD, rows=rows, report=inspect_rows(rows, ["agreement"]))


if __name__ == "__main__":
    if sys.argv[1] == "--worker":
        sys.path.insert(0, str(Path.cwd()))
        print(json.dumps(collect()))
    else:
        print(json.dumps(replay(Path(sys.argv[1]).resolve()), indent=2, ensure_ascii=False))
