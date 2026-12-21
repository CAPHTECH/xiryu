"""One-shot lab probe, not a dependency of xiryu."""
import json
from pathlib import Path
import subprocess
import sys


def exchange(server, method, params, seq=None):
    message = dict(jsonrpc="2.0", method=method, params=params)
    if seq is not None:
        message["id"] = seq
    body = json.dumps(message).encode()
    server.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode()+body)
    server.stdin.flush()
    while seq is not None:
        length = None
        while (line := server.stdout.readline()) != b"\r\n":
            if not line:
                raise RuntimeError("language server closed")
            if line.startswith(b"Content-Length:"):
                length = int(line.split()[1])
        reply = json.loads(server.stdout.read(length))
        if reply.get("id") == seq and "method" not in reply:
            return reply["result"]


def inspect(server, root, tsserver):
    caps = exchange(server, "initialize", dict(processId=None, rootUri=root.as_uri(),
                    capabilities={}, initializationOptions={"tsserver": {"path": tsserver}}), 1)
    exchange(server, "initialized", {})
    for name in ["store.ts", "orders.ts"]:
        path = root / name
        exchange(server, "textDocument/didOpen", dict(textDocument=dict(
            uri=path.as_uri(), languageId="typescript", version=1, text=path.read_text())))
    print("referencesProvider", caps["capabilities"]["referencesProvider"])
    for seq, (name, index, symbol) in enumerate([
            ("orders.ts", 9, "persist"), ("store.ts", 3, "queued"),
            ("store.ts", 2, "saved")], 2):
        path = root / name
        line = path.read_text().splitlines()[index-1]
        params = dict(textDocument=dict(uri=path.as_uri()),
                      position=dict(line=index-1, character=line.index(symbol)),
                      context={"includeDeclaration": True})
        method = "definition" if seq == 2 else "references"
        hits = exchange(server, "textDocument/"+method, params, seq)
        assert hits, (method, symbol)
        print(method, symbol, sorted((Path(h["uri"]).name, h["range"]["start"]["line"]+1)
                                     for h in hits))
    exchange(server, "shutdown", None, 5)
    exchange(server, "exit", {})


if __name__ == "__main__":
    with subprocess.Popen([sys.argv[1], "--stdio"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc:
        try:
            inspect(proc, Path(sys.argv[2]).resolve(), sys.argv[3])
        finally:
            proc.terminate()
