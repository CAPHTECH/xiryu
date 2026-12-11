"""Tests for `#:` annotation reader (`xiryu-forge/annotation_reader.py`) and `meta` pragma separation."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, REPO, cadical_path, requires_cadical, requires_kernel

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import annotation_reader as ar
import bmc_compiler as bc
import declarative_meta
import declarative_parser
import declarative_schema
import declarative_semantics
import declarative_xry
import mutator
import rust_bridge


def _shipped_schemas_and_specs() -> list[tuple[str, Path, str, Path | None]]:
    """Return `(label, schema_path, spec_text, base_dir)` for ALL non-SPEC-ERROR examples across all 9 schemas."""
    items: list[tuple[str, Path, str, Path | None]] = []
    # 6 built-in templates + 3 shipped example schemas in examples/declarative/
    schema_paths: list[tuple[str, Path]] = sorted(declarative_schema.list_declarative_templates())
    for stem in ("approval_declarative", "order_flow", "peterson_dsl"):
        schema_paths.append((stem, EXAMPLES / "declarative" / f"{stem}.toml"))

    for label, spath in schema_paths:
        raw = tomllib.loads(spath.read_text(encoding="utf-8"))
        bdir = EXAMPLES / "declarative" if spath.parent == (EXAMPLES / "declarative") else None
        for idx, ex in enumerate(raw.get("examples", [])):
            if ex.get("expect") != "SPEC ERROR":
                ex_name = str(ex.get("name", f"ex_{idx}"))
                items.append((f"{label}:{ex_name}", spath, str(ex["spec"]), bdir))
    return items


def _annotate_spec_lines(
    spec_text: str,
    schema: declarative_schema.DeclarativeSchema | None = None,
) -> str:
    """Inject valid `#:` annotations (with `#`, quotes, ext keys, and doc comments) before annotatable lines."""
    if schema is None:
        annotatable = {"var", "enum", "int", "init", "rule", "assume", "trans", "action", "forbid", "invariant", "eventually", "always_eventually", "fair", "weak_fair", "strong_fair"}
    else:
        annotatable = {
            "states", "user", "flags", "records", "var", "counter", "int", "enum",
            "pool", "queue", "bag", "init", "assume", "rule", "deny",
            "transition", "action", "trans", "forbid", "eventually", "always_eventually",
            "fair", "weak_fair", "strong_fair",
        }
    out: list[str] = ["# Note: #: is doc syntax and must not break compilation"]
    in_pool = False
    ann_seq = 0
    enum_names: dict[str, list[str]] = {}
    state_vals: list[str] | None = None

    for raw in spec_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            out.append(raw)
            continue
        code = stripped.split("#", 1)[0].strip()
        if in_pool:
            out.append(raw)
            if "}" in code:
                in_pool = False
            continue

        head = code.split(None, 1)[0]
        rest = code.split(None, 1)[1].strip() if len(code.split(None, 1)) > 1 else ""
        canon = schema.surface_to_canonical.get(head, head) if schema else head

        if canon == "pool":
            if "}" not in code:
                in_pool = True

        can_ann = False
        is_macro = False
        is_enum = False
        is_states = False
        enum_v: list[str] = []
        if canon in annotatable:
            can_ann = True
            if canon == "enum" and "=" in rest:
                is_enum = True
                enum_v = [x.strip() for x in rest.split("=", 1)[1].split("|") if x.strip()]
            elif canon == "states":
                is_states = True
                state_vals = [x.strip() for x in rest.split(",") if x.strip()]
        elif schema is not None and head in schema.properties:
            can_ann = True
            is_macro = True

        if can_ann:
            ann_seq += 1
            out.append("# meta:allow-redundant")
            out.append("# Note: #: is doc syntax inside normal comment")
            out.append(f'#: label: "Annotated # {ann_seq}: \\"meta:allow-stronger\\" check"')
            out.append(f"#: ref: REQ-{ann_seq:03d}  x.ci.tag: \"val # meta:allow-redundant:all\"")
            if is_macro or canon in ("init", "assume", "rule", "trans", "forbid", "invariant", "eventually", "always_eventually", "fair", "weak_fair", "strong_fair", "deny"):
                out.append(f"#: id: ann_item_{ann_seq}")
            if is_enum and enum_v:
                pairs = ", ".join(f'{v}="state # {v}"' for v in enum_v)
                out.append(f"#: values: {pairs}")
            elif is_states and state_vals:
                pairs = ", ".join(f'{v}="phase # {v}"' for v in state_vals)
                out.append(f"#: values: {pairs}")
        out.append(raw)
    return "\n".join(out) + "\n"


class XryAnnotationsTest(unittest.TestCase):
    def test_all_xry_directives_keys_and_indexing(self):
        spec = """\
# Note: #: is doc syntax
mode ltl
steps 4

#: Service lifecycle phase
#: values: idle=waiting, busy="processing # req", done=completed
#: ref: DOC-1, "DOC-2, A"
#: src: https://example.com/spec#sec-1
enum st = idle | busy | done

#: label: "Quota \\"remaining\\" # slot"
#: ref: SYS-10
#: src: design.md:10:2#quota
#: x.audit.owner: platform_team
int quota 0..2

#: Alert active boolean flag
var alert

#: Initial state setup
#: id: init_idle
init st == idle and quota == 1 and not alert

#: Always enforce non-negative quota # trailing normal comment
#: id: req_quota_nonneg
rule quota >= 0

#: Secondary assumption
#: id: asm_alert
assume not (st == idle and alert)

#: Global step relation
#: id: trans_step
trans next.quota <= 2

#: Advance to busy phase
#: ref: ACT-1   src: impl.py:25
action go_busy: st == idle => next.st == busy and next.quota == quota and next.alert == alert

#: Finish cleanly
action finish: st == busy => next.st == done and next.alert

#: Wait idly
action wait_done: st == done => true

#: Goal is eventually done
#: id: live_done
#: ref: LIV-1
eventually st == done

#: Busy implies eventual finish
#: id: req_busy_finishes
always_eventually st == busy -> st == done

#: Make sure go_busy happens often
#: id: fair_go
fair go_busy

#: Weak fairness on finish
#: id: wf_finish
weak_fair finish

#: Strong fairness expression
#: id: sf_wait
strong_fair st == done -> st == done
"""
        ann = ar.read_xry_annotations(spec, source_name="main.xry")
        self.assertEqual(ann.by_var["st"].target_kind, "var")
        self.assertEqual(ann.by_var["st"].doc_label, "Service lifecycle phase")
        self.assertEqual(
            ann.by_var["st"].values,
            {"idle": "waiting", "busy": "processing # req", "done": "completed"},
        )
        self.assertEqual(ann.by_var["st"].ref, ("DOC-1", "DOC-2, A"))
        self.assertEqual(ann.by_var["st"].src, ("https://example.com/spec#sec-1",))
        self.assertIsNone(ann.by_var["st"].role)
        self.assertIsNone(ann.by_var["st"].api)
        self.assertEqual(ann.by_var["st"].params, ())

        self.assertEqual(ann.by_var["quota"].doc_label, 'Quota "remaining" # slot')
        self.assertEqual(ann.by_var["quota"].src, ("design.md:10:2#quota",))
        self.assertEqual(ann.by_var["quota"].ext, {"x.audit.owner": "platform_team"})

        self.assertEqual(ann.by_var["alert"].doc_label, "Alert active boolean flag")
        self.assertEqual(ann.by_action["go_busy"].target_kind, "action")
        self.assertEqual(ann.by_action["go_busy"].ref, ("ACT-1",))
        self.assertEqual(ann.by_action["go_busy"].src, ("impl.py:25",))

        self.assertEqual(ann.by_id["init_idle"].target_kind, "init")
        self.assertEqual(ann.by_id["req_quota_nonneg"].directive, "rule")
        self.assertEqual(ann.by_id["asm_alert"].directive, "assume")
        self.assertEqual(ann.by_id["trans_step"].directive, "trans")
        self.assertEqual(ann.by_id["fair_go"].directive, "fair")
        self.assertEqual(ann.by_id["wf_finish"].directive, "weak_fair")
        self.assertEqual(ann.by_id["sf_wait"].directive, "strong_fair")

        self.assertEqual(ann.by_property[("eventually", 0)].id, "live_done")
        self.assertEqual(ann.by_property[("always_eventually", 0)].id, "req_busy_finishes")
        self.assertEqual(ann.by_property[("eventually", 0)].prop_index, 0)
        ev_line = spec.splitlines().index("eventually st == done") + 1
        self.assertIn(("main.xry", ev_line), ann.by_loc)
        self.assertEqual(ann.by_loc[("main.xry", ev_line)].id, "live_done")

    def test_xry_safety_property_indexing_with_diamond_includes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "inc").mkdir()
            (root / "inc" / "shared.xry").write_text(
                "\n".join([
                    "#: Shared status flag",
                    "var ok",
                    "",
                    "#: Shared safety check",
                    "#: id: p_shared",
                    "invariant ok",
                ]) + "\n",
                encoding="utf-8",
            )
            (root / "inc" / "left.xry").write_text(
                "\n".join([
                    "include shared.xry",
                    "#: Left flag",
                    "var left_v",
                    "#: Left forbid",
                    "#: id: p_left",
                    "forbid left_v and not ok",
                ]) + "\n",
                encoding="utf-8",
            )
            (root / "inc" / "right.xry").write_text(
                "\n".join([
                    "include shared.xry",
                    "#: Right invariant",
                    "#: id: p_right",
                    "invariant left_v -> ok",
                ]) + "\n",
                encoding="utf-8",
            )
            main_text = "\n".join([
                "mode bmc",
                "steps 1",
                "include inc/left.xry",
                "include inc/right.xry",
                "init ok and not left_v",
                "trans next.ok == ok and next.left_v == left_v",
                "#: Main final forbid",
                "#: id: p_main",
                "forbid not ok and left_v",
            ]) + "\n"
            (root / "main.xry").write_text(main_text, encoding="utf-8")

            spec = bc.parse_spec(main_text, base_dir=root, source_name="main.xry")
            ann = ar.read_xry_annotations(main_text, base_dir=root, source_name="main.xry")

            self.assertEqual(len(spec.forbids), 4)
            self.assertEqual(ann.by_property[("forbid", 0)].id, "p_shared")
            self.assertEqual(ann.by_property[("forbid", 0)].file, "inc/shared.xry")
            self.assertEqual(ann.by_property[("forbid", 1)].id, "p_left")
            self.assertEqual(ann.by_property[("forbid", 1)].file, "inc/left.xry")
            self.assertEqual(ann.by_property[("forbid", 2)].id, "p_right")
            self.assertEqual(ann.by_property[("forbid", 2)].file, "inc/right.xry")
            self.assertEqual(ann.by_property[("forbid", 3)].id, "p_main")
            self.assertEqual(ann.by_property[("forbid", 3)].file, "main.xry")
            self.assertEqual(len(ann.by_id), 4)


class DslAnnotationsTest(unittest.TestCase):
    def test_dsl_keywords_rename_pool_macros_containers_and_defaults_offset(self):
        schema_toml = """\
[domain]
name = "custom_kw_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[limits]
max_steps = 8
max_states = 8
max_pools = 2
max_pool_size = 4
max_pool_fields = 4
max_queues = 2
max_queue_cap = 4
max_bags = 2
max_bag_cap = 4

[features]
state_machine = true
initial_required = true
roles = true
users = true
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = true
raw_forbid = true
includes = true
pools = true
queues = true
bags = true

[keywords]
steps = "step_limit"
states = "phases"
initial = "start_phase"
transition = "step_op"
assume = "precond"
forbid = "ban"

[properties.ban_flag_phase]
kind = "forbid"
params = [{ name = "p", type = "state" }, { name = "f", type = "flag" }]
expr = "state == {p} and {f}"

[properties.req_guard]
kind = "assume"
params = [{ name = "f", type = "flag" }]
expr = "{f}"

[properties.boot_flag]
kind = "init"
params = [{ name = "f", type = "flag" }]
expr = "{f}"

[defaults]
forbids = ["false", "false"]
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_path = root / "schema.toml"
            s_path.write_text(schema_toml, encoding="utf-8")
            schema = declarative_schema.load_declarative_schema(s_path)

            (root / "inc").mkdir()
            (root / "inc" / "common.dsl").write_text(
                "\n".join([
                    "#: Cluster node pool",
                    "pool nodes 2 {",
                    "  ready: bool = false",
                    "  count: int 0..2 = 0",
                    "}",
                    "#: Macro forbid in include",
                    "#: id: inc_macro_forbid",
                    "ban_flag_phase active f1",
                ]) + "\n",
                encoding="utf-8",
            )

            main_dsl = "\n".join([
                "mode bmc",
                "step_limit 2",
                "#: Lifecycle phases",
                "#: values: init_p=starting, active=running, done=finished",
                "phases init_p, active, done",
                "start_phase init_p",
                "roles op, admin",
                "#: Primary user account",
                "user alice: admin",
                "#: Paired flags",
                "flags f1, f2",
                "#: Audit slots",
                "records r1, r2",
                "#: Extra boolean",
                "var aux",
                "#: Retry budget",
                "counter retries 3",
                "#: Level gauge",
                "int lvl 0..2",
                "#: Submode enum",
                "#: values: lo=Low, hi=High",
                "enum sub = lo | hi",
                "#: Job FIFO",
                "queue jobs cap 2 of (j1, j2)",
                "#: Token bag",
                "bag tokens cap 2 of (t1, t2)",
                "include inc/common.dsl",
                "#: Init constraint",
                "#: id: c_init",
                "init lvl >= 0",
                "#: Boot macro",
                "#: id: m_init",
                "boot_flag f1",
                "#: Precondition directive",
                "#: id: c_pre",
                "precond retries <= 3",
                "#: Rule alias",
                "#: id: c_rule",
                "rule lvl <= 2",
                "#: Assume macro",
                "#: id: m_assume",
                "req_guard f1",
                "#: Deny rule",
                "#: id: d_op",
                "deny op go_active",
                "#: Raw trans",
                "#: id: c_trans",
                "trans next.lvl == lvl",
                "#: Raw ban property",
                "#: id: raw_ban_0",
                "ban state == done and not aux",
                "#: Second raw ban",
                "#: id: raw_ban_1",
                "ban state == done and retries == 3",
                "#: Transition over pool",
                "step_op go_active(n in nodes): init_p -> active by admin when not n.ready set n.ready, f2",
                "#: Clause action",
                "action step_sub: when sub == lo set aux",
                "#: Macro forbid in main",
                "#: id: main_macro_forbid",
                "ban_flag_phase done f2",
            ]) + "\n"
            (root / "main.dsl").write_text(main_dsl, encoding="utf-8")

            decl_spec = declarative_parser.parse_declarative_spec(
                schema, main_dsl, base_dir=root, source_name="main.dsl"
            )
            ann = ar.read_dsl_annotations(main_dsl, schema, base_dir=root, source_name="main.dsl")

            # Verify `by_var` entries including multi-decl flags/records
            self.assertEqual(ann.by_var["state"].target_name, "state")
            self.assertEqual(ann.by_var["state"].values, {"init_p": "starting", "active": "running", "done": "finished"})
            self.assertEqual(ann.by_var["f1"].target_name, "f1")
            self.assertEqual(ann.by_var["f2"].target_name, "f2")
            lines_main = main_dsl.splitlines()
            fl_ln = lines_main.index("flags f1, f2") + 1
            rec_ln = lines_main.index("records r1, r2") + 1
            usr_ln = lines_main.index("user alice: admin") + 1
            self.assertIsNone(ann.by_loc[("main.dsl", fl_ln)].target_name)
            self.assertEqual(ann.by_var["r1"].target_name, "r1")
            self.assertEqual(ann.by_var["r2"].target_name, "r2")
            self.assertIsNone(ann.by_loc[("main.dsl", rec_ln)].target_name)
            self.assertEqual(ann.by_var["nodes"].target_kind, "container")
            self.assertEqual(ann.by_var["jobs"].target_kind, "container")
            self.assertEqual(ann.by_var["tokens"].target_kind, "container")
            self.assertEqual(ann.by_action["go_active"].directive, "transition")
            self.assertEqual(ann.by_action["step_sub"].directive, "action")
            self.assertEqual(ann.by_loc[("main.dsl", usr_ln)].target_kind, "user")
            self.assertEqual(ann.by_loc[("main.dsl", usr_ln)].target_name, "alice")

            # Verify property indexing matches declarative_parser layout:
            # defaults (2) -> raw bans (2: raw_ban_0 @ 2, raw_ban_1 @ 3) -> macro forbids (2: inc @ 4, main @ 5)
            self.assertEqual(len(decl_spec.forbids), 6)
            self.assertEqual(ann.by_property[("forbid", 2)].id, "raw_ban_0")
            self.assertEqual(ann.by_property[("forbid", 3)].id, "raw_ban_1")
            self.assertEqual(ann.by_property[("forbid", 4)].id, "inc_macro_forbid")
            self.assertEqual(ann.by_property[("forbid", 4)].directive, "macro:ban_flag_phase")
            self.assertEqual(ann.by_property[("forbid", 5)].id, "main_macro_forbid")
            self.assertEqual(ann.by_id["m_init"].target_kind, "init")
            self.assertIsNone(ann.by_id["m_init"].prop_group)
            self.assertEqual(ann.by_id["m_assume"].target_kind, "assume")
            self.assertIsNone(ann.by_id["m_assume"].prop_group)
            self.assertEqual(ann.by_id["d_op"].target_kind, "deny")

    def test_dsl_ltl_liveness_property_macros_and_fairness(self):
        proto_schema = declarative_schema.resolve_declarative_schema("protocol")
        spec_text = """\
mode ltl_complete
steps 2
var req
var ack
init req and not ack
action send_ack: req => next.ack and next.req
action idle: true => true
#: Weak fairness on ack
#: id: wf_ack
weak_fair send_ack
#: Raw eventually
#: id: ev_raw
eventually ack
#: Macro inevitable
#: id: ev_macro
inevitable ack
#: Raw always_eventually
#: id: ae_raw
always_eventually req -> ack
#: Macro leads_to
#: id: ae_macro
leads_to req -> ack
"""
        decl_spec = declarative_parser.parse_declarative_spec(proto_schema, spec_text)
        ann = ar.read_dsl_annotations(spec_text, proto_schema)
        self.assertEqual(len(decl_spec.eventuallies), 2)
        self.assertEqual(len(decl_spec.always_eventuallies), 2)
        self.assertEqual(ann.by_property[("eventually", 0)].id, "ev_raw")
        self.assertEqual(ann.by_property[("eventually", 1)].id, "ev_macro")
        self.assertEqual(ann.by_property[("always_eventually", 0)].id, "ae_raw")
        self.assertEqual(ann.by_property[("always_eventually", 1)].id, "ae_macro")
        self.assertEqual(ann.by_id["wf_ack"].target_kind, "fairness")


class SrcNormalizationTest(unittest.TestCase):
    def test_src_normalization_rules_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "inc").mkdir()
            (root / "inc" / "sub.xry").write_text(
                "\n".join([
                    "#: Included var with relative, anchor+line, abs, URL, and dup sources",
                    "#: src: docs/req.md#sec:1, specs/s.md:10:2#hdr, https://example.com/x#a:1",
                    "#: src: /abs/../etc/conf.txt, ../../../outside.md, a.md, sub/../a.md",
                    "var x",
                ]) + "\n",
                encoding="utf-8",
            )
            main_text = "\n".join([
                "mode bmc",
                "steps 0",
                "include inc/sub.xry",
                "init x",
                "forbid not x",
            ]) + "\n"
            (root / "main.xry").write_text(main_text, encoding="utf-8")

            ann = ar.read_xry_annotations(main_text, base_dir=root, source_name="main.xry")
            self.assertEqual(
                ann.by_var["x"].src,
                (
                    "inc/docs/req.md#sec:1",
                    "inc/specs/s.md:10:2#hdr",
                    "https://example.com/x#a:1",
                    "/etc/conf.txt",
                    "../../outside.md",
                    "inc/a.md",
                ),
            )

        # In-memory base_dir=None preserves relative path and still rejects empty path
        inmem = """\
mode bmc
steps 0
#: src: docs/rel.md#L5
var y
init y
forbid not y
"""
        ann_mem = ar.read_xry_annotations(inmem)
        self.assertEqual(ann_mem.by_var["y"].src, ("docs/rel.md#L5",))

        with self.assertRaises(ar.AnnotationError):
            ar.read_xry_annotations("mode bmc\nsteps 0\n#: src: #L42\nvar z\ninit z\nforbid not z\n")
        with self.assertRaises(ar.AnnotationError):
            ar.read_xry_annotations("mode bmc\nsteps 0\n#: src: :42\nvar z\ninit z\nforbid not z\n")


class AnnotationErrorMatrixTest(unittest.TestCase):
    def _assert_err(self, text: str, expected_sub: str, *, line: int | None = None, file: str | None = "main.xry", files: dict[str, str] | None = None):
        if files is None:
            with self.assertRaises(ar.AnnotationError) as ctx:
                ar.read_xry_annotations(text, source_name=file)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for rel, body in files.items():
                    p = root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(body, encoding="utf-8")
                with self.assertRaises(ar.AnnotationError) as ctx:
                    ar.read_xry_annotations(text, base_dir=root, source_name=file)
        self.assertIn(expected_sub, ctx.exception.message)
        if line is not None:
            self.assertEqual(ctx.exception.line, line)
        if file is not None and files is None:
            self.assertEqual(ctx.exception.file, file)
        return ctx.exception

    def test_xry_error_matrix(self):
        # Empty `#:`
        self._assert_err("mode bmc\nsteps 0\n#:   \nvar x\ninit x\nforbid not x\n", "empty `#:`", line=3)
        # Orphan before blank line
        self._assert_err("mode bmc\nsteps 0\n#: hello\n\nvar x\ninit x\nforbid not x\n", "blank line", line=3)
        # Orphan at EOF
        self._assert_err("mode bmc\nsteps 0\nvar x\ninit x\nforbid not x\n#: trailing\n", "end of file", line=6)
        # Orphan before non-annotatable mode/steps
        self._assert_err("#: bad\nmode bmc\nsteps 0\nvar x\ninit x\nforbid not x\n", "cannot be annotated", line=1)
        self._assert_err("mode bmc\n#: bad\nsteps 0\nvar x\ninit x\nforbid not x\n", "cannot be annotated", line=2)
        # Inline trailing `#:`
        self._assert_err("mode bmc\nsteps 0\nvar x #: inline\ninit x\nforbid not x\n", "inline trailing `#:`", line=3)
        self._assert_err("mode bmc\nsteps 0\nvar x # note #: inline\ninit x\nforbid not x\n", "inline trailing `#:`", line=3)
        # Normal comment with `#:` is ALLOWED!
        ok_ann = ar.read_xry_annotations("mode bmc\nsteps 0\n# Note: #: is doc syntax\nvar x\ninit x\nforbid not x\n")
        self.assertEqual(ok_ann.by_var, {})
        # Continuation line without key
        self._assert_err("mode bmc\nsteps 0\n#: line1\n#: line2 without key\nvar x\ninit x\nforbid not x\n", "expected `<key>: <value>`", line=4)
        # Empty key value
        self._assert_err("mode bmc\nsteps 0\n#: label:\nvar x\ninit x\nforbid not x\n", "empty value", line=3)
        # Unknown key
        self._assert_err("mode bmc\nsteps 0\n#: priority: high\nvar x\ninit x\nforbid not x\n", "unknown annotation key", line=3)
        # Reserved keys role/api/params
        for rk in ("role", "api", "params"):
            self._assert_err(f"mode bmc\nsteps 0\n#: {rk}: foo\nvar x\ninit x\nforbid not x\n", "reserved", line=3)
        # Mismatched keys
        self._assert_err("mode bmc\nsteps 0\n#: values: a=b\nvar x\ninit x\nforbid not x\n", "`values` is not allowed", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: id: v_id\nvar x\ninit x\nforbid not x\n", "`id` is not allowed", line=3)
        # Duplicate keys
        self._assert_err("mode bmc\nsteps 0\n#: free text\n#: label: second\nvar x\ninit x\nforbid not x\n", "duplicate `label`", line=4)
        self._assert_err("mode bmc\nsteps 0\n#: id: p1\n#: id: p2\nvar x\ninit x\nforbid not x\nforbid x\n", "duplicate `id`", line=4)
        # Forbidden / duplicate / quoted `id`
        self._assert_err("mode bmc\nsteps 0\nvar x\ninit x\n#: id: \"P_Q\"\nforbid not x\n", "cannot be quoted", line=5)
        self._assert_err("mode bmc\nsteps 0\nvar x\ninit x\n#: id: F0\nforbid not x\n", "reserved positional property ID", line=5)
        self._assert_err("mode bmc\nsteps 0\nvar x\ninit x\n#: id: x\nforbid not x\n", "collides with", line=5)
        self._assert_err(
            "mode bmc\nsteps 1\nvar x\ninit x\naction step_act: x => next.x\n#: id: step_act\nforbid not x\n",
            "collides with",
            line=6,
        )
        self._assert_err("mode bmc\nsteps 0\nvar x\ninit x\n#: id: same\nforbid not x\n#: id: same\nforbid x\n", "duplicate annotation `id`", line=7)

        # Mid-block `#` comment keeps the annotation block intact (`doc_label` and `id` both preserved)
        mid_comment_ann = ar.read_xry_annotations(
            "mode bmc\nsteps 0\nvar x\ninit x\n#: Preserved free-text label\n# regular comment inside block\n#: id: keep_both\nforbid not x\n"
        )
        self.assertEqual(mid_comment_ann.by_id["keep_both"].doc_label, "Preserved free-text label")
        # Values mismatch / malformed
        self._assert_err("mode bmc\nsteps 0\n#: values: a=1\nenum s = a | b\ninit s==a\nforbid s==b\n", "missing: b", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: values: a=1, b=2, c=3\nenum s = a | b\ninit s==a\nforbid s==b\n", "unexpected: c", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: values: a=1, a=2, b=3\nenum s = a | b\ninit s==a\nforbid s==b\n", "duplicate key 'a'", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: values: a, b=2\nenum s = a | b\ninit s==a\nforbid s==b\n", "must have `=`", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: values: a=, b=2\nenum s = a | b\ninit s==a\nforbid s==b\n", "empty label", line=3)
        # List empty element, bad escape, unclosed quote
        self._assert_err("mode bmc\nsteps 0\n#: ref: A, , B\nvar x\ninit x\nforbid not x\n", "empty element", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: ref: A,\nvar x\ninit x\nforbid not x\n", "empty element", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: label: \"bad\\q\"\nvar x\ninit x\nforbid not x\n", "unsupported escape sequence", line=3)
        self._assert_err("mode bmc\nsteps 0\n#: label: \"unclosed\nvar x\ninit x\nforbid not x\n", "unclosed double-quoted string", line=3)
        # Include boundary errors
        exc1 = self._assert_err(
            "mode bmc\nsteps 0\n#: before include\ninclude sub.xry\ninit x\nforbid not x\n",
            "`include` cannot be annotated",
            file="main.xry",
            line=3,
            files={"sub.xry": "var x\n"},
        )
        self.assertEqual(exc1.file, "main.xry")
        exc2 = self._assert_err(
            "mode bmc\nsteps 0\ninclude inc/sub.xry\ninit x\nforbid not x\n",
            "end of file",
            file="main.xry",
            files={"inc/sub.xry": "var x\n#: orphan at eof of sub\n"},
        )
        self.assertEqual(exc2.file, "inc/sub.xry")
        self.assertEqual(exc2.line, 2)
        exc3 = self._assert_err(
            "mode bmc\nsteps 0\ninclude inc/sub.xry #: trailing\ninit x\nforbid not x\n",
            "inline trailing `#:`",
            file="main.xry",
            line=3,
            files={"inc/sub.xry": "var x\n"},
        )
        self.assertEqual(exc3.file, "main.xry")

    def test_dsl_pool_inner_annotation_error(self):
        schema = declarative_schema.resolve_declarative_schema("cluster")
        bad_dsl = """\
mode induction
steps 1
pool nodes 2 {
  #: field label inside pool is unsupported
  healthy: bool = true
}
forbid not nodes[0].healthy
"""
        with self.assertRaises(ar.AnnotationError) as ctx:
            ar.read_dsl_annotations(bad_dsl, schema, source_name="pool.dsl")
        self.assertEqual(ctx.exception.file, "pool.dsl")
        self.assertEqual(ctx.exception.line, 4)
        self.assertIn("pool", ctx.exception.message)


class ZeroImpactAndShippedSchemasTest(unittest.TestCase):
    def test_xry_bmc_compiler_zero_impact_across_all_modes(self):
        specs = [
            (
                "bmc",
                "mode bmc\nsteps 2\nenum st = a | b\nvar x\ninit st == a and not x\nrule true\naction go: st == a => next.st == b and next.x\nforbid st == b and not x\n",
            ),
            (
                "induction",
                "mode induction\nsteps 1\nint c 0..3\ninit c == 0\nrule c <= 3\naction step: c < 2 => next.c == c + 1\ninvariant c <= 2\n",
            ),
            (
                "ltl_complete",
                "mode ltl_complete\nsteps 2\nvar done\ninit not done\naction finish: not done => next.done\naction loop: done => next.done\nweak_fair finish\neventually done\nalways_eventually not done -> done\n",
            ),
        ]
        for label, clean in specs:
            with self.subTest(mode=label):
                annotated = _annotate_spec_lines(clean, None)
                ann = ar.read_xry_annotations(annotated)
                self.assertGreater(len(ann.by_loc), 0)

                s1 = bc.parse_spec(clean)
                s2 = bc.parse_spec(annotated)
                self.assertEqual(bc.sanity_cnf(s1).clauses, bc.sanity_cnf(s2).clauses)
                self.assertEqual(bc.sanity_cnf(s1).num_vars, bc.sanity_cnf(s2).num_vars)
                p1 = [(name, c.num_vars, c.clauses, c.loop_vars) for name, c in bc.iter_phases(s1)]
                p2 = [(name, c.num_vars, c.clauses, c.loop_vars) for name, c in bc.iter_phases(s2)]
                self.assertEqual(p1, p2)
                if s1.mode in ("ltl", "ltl_complete"):
                    f1 = bc.fair_run_cnf(s1)
                    f2 = bc.fair_run_cnf(s2)
                    self.assertEqual((f1.num_vars, f1.clauses, f1.loop_vars), (f2.num_vars, f2.clauses, f2.loop_vars))

    def test_all_9_shipped_schemas_zero_impact_python_and_rust(self):
        items = _shipped_schemas_and_specs()
        self.assertEqual(len(items), 57)
        use_rust = rust_bridge.active_forge_bin() is not None

        for label, spath, clean_text, bdir in items:
            with self.subTest(example=label):
                schema = declarative_schema.load_declarative_schema(spath)
                annotated = _annotate_spec_lines(clean_text, schema)
                ann = ar.read_dsl_annotations(annotated, schema, base_dir=bdir, source_name=f"{label}.dsl")
                self.assertGreater(len(ann.by_loc), 0)

                spec1 = declarative_parser.parse_declarative_spec(schema, clean_text, base_dir=bdir)
                spec2 = declarative_parser.parse_declarative_spec(schema, annotated, base_dir=bdir)
                self.assertEqual(declarative_xry.emit_xry(spec1), declarative_xry.emit_xry(spec2))
                sem1 = declarative_semantics.build_semantics(spec1)
                sem2 = declarative_semantics.build_semantics(spec2)
                self.assertEqual(sem1, sem2)

                if use_rust:
                    r1 = rust_bridge.decl_compile_rust(spath, clean_text, base_dir=bdir)
                    r2 = rust_bridge.decl_compile_rust(spath, annotated, base_dir=bdir)
                    self.assertEqual(r1["xry"], r2["xry"])
                    self.assertEqual(r1["semantics"], r2["semantics"])
                    self.assertEqual(r1["xry"], declarative_xry.emit_xry(spec1))
                    self.assertEqual(r1["semantics"], sem1)


class PragmaSeparationUnitTest(unittest.TestCase):
    def test_pragma_detectors_ignore_colon_annotations_and_preserve_real_pragmas(self):
        # Free-form annotation and trailing `#:` never enable pragmas
        for text in (
            "#: meta:allow-stronger note",
            "#: meta:allow-redundant note",
            "#: meta:allow-redundant:all note",
            "# regular comment #: meta:allow-stronger",
            "# regular comment #: meta:allow-redundant",
            "# regular comment #: meta:allow-redundant:all",
        ):
            self.assertFalse(mutator.has_allow_stronger(text), text)
            self.assertFalse(mutator.has_allow_redundant(text), text)
            self.assertIsNone(declarative_meta._parse_allow_redundant_mode(text), text)

        # Real pragma before `#:` on the same line IS honored
        self.assertTrue(mutator.has_allow_stronger("# meta:allow-stronger #: note"))
        self.assertTrue(mutator.has_allow_redundant("# meta:allow-redundant #: note"))
        self.assertEqual(declarative_meta._parse_allow_redundant_mode("# meta:allow-redundant #: note"), "scoped")
        self.assertEqual(declarative_meta._parse_allow_redundant_mode("# meta:allow-redundant:all #: note"), "all")

    def test_xry_and_dsl_loops_preserve_flags_across_adjacent_annotations(self):
        xry_src = """\
mode induction
steps 0
var a
var b
init a and b
#: id: A0
#: label: "meta:allow-stronger"
forbid not a
#: id: R_PROP
# meta:allow-stronger
#: src: req.md#L1
forbid not b
"""
        resolved_xry = bc.resolve_includes(xry_src)
        props_xry = mutator._extract_xry_properties(resolved_xry)
        self.assertEqual(len(props_xry), 2)
        self.assertFalse(props_xry[0][1].allow_stronger)
        self.assertTrue(props_xry[1][1].allow_stronger)

        schema = declarative_schema.resolve_declarative_schema("state_machine")
        dsl_src = """\
mode induction
steps 1
states s0, s1
initial s0
var p
var q
init not p and not q
#: Guard docs with meta:allow-redundant:all x.meta.tag: "meta:allow-redundant"
transition go: s0 -> s1 when p and q set p
# meta:allow-redundant:all
#: Docs adjacent to real pragma
transition stay: s0 -> s1 when not p set q
#: property with meta:allow-stronger in #: label
forbid state == s1 and not p
# meta:allow-stronger
#: property allowed via preceding pragma
forbid state == s1 and not q
"""
        resolved_dsl = declarative_parser._resolve_includes(dsl_src, schema.keywords["include"], False, None, None)
        decl_spec = declarative_parser.parse_declarative_spec(schema, dsl_src)
        mutants = declarative_meta.generate_mutants(schema, decl_spec, resolved_dsl, root_source_name=None)
        go_muts = [m for m in mutants if "go" in m.label]
        stay_muts = [m for m in mutants if "stay" in m.label]
        self.assertGreater(len(go_muts), 0)
        self.assertGreater(len(stay_muts), 0)
        self.assertTrue(all(not m.allow_redundant for m in go_muts))
        self.assertTrue(any(m.allow_redundant for m in stay_muts))

        dprops = declarative_meta._extract_declarative_properties(schema, decl_spec, resolved_dsl)
        self.assertEqual(len(dprops), 2)
        self.assertFalse(dprops[0].entry.allow_stronger)
        self.assertTrue(dprops[1].entry.allow_stronger)


@requires_cadical
@requires_kernel
class AnnotationPragmaParityTest(unittest.TestCase):
    def test_xry_meta_pragma_isolation_python_and_rust_parity(self):
        use_rust = rust_bridge.active_forge_bin() is not None
        # Case 1: `#: meta:allow-stronger` must NOT suppress `--check-properties` WARN (weak property / redundant antecedent)
        xry_fake = """\
mode bmc
steps 1
var ok
var trig
init ok and not trig
action step: true => next.ok == ok and next.trig == trig
#: meta:allow-stronger false suppression attempt
#: label: "meta:allow-stronger"
#: id: P_FAKE
invariant trig -> ok
"""
        # Same property preceded by REAL `# meta:allow-stronger` + `#:` line MUST allow it
        xry_real = """\
mode bmc
steps 1
var ok
var trig
init ok and not trig
action step: true => next.ok == ok and next.trig == trig
# meta:allow-stronger
#: id: P_REAL
invariant trig -> ok
"""
        for spec_txt, exp_allow in ((xry_fake, False), (xry_real, True)):
            with tempfile.TemporaryDirectory() as tmp:
                xry_path = Path(tmp) / "spec.xry"
                xry_path.write_text(spec_txt, encoding="utf-8")
                jpath = Path(tmp) / "rep.json"
                # Run Python meta
                with mock.patch("rust_bridge.active_forge_bin", return_value=None):
                    ok_py = mutator.run_meta_verification(
                        xry_path,
                        depth=None,
                        check_properties=True,
                        json_out=jpath,
                    )
                rep_py = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertEqual(ok_py, exp_allow)
                self.assertEqual(rep_py["properties"][0]["allow_stronger"], exp_allow)

                if use_rust:
                    r_out = rust_bridge.meta_xry_rust(
                        bc.resolve_includes(spec_txt),
                        cadical_path(),
                        str(KERNEL_BIN),
                        check_properties=True,
                        include_json_report=True,
                    )
                    self.assertEqual(bool(r_out["ok"]), exp_allow)
                    self.assertEqual(bool(r_out["json_report"]["properties"][0]["allow_stronger"]), exp_allow)

        # Case 2: `.xry` LTL `--check-liveness-support` with `#: meta:allow-redundant`
        ltl_fake_unused = """\
mode ltl_complete
steps 1
var ok
init ok
#: meta:allow-redundant false suppression
#: label: "meta:allow-redundant"
action extra: true => next.ok
# meta:allow-redundant
action stay_ok: true => next.ok
eventually ok
"""
        ltl_real_unused = """\
mode ltl_complete
steps 1
var ok
init ok
# meta:allow-redundant
#: label: real suppression with adjacent annotation
action extra: true => next.ok
# meta:allow-redundant
action stay_ok: true => next.ok
eventually ok
"""
        for spec_txt, exp_ok in ((ltl_fake_unused, False), (ltl_real_unused, True)):
            resolved = bc.resolve_includes(spec_txt)
            exp_status = "REDUNDANT_ALLOWED" if exp_ok else "LIVENESS_REDUNDANT"
            with tempfile.TemporaryDirectory() as tmp:
                xry_path = Path(tmp) / "ltl.xry"
                jpath = Path(tmp) / "ltl_rep.json"
                xry_path.write_text(spec_txt, encoding="utf-8")
                with mock.patch("rust_bridge.active_forge_bin", return_value=None):
                    ok_py = mutator.run_meta_verification(xry_path, check_liveness_support=True, json_out=jpath)
                rep_py = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertEqual(ok_py, exp_ok, rep_py)
                extra_py = [r for r in rep_py["liveness_support"] if "action extra:" in r["label"]]
                self.assertEqual(len(extra_py), 1)
                self.assertEqual(extra_py[0]["status"], exp_status)
            if use_rust:
                r_out = rust_bridge.meta_xry_rust(
                    resolved,
                    cadical_path(),
                    str(KERNEL_BIN),
                    check_liveness_support=True,
                    include_json_report=True,
                )
                self.assertEqual(bool(r_out["ok"]), exp_ok, r_out)
                extra_rs = [r for r in r_out["json_report"]["liveness_support"] if "action extra:" in r["label"]]
                self.assertEqual(len(extra_rs), 1)
                self.assertEqual(extra_rs[0]["status"], exp_status)

    def test_dsl_meta_pragma_isolation_python_and_rust_parity(self):
        use_rust = rust_bridge.active_forge_bin() is not None
        schema_path = declarative_schema.is_declarative_domain("state_machine")
        self.assertIsNotNone(schema_path)

        # Redundant conjunct `when true and true` after annotation mentioning `meta:allow-redundant:all`
        dsl_fake = """\
mode bmc
steps 1
states idle, done
initial idle
var flag
init not flag
#: meta:allow-redundant:all in label
#: src: spec.md#L1
assume not flag or flag
transition finish: idle -> done set flag
forbid state == done and not flag
"""
        dsl_real = """\
mode bmc
steps 1
states idle, done
initial idle
var flag
init not flag
# meta:allow-redundant
#: id: req_taut
#: x.meta.note: docs
assume not flag or flag
transition finish: idle -> done set flag
forbid state == done and not flag
"""
        for spec_txt, exp_ok in ((dsl_fake, False), (dsl_real, True)):
            with tempfile.TemporaryDirectory() as tmp:
                dsl_path = Path(tmp) / "spec.dsl"
                dsl_path.write_text(spec_txt, encoding="utf-8")
                jpath = Path(tmp) / "drep.json"
                with mock.patch("rust_bridge.active_forge_bin", return_value=None):
                    rc_py = declarative_meta.run_declarative_meta(
                        dsl_path,
                        "state_machine",
                        json_out=jpath,
                    )
                rep = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertEqual(rc_py == 0, exp_ok, rep)
                if use_rust:
                    r_out = rust_bridge.decl_meta_rust(
                        schema_path,
                        spec_txt,
                        cadical_path(),
                        str(KERNEL_BIN),
                        include_json_report=True,
                    )
                    self.assertEqual(int(r_out["exit_code"]) == 0, exp_ok, r_out)

        # Also test `--check-properties` with `meta:allow-stronger` in `.dsl` (fake in `#:` vs real `# meta:allow-stronger`)
        dsl_prop_fake = """\
mode bmc
steps 1
states idle, done
initial idle
var flag
var gate
init not flag and not gate
transition prep: idle -> idle set flag
transition finish: idle -> done when flag set gate
#: meta:allow-stronger false attempt
#: id: req_inv_fake
invariant gate -> flag
"""
        dsl_prop_real = """\
mode bmc
steps 1
states idle, done
initial idle
var flag
var gate
init not flag and not gate
transition prep: idle -> idle set flag
transition finish: idle -> done when flag set gate
# meta:allow-stronger
#: id: req_inv_real
invariant gate -> flag
"""
        for spec_txt, exp_allow in ((dsl_prop_fake, False), (dsl_prop_real, True)):
            with tempfile.TemporaryDirectory() as tmp:
                dsl_path = Path(tmp) / "p.dsl"
                dsl_path.write_text(spec_txt, encoding="utf-8")
                jpath = Path(tmp) / "prep.json"
                with mock.patch("rust_bridge.active_forge_bin", return_value=None):
                    rc_py = declarative_meta.run_declarative_meta(
                        dsl_path,
                        "state_machine",
                        check_properties=True,
                        json_out=jpath,
                    )
                rep = json.loads(jpath.read_text(encoding="utf-8"))
                exp_nt = "waived" if exp_allow else "vacuity_risk"
                exp_row = "STRONGER_ALLOWED" if exp_allow else "STRENGTHENED_SURVIVED"
                self.assertEqual(bool(rep["properties"][0]["allow_stronger"]), exp_allow, rep)
                self.assertEqual(rep["properties"][0]["non_trivial_status"], exp_nt, rep)
                self.assertEqual(rep["property_strengthening"][0]["status"], exp_row, rep)
                self.assertEqual(rc_py, 0, rep)
                if use_rust:
                    r_out = rust_bridge.decl_meta_rust(
                        schema_path,
                        spec_txt,
                        cadical_path(),
                        str(KERNEL_BIN),
                        check_properties=True,
                        include_json_report=True,
                    )
                    rj = r_out["json_report"]
                    self.assertEqual(bool(rj["properties"][0]["allow_stronger"]), exp_allow, r_out)
                    self.assertEqual(rj["properties"][0]["non_trivial_status"], exp_nt, r_out)
                    self.assertEqual(rj["property_strengthening"][0]["status"], exp_row, r_out)
                    self.assertEqual(int(r_out["exit_code"]), rc_py, r_out)


class FaultInjectionSelfTest(unittest.TestCase):
    def _check_boundary_isolation(self, reader_fn) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "inc.xry").write_text("var a\n#: orphan EOF in included file", encoding="utf-8")
            main_txt = "mode bmc\nsteps 0\ninclude inc.xry\nvar b\ninit a and b\nforbid not (a and b)\n"
            (root / "main.xry").write_text(main_txt, encoding="utf-8")
            with self.assertRaises(ar.AnnotationError):
                reader_fn(main_txt, base_dir=root, source_name="main.xry")

    def _check_values_exact_match(self, reader_fn) -> None:
        spec = "mode bmc\nsteps 0\n#: values: a=first\nenum e = a | b\ninit e == a\nforbid e == b\n"
        with self.assertRaises(ar.AnnotationError):
            reader_fn(spec)

    def _check_unknown_key_rejection(self, reader_fn) -> None:
        spec = "mode bmc\nsteps 0\n#: bogus_key: val\nvar a\ninit a\nforbid not a\n"
        with self.assertRaises(ar.AnnotationError):
            reader_fn(spec)

    def _check_pragma_truncation(self) -> None:
        self.assertFalse(mutator.has_allow_stronger("#: meta:allow-stronger"))
        self.assertFalse(mutator.has_allow_redundant("# comment #: meta:allow-redundant"))
        self.assertIsNone(declarative_meta._parse_allow_redundant_mode("#: meta:allow-redundant:all"))

    def test_fault_injections_all_caught(self):
        # 1. File-boundary isolation disabled (simulated flattened reader without include boundary)
        def broken_flat_reader(text: str, *, base_dir: Path | None = None, source_name: str | None = None):
            flat = "\n".join(sl.text for sl in bc.resolve_includes(text, base_dir=base_dir, source_name=source_name))
            return ar.read_xry_annotations(flat, source_name=source_name)

        with self.assertRaises(AssertionError):
            self._check_boundary_isolation(broken_flat_reader)

        # 2. Exact `values` validation disabled
        with mock.patch("annotation_reader._validate_block_target", return_value=None):
            with self.assertRaises(AssertionError):
                self._check_values_exact_match(ar.read_xry_annotations)

        # 3. Unknown key rejection disabled
        orig_parse_block = ar._parse_block

        def permissive_parse_block(block, *, cur_dir, root_base, cur_file):
            try:
                return orig_parse_block(block, cur_dir=cur_dir, root_base=root_base, cur_file=cur_file)
            except ar.AnnotationError as exc:
                if "unknown annotation key" in exc.message:
                    return (block[0][0], "ignored", None, None, (), (), {})
                raise

        with mock.patch("annotation_reader._parse_block", side_effect=permissive_parse_block):
            with self.assertRaises(AssertionError):
                self._check_unknown_key_rejection(ar.read_xry_annotations)

        # 4. Pragma `#:` truncation disabled
        with (
            mock.patch("mutator.has_allow_stronger", lambda t: bool(mutator._ALLOW_STRONGER_RE.search(t))),
            mock.patch("mutator.has_allow_redundant", lambda t: bool(mutator._ALLOW_REDUNDANT_RE.search(t))),
            mock.patch(
                "declarative_meta._parse_allow_redundant_mode",
                lambda t: "all" if declarative_meta._ALLOW_REDUNDANT_ALL_RE.search(t) else ("conjunct" if declarative_meta._ALLOW_REDUNDANT_RE.search(t) else None),
            ),
        ):
            with self.assertRaises(AssertionError):
                self._check_pragma_truncation()


if __name__ == "__main__":
    unittest.main()
