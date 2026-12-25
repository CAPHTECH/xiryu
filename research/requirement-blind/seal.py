"""Encrypt and decrypt answer keys using Python stdlib only (SHA-256 CTR + HMAC-SHA256)."""
from hashlib import sha256
import hmac
import json
from pathlib import Path
import secrets
import sys
import zlib


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(sha256(key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


def seal(key_path: Path, out_bin: Path, files: list[Path]) -> None:
    if key_path.exists():
        key = bytes.fromhex(key_path.read_text().strip())
    else:
        key = secrets.token_bytes(32)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(key.hex() + "\n")
    payload = {}
    for f in files:
        # Store relative key like "targets/A/answer_key.json" when possible
        parts = f.resolve().parts
        if "targets" in parts:
            idx = parts.index("targets")
            rel = "/".join(parts[idx:])
        else:
            rel = f.name
        payload[rel] = f.read_text(encoding="utf-8")
    raw = zlib.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"), 9)
    nonce = secrets.token_bytes(16)
    stream = _keystream(key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(key, nonce + ct, sha256).digest()
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    out_bin.write_bytes(b"RBSEAL1\n" + nonce + tag + ct)
    print(f"sealed {len(files)} file(s) -> {out_bin} ({out_bin.stat().st_size} bytes)")


def unseal(key_path: Path, in_bin: Path, dest_dir: Path) -> None:
    key = bytes.fromhex(key_path.read_text().strip())
    blob = in_bin.read_bytes()
    if not blob.startswith(b"RBSEAL1\n") or len(blob) < 8 + 16 + 32:
        raise ValueError("invalid sealed file header")
    nonce = blob[8:24]
    tag = blob[24:56]
    ct = blob[56:]
    expected = hmac.new(key, nonce + ct, sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("HMAC verification failed")
    stream = _keystream(key, nonce, len(ct))
    raw = bytes(a ^ b for a, b in zip(ct, stream))
    payload = json.loads(zlib.decompress(raw).decode("utf-8"))
    for rel, text in payload.items():
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"unsealed -> {target}")


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print("usage: seal.py seal KEY OUT FILE... | unseal KEY IN DEST_DIR", file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "seal" and len(argv) >= 5:
        seal(Path(argv[2]), Path(argv[3]), [Path(p) for p in argv[4:]])
        return 0
    if cmd == "unseal" and len(argv) == 5:
        unseal(Path(argv[2]), Path(argv[3]), Path(argv[4]))
        return 0
    print("usage: seal.py seal KEY OUT FILE... | unseal KEY IN DEST_DIR", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
