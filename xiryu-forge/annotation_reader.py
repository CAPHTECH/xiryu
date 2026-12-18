"""Annotation reader (`#:` structured doc & traceability comments) for `.xry` and declarative `.dsl`.

Parses `#:` annotation blocks attached immediately before declarations in `.xry` and `.dsl`
specs while strictly preserving verification semantics (verifier parsers/compilers are untouched).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import ntpath
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Any

import bmc_compiler as bc
from bmc_compiler import strip_inline_comment as _decl_strip_comment
from declarative_domain import DeclarativeSpec, parse_declarative_spec
from declarative_schema import (
    DeclarativeSchema,
    RENAMEABLE_KEYWORDS,
    _IDENT_RE,
    _NON_RENAMEABLE_KEYWORDS,
)


class AnnotationError(ValueError):
    """Fail-closed annotation syntax or semantic error (`[xiryu] ANNOTATION ERROR`)."""

    def __init__(self, file: str | None, line: int, message: str) -> None:
        self.file = file
        self.line = line
        self.message = message
        loc = f"{file}:{line}" if file else f"line {line}"
        super().__init__(f"{loc}: {message}")


@dataclass(frozen=True)
class TargetAnnotation:
    target_kind: str
    target_name: str | None
    directive: str
    prop_group: str | None
    prop_index: int | None
    file: str | None
    line: int
    doc_label: str | None
    id: str | None
    values: dict[str, str] | None
    ref: tuple[str, ...]
    src: tuple[str, ...]
    role: str | None = None
    api: str | None = None
    params: tuple[str, ...] = ()
    ext: dict[str, str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.ext is None:
            object.__setattr__(self, "ext", {})


@dataclass(frozen=True)
class SpecAnnotations:
    by_property: dict[tuple[str, int], TargetAnnotation]
    by_var: dict[str, TargetAnnotation]
    by_action: dict[str, TargetAnnotation]
    by_loc: dict[tuple[str | None, int], TargetAnnotation]
    by_id: dict[str, TargetAnnotation]


_KEY_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
_ID_VALUE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_POS_ID_RE = re.compile(r"^(?:F|E|AE)[0-9]+$")
_LINE_COL_SUFFIX_RE = re.compile(r"^(.*?)(:\d+(?::\d+)?)$")

_XRY_DIRECTIVE_WORDS: frozenset[str] = frozenset({
    "include", "mode", "steps", "var", "enum", "int", "init", "rule", "assume",
    "trans", "action", "forbid", "invariant", "eventually", "always_eventually",
    "fair", "weak_fair", "strong_fair",
})

_XRY_ANNOTATABLE: dict[str, str] = {
    "var": "var",
    "enum": "var",
    "int": "var",
    # Issue #119: a `map` / `set` / `rel` line is annotated like a variable; every cell inherits the block.
    "map": "var",
    "set": "var",
    "rel": "var",
    "action": "action",
    "init": "init",
    "rule": "assume",
    "assume": "assume",
    "trans": "trans",
    "forbid": "property",
    "invariant": "property",
    "eventually": "property",
    "always_eventually": "property",
    "fair": "fairness",
    "weak_fair": "fairness",
    "strong_fair": "fairness",
}

_DSL_ANNOTATABLE: dict[str, str] = {
    "states": "var",
    "user": "user",
    "flags": "var",
    "records": "var",
    "var": "var",
    "counter": "var",
    "int": "var",
    "enum": "var",
    "pool": "container",
    "queue": "container",
    "bag": "container",
    "map": "container",
    "set": "container",
    "rel": "container",
    "struct": "container",
    "init": "init",
    "assume": "assume",
    "rule": "assume",
    "deny": "deny",
    "transition": "action",
    "action": "action",
    "trans": "trans",
    "forbid": "property",
    "eventually": "property",
    "always_eventually": "property",
    "fair": "fairness",
    "weak_fair": "fairness",
    "strong_fair": "fairness",
}

_UNNAMED_ID_KINDS: frozenset[str] = frozenset({
    "property", "init", "assume", "trans", "fairness", "deny",
})
_RESERVED_KEYS: frozenset[str] = frozenset({"role", "api", "params"})


def _is_ext_key(key: str) -> bool:
    if not key.startswith("x."):
        return False
    parts = key.split(".")
    return len(parts) >= 3 and all(re.fullmatch(r"[a-z][a-z0-9_]*", p) for p in parts[1:])


def _validate_quoted_string(raw: str, start: int, cur_file: str | None, line_no: int) -> tuple[str, int]:
    """Parse `"..."` with only `\\"` and `\\\\` escapes starting at `raw[start] == '"'`. """
    n = len(raw)
    i = start + 1
    out: list[str] = []
    while i < n:
        ch = raw[i]
        if ch == "\\":
            if i + 1 >= n:
                raise AnnotationError(cur_file, line_no, "trailing backslash in quoted annotation value")
            nxt = raw[i + 1]
            if nxt in ('"', "\\"):
                out.append(nxt)
                i += 2
                continue
            raise AnnotationError(cur_file, line_no, f"unsupported escape sequence '\\{nxt}' in annotation value")
        if ch == '"':
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise AnnotationError(cur_file, line_no, "unclosed double-quoted string in annotation")


def _split_kv_line(text: str, cur_file: str | None, line_no: int) -> list[tuple[str, str]]:
    """Split a `key: val   key2: val2` annotation line outside double quotes."""
    n = len(text)
    m0 = re.match(r"^([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*):(?=\s|$)", text)
    if not m0:
        raise AnnotationError(cur_file, line_no, f"expected `<key>: <value>` in annotation line {text!r}")

    boundaries: list[tuple[int, int, str]] = [(0, m0.end(), m0.group(1))]
    i = m0.end()
    in_quotes = False
    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == "\\":
                if i + 1 >= n:
                    raise AnnotationError(cur_file, line_no, "trailing backslash in quoted annotation value")
                nxt = text[i + 1]
                if nxt not in ('"', "\\"):
                    raise AnnotationError(cur_file, line_no, f"unsupported escape sequence '\\{nxt}' in annotation value")
                i += 2
                continue
            if ch == '"':
                in_quotes = False
            i += 1
            continue
        if ch == '"':
            in_quotes = True
            i += 1
            continue
        if ch.isspace():
            j = i
            while j < n and text[j].isspace():
                j += 1
            mk = re.match(r"([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*):(?=\s|$)", text[j:])
            if mk:
                boundaries.append((j, j + mk.end(), mk.group(1)))
                i = j + mk.end()
                continue
            i = j
            continue
        i += 1

    if in_quotes:
        raise AnnotationError(cur_file, line_no, "unclosed double-quoted string in annotation")

    out: list[tuple[str, str]] = []
    for idx, (_ks, ke, key) in enumerate(boundaries):
        val_end = boundaries[idx + 1][0] if idx + 1 < len(boundaries) else n
        val_str = text[ke:val_end].strip()
        if not val_str:
            raise AnnotationError(cur_file, line_no, f"empty value for annotation key {key!r}")
        out.append((key, val_str))
    return out


def _parse_single_value(raw_val: str, *, allow_quotes: bool, key: str, cur_file: str | None, line_no: int) -> str:
    v = raw_val.strip()
    if not v:
        raise AnnotationError(cur_file, line_no, f"empty value for annotation key {key!r}")
    if v.startswith('"'):
        if not allow_quotes:
            raise AnnotationError(cur_file, line_no, f"annotation key {key!r} value cannot be quoted")
        decoded, end_pos = _validate_quoted_string(v, 0, cur_file, line_no)
        if end_pos != len(v):
            raise AnnotationError(cur_file, line_no, f"unexpected trailing text after quoted value for {key!r}")
        return decoded
    if '"' in v:
        raise AnnotationError(cur_file, line_no, f"unexpected '\"' in unquoted value for {key!r}")
    return v


def _parse_ref_or_src_list(raw_val: str, *, key: str, cur_file: str | None, line_no: int) -> list[str]:
    """Parse a space- or comma-separated list of tokens/quoted strings, rejecting empty elements."""
    s = raw_val.strip()
    if not s:
        raise AnnotationError(cur_file, line_no, f"empty value for annotation key {key!r}")
    items: list[str] = []
    n = len(s)
    i = 0
    expect_item_after_comma = False

    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        if s[i] == ",":
            raise AnnotationError(cur_file, line_no, f"empty element in `{key}` list")
        if s[i] == '"':
            decoded, next_i = _validate_quoted_string(s, i, cur_file, line_no)
            if next_i < n and not (s[next_i].isspace() or s[next_i] == ","):
                raise AnnotationError(cur_file, line_no, f"unexpected text after quoted element in `{key}` list")
            items.append(decoded)
            i = next_i
        else:
            start = i
            while i < n and not s[i].isspace() and s[i] != ",":
                if s[i] == '"':
                    raise AnnotationError(cur_file, line_no, f"unexpected '\"' in unquoted element in `{key}` list")
                i += 1
            items.append(s[start:i])
        expect_item_after_comma = False
        while i < n and s[i].isspace():
            i += 1
        if i < n and s[i] == ",":
            i += 1
            expect_item_after_comma = True

    if expect_item_after_comma or not items:
        raise AnnotationError(cur_file, line_no, f"empty element in `{key}` list")
    return items


def _parse_values_map(raw_val: str, cur_file: str | None, line_no: int) -> dict[str, str]:
    """Parse comma-separated `k=v` pairs outside quotes into an ordered dict."""
    s = raw_val.strip()
    if not s:
        raise AnnotationError(cur_file, line_no, "empty value for `values` annotation")

    segs: list[str] = []
    cur: list[str] = []
    in_quotes = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_quotes:
            if ch == "\\":
                if i + 1 >= n:
                    raise AnnotationError(cur_file, line_no, "trailing backslash in `values` entry")
                nxt = s[i + 1]
                if nxt not in ('"', "\\"):
                    raise AnnotationError(cur_file, line_no, f"unsupported escape sequence '\\{nxt}' in `values`")
                cur.append(ch)
                cur.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_quotes = False
            cur.append(ch)
            i += 1
            continue
        if ch == '"':
            in_quotes = True
            cur.append(ch)
            i += 1
            continue
        if ch == ",":
            segs.append("".join(cur).strip())
            cur.clear()
            i += 1
            continue
        cur.append(ch)
        i += 1
    if in_quotes:
        raise AnnotationError(cur_file, line_no, "unclosed double-quoted string in `values`")
    segs.append("".join(cur).strip())

    out: dict[str, str] = {}
    for seg in segs:
        if not seg:
            raise AnnotationError(cur_file, line_no, "empty element in `values` list")
        if "=" not in seg:
            raise AnnotationError(cur_file, line_no, f"`values` entry {seg!r} must have `=`")
        lhs_raw, rhs_raw = seg.split("=", 1)
        lhs = lhs_raw.strip()
        rhs_s = rhs_raw.strip()
        if not lhs or '"' in lhs:
            raise AnnotationError(cur_file, line_no, f"invalid key {lhs!r} in `values` entry")
        if not rhs_s:
            raise AnnotationError(cur_file, line_no, f"empty label for value {lhs!r} in `values`")
        rhs = _parse_single_value(rhs_s, allow_quotes=True, key="values", cur_file=cur_file, line_no=line_no)
        if lhs in out:
            raise AnnotationError(cur_file, line_no, f"duplicate key {lhs!r} in `values`")
        out[lhs] = rhs
    return out


def _normalize_src(
    raw_entry: str,
    *,
    cur_dir: Path | None,
    root_base: Path | None,
    cur_file: str | None,
    line_no: int,
) -> str:
    if "://" in raw_entry:
        return raw_entry

    if "#" in raw_entry:
        before_hash, after_hash = raw_entry.split("#", 1)
        anchor = f"#{after_hash}"
    else:
        before_hash = raw_entry
        anchor = ""

    m_lc = _LINE_COL_SUFFIX_RE.match(before_hash)
    if m_lc:
        path_part, lc_suffix = m_lc.group(1), m_lc.group(2)
    else:
        path_part, lc_suffix = before_hash, ""

    if not path_part:
        raise AnnotationError(cur_file, line_no, f"empty path in `src` reference {raw_entry!r}")

    drive, _ = ntpath.splitdrive(path_part)
    if drive or PurePosixPath(path_part).is_absolute():
        norm_p = ntpath.normpath(path_part).replace("\\", "/") if drive else posixpath.normpath(path_part)
    elif root_base is None or cur_dir is None:
        norm_p = path_part
    else:
        target_p = (cur_dir.resolve() / path_part).resolve()
        norm_p = Path(os.path.relpath(target_p, root_base)).as_posix()

    return f"{norm_p}{lc_suffix}{anchor}"


def _dedup_preserve(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _check_trailing_annotation_in_code_line(raw_line: str, cur_file: str | None, line_no: int) -> None:
    if "#" not in raw_line:
        return
    comment_part = raw_line[raw_line.index("#"):]
    if "#:" in comment_part:
        raise AnnotationError(
            cur_file,
            line_no,
            "inline trailing `#:` annotation is not allowed; place `#:` on dedicated line(s) before the declaration",
        )


def _parse_block(
    block: list[tuple[int, str]],
    *,
    cur_dir: Path | None,
    root_base: Path | None,
    cur_file: str | None,
) -> tuple[int, str | None, str | None, dict[str, str] | None, tuple[str, ...], tuple[str, ...], dict[str, str]]:
    """Parse accumulated `(line_no, stripped_body)` lines into structured fields."""
    first_ln = block[0][0]
    doc_label: str | None = None
    seen_explicit_label = False
    ann_id: str | None = None
    values: dict[str, str] | None = None
    refs: list[str] = []
    srcs: list[str] = []
    ext: dict[str, str] = {}

    for idx, (ln, body) in enumerate(block):
        if idx == 0 and not re.match(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*:(?=\s|$)", body):
            doc_label = body
            continue
        pairs = _split_kv_line(body, cur_file, ln)
        for key, raw_val in pairs:
            if key in _RESERVED_KEYS:
                raise AnnotationError(
                    cur_file,
                    ln,
                    f"annotation key {key!r} is reserved for Stage 3 codegen and is unsupported in Stage 1",
                )
            if key == "label":
                if doc_label is not None or seen_explicit_label:
                    raise AnnotationError(cur_file, ln, "duplicate `label` in annotation block")
                doc_label = _parse_single_value(raw_val, allow_quotes=True, key="label", cur_file=cur_file, line_no=ln)
                seen_explicit_label = True
            elif key == "id":
                if ann_id is not None:
                    raise AnnotationError(cur_file, ln, "duplicate `id` in annotation block")
                id_val = _parse_single_value(raw_val, allow_quotes=False, key="id", cur_file=cur_file, line_no=ln)
                if not _ID_VALUE_RE.fullmatch(id_val):
                    raise AnnotationError(cur_file, ln, f"invalid annotation `id` {id_val!r} (expected [A-Za-z_][A-Za-z0-9_]*)")
                ann_id = id_val
            elif key == "values":
                if values is not None:
                    raise AnnotationError(cur_file, ln, "duplicate `values` in annotation block")
                values = _parse_values_map(raw_val, cur_file, ln)
            elif key == "ref":
                refs.extend(_parse_ref_or_src_list(raw_val, key="ref", cur_file=cur_file, line_no=ln))
            elif key == "src":
                raw_srcs = _parse_ref_or_src_list(raw_val, key="src", cur_file=cur_file, line_no=ln)
                for rs in raw_srcs:
                    srcs.append(
                        _normalize_src(rs, cur_dir=cur_dir, root_base=root_base, cur_file=cur_file, line_no=ln)
                    )
            elif _is_ext_key(key):
                if key in ext:
                    raise AnnotationError(cur_file, ln, f"duplicate extension key {key!r} in annotation block")
                ext[key] = _parse_single_value(raw_val, allow_quotes=True, key=key, cur_file=cur_file, line_no=ln)
            else:
                raise AnnotationError(cur_file, ln, f"unknown annotation key {key!r}")

    return first_ln, doc_label, ann_id, values, _dedup_preserve(refs), _dedup_preserve(srcs), ext


def _validate_block_target(
    *,
    block_ln: int,
    cur_file: str | None,
    target_kind: str,
    target_name: str | None,
    directive: str,
    ann_id: str | None,
    values: dict[str, str] | None,
    declared_values: tuple[str, ...] | None,
    allow_values: bool,
    seen_ids: dict[str, TargetAnnotation],
    forbidden_ids: set[str],
) -> None:
    if ann_id is not None:
        if target_kind not in _UNNAMED_ID_KINDS:
            raise AnnotationError(
                cur_file,
                block_ln,
                f"annotation `id` is not allowed on named `{directive}` ({target_kind})",
            )
        if _RESERVED_POS_ID_RE.fullmatch(ann_id):
            raise AnnotationError(
                cur_file,
                block_ln,
                f"annotation `id` {ann_id!r} collides with reserved positional property ID pattern ^(F|E|AE)[0-9]+$",
            )
        if ann_id in forbidden_ids:
            raise AnnotationError(
                cur_file,
                block_ln,
                f"annotation `id` {ann_id!r} collides with a reserved keyword or declared identifier",
            )
        if ann_id in seen_ids:
            raise AnnotationError(cur_file, block_ln, f"duplicate annotation `id` {ann_id!r}")

    if values is not None:
        if not allow_values or declared_values is None:
            raise AnnotationError(
                cur_file,
                block_ln,
                f"annotation `values` is not allowed on `{directive}`",
            )
        decl_set = set(declared_values)
        val_set = set(values.keys())
        if val_set != decl_set:
            missing = sorted(decl_set - val_set)
            extra = sorted(val_set - decl_set)
            parts: list[str] = []
            if missing:
                parts.append(f"missing: {', '.join(missing)}")
            if extra:
                parts.append(f"unexpected: {', '.join(extra)}")
            detail = "; ".join(parts)
            tgt = f" `{target_name}`" if target_name else ""
            raise AnnotationError(
                cur_file,
                block_ln,
                f"`values` keys do not match declared values for `{directive}`{tgt} ({detail})",
            )


def _split_file_lines(cur_text: str, cur_file: str | None) -> list[str]:
    lines = bc.split_spec_lines(cur_text, cur_file)
    if cur_text.endswith("\n") and len(lines) > 1 and lines[-1] == "":
        lines = lines[:-1]
    return lines


def _display_path(p: Path, root_base: Path | None) -> str:
    if root_base is not None:
        try:
            return Path(os.path.relpath(p, root_base)).as_posix()
        except ValueError:
            pass
    return str(p)


def read_xry_annotations(
    text: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> SpecAnnotations:
    """Parse `#:` annotations after native validation of the .xry spec."""
    import rust_bridge

    spec = rust_bridge.parse_spec_rust(text, base_dir, source_name)
    return _read_validated_xry_annotations(spec, text, base_dir, source_name)


def _read_validated_xry_annotations(
    spec: bc.Spec, text: str, base_dir: Path | None, source_name: str | None,
) -> SpecAnnotations:
    """Use the caller's parsed spec to resolve annotation targets."""

    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    decl_enum_vals: dict[str, tuple[str, ...]] = {
        d.name: tuple(str(v) for v in d.values)
        for d in spec.decls
        if d.kind == "enum"
    }
    forbidden_ids: set[str] = (
        set(bc.RESERVED)
        | set(_XRY_DIRECTIVE_WORDS)
        | {d.name for d in spec.decls}
        | {a.name for a in spec.actions}
        # Issue #119: map / set names and indexed-action names (cells and instances are internal).
        | {m.name for m in getattr(spec, "maps", ())}
        | {o[0] for o in getattr(spec, "action_origins", {}).values()}
    )

    by_property: dict[tuple[str, int], TargetAnnotation] = {}
    by_var: dict[str, TargetAnnotation] = {}
    by_action: dict[str, TargetAnnotation] = {}
    by_loc: dict[tuple[str | None, int], TargetAnnotation] = {}
    by_id: dict[str, TargetAnnotation] = {}

    prop_counters: dict[str, int] = {"forbid": 0, "eventually": 0, "always_eventually": 0}

    # Issue #119: what an annotated `map` / `set` line or indexed-action template stands for is read
    # from the compiler's tables by source location (`MapInfo.file` / `line_no`, `action_origins`),
    # never by parsing the declaration text again.
    maps_at: dict[tuple[str | None, int], Any] = {(m.file, m.line_no): m for m in getattr(spec, "maps", ())}
    templates_at: dict[tuple[str | None, int], tuple[str, list[str]]] = {}
    for inst, origin in getattr(spec, "action_origins", {}).items():
        templates_at.setdefault((origin[3], origin[2]), (origin[0], []))[1].append(inst)

    def walk(cur_text: str, cur_dir: Path | None, cur_file: str | None) -> None:
        pending: list[tuple[int, str]] = []
        for line_no, raw in enumerate(_split_file_lines(cur_text, cur_file), start=1):
            stripped = raw.lstrip()
            if stripped.startswith("#:"):
                body = stripped[2:].strip()
                if not body:
                    raise AnnotationError(cur_file, line_no, "empty `#:` annotation line")
                pending.append((line_no, body))
                continue
            if stripped.startswith("#"):
                continue
            if not stripped:
                if pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        "orphan `#:` annotation block (followed by blank line)",
                    )
                continue

            _check_trailing_annotation_in_code_line(raw, cur_file, line_no)
            code = bc.strip_inline_comment(raw).strip()
            head = code.split(None, 1)[0]

            if head == "include":
                if pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        "orphan `#:` annotation block (`include` cannot be annotated)",
                    )
                arg = code[7:].strip()
                if cur_dir is None:
                    raise AnnotationError(cur_file, line_no, "`include` requires a file-backed spec")
                target = (cur_dir / arg).resolve()
                if target in active:
                    continue
                if target in seen_done:
                    continue
                inc_text = target.read_bytes().decode("utf-8")
                active.append(target)
                try:
                    walk(inc_text, target.parent, _display_path(target, root_base))
                finally:
                    active.pop()
                seen_done.add(target)
                continue

            if head not in _XRY_ANNOTATABLE:
                if pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        f"orphan `#:` annotation block (`{head}` cannot be annotated)",
                    )
                continue

            target_kind = _XRY_ANNOTATABLE[head]
            target_name: str | None = None
            prop_group: str | None = None
            prop_index: int | None = None

            if head in ("var", "int"):
                target_name = code[len(head):].strip().split()[0]
            elif head == "enum":
                target_name = code[len(head):].strip().split("=", 1)[0].strip()
            elif head in ("map", "set", "rel"):
                mi = maps_at.get((cur_file, line_no))
                if mi is None:  # fail closed: a map line the compiler's table does not know
                    raise AnnotationError(cur_file, line_no, f"internal error: no `{head}` declared at this line")
                target_name = mi.name
            elif head == "action":
                template = templates_at.get((cur_file, line_no))
                if template is not None:  # `a(k in m)`: the template name from the origin table
                    target_name = template[0]
                else:
                    target_name = code[len(head):].strip().split(":", 1)[0].strip()
            elif head in ("forbid", "invariant"):
                prop_group = "forbid"
                prop_index = prop_counters["forbid"]
                prop_counters["forbid"] += 1
            elif head in ("eventually", "always_eventually"):
                prop_group = head
                prop_index = prop_counters[head]
                prop_counters[head] += 1

            if not pending:
                continue

            block_ln, doc_label, ann_id, values, refs, srcs, ext = _parse_block(
                pending, cur_dir=cur_dir, root_base=root_base, cur_file=cur_file
            )
            pending.clear()

            declared_vals = decl_enum_vals.get(target_name) if (head == "enum" and target_name) else None
            _validate_block_target(
                block_ln=block_ln,
                cur_file=cur_file,
                target_kind=target_kind,
                target_name=target_name,
                directive=head,
                ann_id=ann_id,
                values=values,
                declared_values=declared_vals,
                allow_values=(head == "enum"),
                seen_ids=by_id,
                forbidden_ids=forbidden_ids,
            )

            ann = TargetAnnotation(
                target_kind=target_kind,
                target_name=target_name,
                directive=head,
                prop_group=prop_group,
                prop_index=prop_index,
                file=cur_file,
                line=line_no,
                doc_label=doc_label,
                id=ann_id,
                values=values,
                ref=refs,
                src=srcs,
                role=None,
                api=None,
                params=(),
                ext=ext,
            )
            by_loc[(cur_file, line_no)] = ann
            if head in ("map", "set", "rel"):
                # Issue #119: every cell (internal name) inherits the map's block; the map name
                # itself is not a variable of the expanded spec.
                for cell in maps_at[(cur_file, line_no)].cells:
                    by_var[cell] = replace(ann, target_name=cell)
            elif head == "action" and (cur_file, line_no) in templates_at:
                # Issue #119: every instance of an indexed action (internal name) inherits the
                # template's block (`label`, `ref`, `src`, `x.*` such as `x.conformance.role`).
                for inst in templates_at[(cur_file, line_no)][1]:
                    by_action[inst] = replace(ann, target_name=inst)
            elif target_kind == "var" and target_name is not None:
                by_var[target_name] = ann
            elif target_kind == "action" and target_name is not None:
                by_action[target_name] = ann
            if prop_group is not None and prop_index is not None:
                by_property[(prop_group, prop_index)] = ann
            if ann_id is not None:
                by_id[ann_id] = ann

        if pending:
            raise AnnotationError(
                cur_file,
                pending[0][0],
                "orphan `#:` annotation block at end of file",
            )

    cur_dir_root = root_base if root_base is not None else (base_dir.resolve() if base_dir is not None else None)
    walk(text, cur_dir_root, source_name)
    return SpecAnnotations(
        by_property=by_property,
        by_var=by_var,
        by_action=by_action,
        by_loc=by_loc,
        by_id=by_id,
    )


def _display_name_decl(p: Path, root_base: Path | None) -> str:
    if root_base is not None:
        try:
            return os.path.relpath(p, root_base)
        except ValueError:
            pass
    return str(p)


def read_dsl_annotations(
    text: str,
    schema: DeclarativeSchema,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> SpecAnnotations:
    """Parse `#:` annotations from a declarative `.dsl` spec."""
    decl_spec: DeclarativeSpec = parse_declarative_spec(
        schema, text, base_dir=base_dir, source_name=source_name
    )

    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    include_kw = schema.keywords.get("include", "include")
    decl_enum_vals: dict[str, tuple[str, ...]] = {
        d.domain_name: tuple(str(v) for v in d.values)
        for d in decl_spec.decls
        if not d.is_internal and d.kind in ("state", "enum")
    }

    # Initial all_spec_idents before `_alloc_fresh_bv`, plus schema/keyword reserved words.
    forbidden_ids: set[str] = (
        set(RENAMEABLE_KEYWORDS)
        | set(_NON_RENAMEABLE_KEYWORDS)
        | set(schema.keywords.values())
        | {"invariant"}
        | {d.domain_name for d in decl_spec.decls if not d.is_internal}
        | set(decl_spec.states)
        | set(decl_spec.roles)
        | set(decl_spec.users)
        | set(decl_spec.records)
        | set(schema.properties)
        | set(schema.expr_macros)
        | set(schema.effect_macros)
    )

    # Record raw/macro property items in encounter order; assign exact parser prop_index after walk.
    collected_targets: list[dict[str, Any]] = []
    raw_prop_counts = {"forbid": 0, "eventually": 0, "always_eventually": 0}
    macro_prop_list: list[tuple[str, dict[str, Any] | None]] = []

    def walk(cur_text: str, cur_dir: Path | None, cur_file: str | None) -> None:
        pending: list[tuple[int, str]] = []
        block_depth = 0

        for line_no, raw in enumerate(_split_file_lines(cur_text, cur_file), start=1):
            stripped = raw.lstrip()
            if stripped.startswith("#:"):
                if block_depth > 0:
                    raise AnnotationError(
                        cur_file,
                        line_no,
                        "`#:` annotation is not allowed inside a `pool` block",
                    )
                body = stripped[2:].strip()
                if not body:
                    raise AnnotationError(cur_file, line_no, "empty `#:` annotation line")
                pending.append((line_no, body))
                continue
            if stripped.startswith("#"):
                continue
            if not stripped:
                if block_depth == 0 and pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        "orphan `#:` annotation block (followed by blank line)",
                    )
                continue

            _check_trailing_annotation_in_code_line(raw, cur_file, line_no)
            code = _decl_strip_comment(raw).strip()

            if block_depth > 0:
                block_depth = max(0, block_depth + code.count("{") - code.count("}"))
                continue

            parts = code.split(None, 1)
            head = parts[0]
            rest = parts[1].strip() if len(parts) > 1 else ""

            if head == include_kw:
                if pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        f"orphan `#:` annotation block (`{head}` cannot be annotated)",
                    )
                if cur_dir is None:
                    raise AnnotationError(cur_file, line_no, f"`{head}` requires a file-backed spec")
                target = (cur_dir / rest).resolve()
                if target in active or target in seen_done:
                    continue
                inc_text = target.read_bytes().decode("utf-8")
                active.append(target)
                try:
                    walk(inc_text, target.parent, _display_name_decl(target, root_base))
                finally:
                    active.pop()
                seen_done.add(target)
                continue

            canon = schema.surface_to_canonical.get(head)
            if canon is None and head in schema.properties:
                macro_def = schema.properties[head]
                m_kind = macro_def.kind
                if m_kind in ("forbid", "eventually", "always_eventually"):
                    target_kind = "property"
                    prop_group: str | None = m_kind
                else:
                    target_kind = m_kind  # "assume" | "init"
                    prop_group = None
                entry: dict[str, Any] | None = None
                if pending:
                    block_ln, doc_label, ann_id, values, refs, srcs, ext = _parse_block(
                        pending, cur_dir=cur_dir, root_base=root_base, cur_file=cur_file
                    )
                    pending.clear()
                    entry = {
                        "target_kind": target_kind,
                        "target_name": None,
                        "var_names": (),
                        "directive": f"macro:{head}",
                        "prop_group": prop_group,
                        "raw_prop_pos": None,
                        "file": cur_file,
                        "line": line_no,
                        "block_ln": block_ln,
                        "doc_label": doc_label,
                        "id": ann_id,
                        "values": values,
                        "allow_values": False,
                        "ref": refs,
                        "src": srcs,
                        "ext": ext,
                    }
                    collected_targets.append(entry)
                if prop_group is not None:
                    macro_prop_list.append((prop_group, entry))
                continue

            if canon in ("pool", "struct", "map", "type"):
                opens = code.count("{")
                closes = code.count("}")
                if opens > closes:
                    block_depth = opens - closes

            if canon not in _DSL_ANNOTATABLE:
                if pending:
                    raise AnnotationError(
                        cur_file,
                        pending[0][0],
                        f"orphan `#:` annotation block (`{head}` cannot be annotated)",
                    )
                continue

            target_kind = _DSL_ANNOTATABLE[canon]
            target_name: str | None = None
            var_names: tuple[str, ...] = ()
            allow_values = False
            prop_group_raw: str | None = None
            raw_prop_pos: int | None = None

            if canon == "states":
                target_name = "state"
                var_names = ("state",)
                allow_values = True
            elif canon in ("flags", "records"):
                parsed_list = [x.strip() for x in rest.split(",") if x.strip()]
                var_names = tuple(parsed_list)
                target_name = None
            elif canon == "var":
                target_name = rest
                var_names = (target_name,)
            elif canon == "counter":
                target_name = rest.split()[0]
                var_names = (target_name,)
            elif canon == "int":
                target_name = rest.split()[0]
                var_names = (target_name,)
            elif canon == "enum":
                target_name = rest.split("=", 1)[0].strip()
                var_names = (target_name,)
                allow_values = True
            elif canon == "user":
                target_name = rest.split(":", 1)[0].strip()
            elif canon == "pool":
                target_name = rest.split("{", 1)[0].split()[0]
                forbidden_ids.add(target_name)
                var_names = (target_name,)
            elif canon == "struct":
                target_name = rest.split("{", 1)[0].split(":", 1)[0].split()[0]
                forbidden_ids.add(target_name)
                var_names = (target_name,)
            elif canon in ("map", "rel", "set"):
                target_name = rest.split(":", 1)[0].split()[0]
                forbidden_ids.add(target_name)
                var_names = (target_name,)
            elif canon in ("queue", "bag"):
                target_name = rest.split()[0]
                forbidden_ids.add(target_name)
                var_names = (target_name,)
            elif canon in ("transition", "action"):
                lhs_hdr = rest.split(":", 1)[0].strip()
                m_act = re.match(r"([A-Za-z_][A-Za-z0-9_]*)", lhs_hdr)
                if m_act:
                    target_name = m_act.group(1)
                    forbidden_ids.add(target_name)
            elif canon in ("forbid", "eventually", "always_eventually"):
                prop_group_raw = canon
                raw_prop_pos = raw_prop_counts[canon]
                raw_prop_counts[canon] += 1

            if not pending:
                continue

            block_ln, doc_label, ann_id, values, refs, srcs, ext = _parse_block(
                pending, cur_dir=cur_dir, root_base=root_base, cur_file=cur_file
            )
            pending.clear()
            collected_targets.append({
                "target_kind": target_kind,
                "target_name": target_name,
                "var_names": var_names,
                "directive": canon,
                "prop_group": prop_group_raw,
                "raw_prop_pos": raw_prop_pos,
                "file": cur_file,
                "line": line_no,
                "block_ln": block_ln,
                "doc_label": doc_label,
                "id": ann_id,
                "values": values,
                "allow_values": allow_values,
                "ref": refs,
                "src": srcs,
                "ext": ext,
            })

        if pending:
            raise AnnotationError(
                cur_file,
                pending[0][0],
                "orphan `#:` annotation block at end of file",
            )

    cur_dir_root = root_base if root_base is not None else (base_dir.resolve() if base_dir is not None else None)
    walk(text, cur_dir_root, source_name)

    defaults_offset = len(schema.defaults_forbids) if decl_spec.mode in ("bmc", "induction") else 0
    raw_offset = {
        "forbid": defaults_offset,
        "eventually": 0,
        "always_eventually": 0,
    }
    macro_cursor = {
        "forbid": defaults_offset + raw_prop_counts["forbid"],
        "eventually": raw_prop_counts["eventually"],
        "always_eventually": raw_prop_counts["always_eventually"],
    }
    macro_index_by_id: dict[int, int] = {}
    for pg, entry in macro_prop_list:
        idx = macro_cursor[pg]
        macro_cursor[pg] += 1
        if entry is not None:
            macro_index_by_id[id(entry)] = idx

    by_property: dict[tuple[str, int], TargetAnnotation] = {}
    by_var: dict[str, TargetAnnotation] = {}
    by_action: dict[str, TargetAnnotation] = {}
    by_loc: dict[tuple[str | None, int], TargetAnnotation] = {}
    by_id: dict[str, TargetAnnotation] = {}

    for entry in collected_targets:
        pg = entry["prop_group"]
        prop_index: int | None = None
        if pg is not None:
            if entry["raw_prop_pos"] is not None:
                prop_index = raw_offset[pg] + entry["raw_prop_pos"]
            else:
                prop_index = macro_index_by_id[id(entry)]

        tname = entry["target_name"]
        val_lookup = (tname or "state") if entry["allow_values"] else None
        decl_vals = decl_enum_vals.get(val_lookup) if val_lookup else None

        _validate_block_target(
            block_ln=entry["block_ln"],
            cur_file=entry["file"],
            target_kind=entry["target_kind"],
            target_name=tname,
            directive=entry["directive"],
            ann_id=entry["id"],
            values=entry["values"],
            declared_values=decl_vals,
            allow_values=entry["allow_values"],
            seen_ids=by_id,
            forbidden_ids=forbidden_ids,
        )

        ann = TargetAnnotation(
            target_kind=entry["target_kind"],
            target_name=tname,
            directive=entry["directive"],
            prop_group=pg,
            prop_index=prop_index,
            file=entry["file"],
            line=entry["line"],
            doc_label=entry["doc_label"],
            id=entry["id"],
            values=entry["values"],
            ref=entry["ref"],
            src=entry["src"],
            role=None,
            api=None,
            params=(),
            ext=entry["ext"],
        )
        by_loc[(entry["file"], entry["line"])] = ann
        if entry["target_kind"] in ("var", "container"):
            for vn in entry["var_names"]:
                by_var[vn] = TargetAnnotation(
                    target_kind=entry["target_kind"],
                    target_name=vn,
                    directive=entry["directive"],
                    prop_group=None,
                    prop_index=None,
                    file=entry["file"],
                    line=entry["line"],
                    doc_label=entry["doc_label"],
                    id=entry["id"],
                    values=dict(entry["values"]) if entry["values"] is not None else None,
                    ref=entry["ref"],
                    src=entry["src"],
                    role=None,
                    api=None,
                    params=(),
                    ext=dict(entry["ext"]),
                )
        elif entry["target_kind"] == "action" and tname is not None:
            by_action[tname] = ann
        if pg is not None and prop_index is not None:
            by_property[(pg, prop_index)] = ann
        if entry["id"] is not None:
            by_id[entry["id"]] = ann

    return SpecAnnotations(
        by_property=by_property,
        by_var=by_var,
        by_action=by_action,
        by_loc=by_loc,
        by_id=by_id,
    )
