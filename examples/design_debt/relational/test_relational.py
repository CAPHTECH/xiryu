"""Replay relational designs with the native xiryu CLI and the external frontend."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import tomllib
import unittest

from relational import compile_source

HERE = Path(__file__).resolve().parent
X = os.environ.get("XIRYU_BIN", HERE.parents[2] / "xiryu-forge-rs/target/release/xiryu")
PLUGIN = ["--frontend-plugin", "plugin.toml"]


class Relational(unittest.TestCase):
    def cli(self, command, *args, code=0):
        result = subprocess.run([X, command, *args], cwd=HERE, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout

    def test_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "v2.dsl"
            lines = (HERE.parent / "membership/v2.dsl").read_text().splitlines()
            req.write_bytes(("\r\n".join(lines) + "\r\n").encode())
            for manifest in ("plugin.toml", "tier1.toml"):
                out = self.cli("refine", "--frontend-plugin", manifest, "rows.toml", req, "map.txt")
                self.assertIn("REFINES", out)

    def test_swapped_roles(self):
        # Break Path A alone. The reference must reject the affected transition.
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("plugin.toml", "schema.toml", "reference.py"):
                shutil.copy(HERE / name, tmp)
            source = (HERE / "relational.py").read_text()
            anchor = "            require(name not in labels"
            self.assertEqual(source.count(anchor), 1)
            swap = ('            name = {"assign_C_V_reader": "assign_C_V_admin", '
                    '"assign_C_V_admin": "assign_C_V_reader"}.get(name, name)')
            (Path(tmp) / "relational.py").write_text(source.replace(anchor, swap + "\n" + anchor))
            out = self.cli("check", "--frontend-plugin", Path(tmp) / "plugin.toml",
                           "--json", "tenants.toml", code=2)
            failure = json.loads(out)["results"][0]
            self.assertEqual(failure["status"], "DOMAIN MISMATCH")
            self.assertIn("Trans(assign_C_V_", failure["error"])

    def test_sqlite_effects(self):
        # Independent DDL and commands. Include a second active tenant in every path.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE org(t TEXT PRIMARY KEY);
            CREATE TABLE account(u TEXT PRIMARY KEY);
            CREATE TABLE member(t TEXT REFERENCES org, u TEXT REFERENCES account, PRIMARY KEY(t,u));
            CREATE TABLE "grant"(t TEXT, u TEXT, role TEXT, PRIMARY KEY(t,u,role),
                UNIQUE(t,u), FOREIGN KEY(t,u) REFERENCES member(t,u));
            INSERT INTO org VALUES ('A'), ('B'), ('C'), ('D');
            INSERT INTO account VALUES ('U'), ('V');
        """)
        paths = {}
        for tenant in "ABCD":
            for user in "UV":
                other = ("B" if tenant == "A" else "A", user)
                pair = (tenant, user)
                for role in ("reader", "admin"):
                    grant = (*pair, role)
                    steps = [("join", other), ("assign", (*other, "reader")),
                             ("join", pair), ("assign", grant), ("revoke", grant), ("leave", pair)]
                    paths[" -> ".join("_".join((op, *args)) for op, args in steps)] = steps
        paths["join_A_U -> assign_A_U_reader -> promote"] = [
            ("join", ("A", "U")), ("assign", ("A", "U", "reader")), ("promote", ())]
        statements = {
            "join": "INSERT INTO member VALUES (?,?)",
            "assign": 'INSERT INTO "grant" VALUES (?,?,?)',
            "revoke": 'DELETE FROM "grant" WHERE t=? AND u=? AND role=?',
            "leave": "DELETE FROM member WHERE t=? AND u=?",
            "promote": """UPDATE "grant" SET role='admin' WHERE t='A' AND u='U' AND role='reader'""",
        }
        args = [arg for path in paths for arg in ("--capability", path)]
        checks = json.loads(self.cli("capability", *PLUGIN, "--json", *args, "tenants.toml"))["checks"]
        self.assertCountEqual([c["spec"] for c in checks], list(paths))
        for check in checks:
            db.execute("SAVEPOINT scenario")
            for (op, args), step in zip(paths[check["spec"]], check["witness"][1:], strict=True):
                self.assertEqual(db.execute(statements[op], args).rowcount, 1)
                expected = {"_".join((t, *row)) for t in ("org", "account", "member", "grant")
                            for row in db.execute(f'SELECT * FROM "{t}"')}
                actual = {k for k, v in step["state"].items() if v is True}
                self.assertEqual(actual, expected, (check["spec"], op))
            db.execute("ROLLBACK TO scenario")
            db.execute("RELEASE scenario")

    def test_absent_and_duplicate_operations(self):
        # Safety invariants cannot detect a newly accepted no-op.
        paths = ["join_A_U -> promote"]
        for t in "ABCD":
            for u in "UV":
                join = f"join_{t}_{u}"
                paths.extend([f"{join} -> {join}", f"leave_{t}_{u}"])
                for role in ("reader", "admin"):
                    assign = f"assign_{t}_{u}_{role}"
                    paths.extend([f"{join} -> {assign} -> {assign}", f"revoke_{t}_{u}_{role}"])
        args = [arg for path in paths for arg in ("--capability", path)]
        report = json.loads(self.cli("capability", *PLUGIN, "--json", *args, "tenants.toml", code=1))
        self.assertCountEqual([c["spec"] for c in report["checks"]], paths)
        for check in report["checks"]:
            self.assertEqual(check["status"], "UNSATISFIED", check["spec"])

    def test_migration_and_rollback(self):
        # Existing tenant data can be copied. Reverse uniqueness fails after a second grant.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE member(t TEXT,u TEXT,PRIMARY KEY(t,u));
            INSERT INTO member VALUES ('A','U'), ('B','U'), ('B','V');
            CREATE TABLE legacy(t TEXT,u TEXT UNIQUE,role TEXT,
                               FOREIGN KEY(t,u) REFERENCES member(t,u));
            INSERT INTO legacy VALUES ('A','U','admin'), ('B','V','reader');
            CREATE TABLE scoped(t TEXT,u TEXT,role TEXT,UNIQUE(t,u),
                               FOREIGN KEY(t,u) REFERENCES member(t,u));
            INSERT INTO scoped SELECT * FROM legacy;
        """)
        original = db.execute("SELECT * FROM legacy ORDER BY t,u").fetchall()
        self.assertEqual(db.execute("SELECT * FROM scoped ORDER BY t,u").fetchall(), original)
        db.execute("INSERT INTO scoped VALUES ('B','U','reader')")
        db.execute("SAVEPOINT reverse_copy")
        db.execute("DELETE FROM legacy")
        with self.assertRaises(sqlite3.IntegrityError) as error:
            db.execute("INSERT INTO legacy SELECT * FROM scoped")
        self.assertEqual(error.exception.sqlite_errorname, "SQLITE_CONSTRAINT_UNIQUE")
        db.execute("ROLLBACK TO reverse_copy")
        self.assertEqual(db.execute("SELECT * FROM legacy ORDER BY t,u").fetchall(), original)
        self.assertEqual(db.execute("SELECT count(*) FROM scoped").fetchone(), (3,))

    def test_sqlite_constraints(self):
        # Two dependents share a composite parent. NULL skips FK and UNIQUE comparisons.
        ddl = """
        PRAGMA foreign_keys=ON;
        CREATE TABLE parent(t TEXT, u TEXT, r TEXT, PRIMARY KEY(t,u));
        CREATE TABLE child(id TEXT PRIMARY KEY, t TEXT, u TEXT, UNIQUE(t,u),
            FOREIGN KEY(t,u) REFERENCES parent(t,u));
        CREATE TABLE audit(t TEXT, u TEXT, PRIMARY KEY(t,u),
            FOREIGN KEY(t,u) REFERENCES parent(t,u));
        INSERT INTO parent VALUES ('A','U','R');
        INSERT INTO child VALUES ('X','A','U');
        INSERT INTO audit VALUES ('A','U');
        """
        schema = """
invariants = ["child_X_A_U -> (parent_A_U_R or parent_A_U_S)"]
[domain]
t=["A","B"]
u=["U"]
r=["R","S"]
id=["X","Y"]
[table.parent]
columns=["t","u","r"]
primary=["t","u"]
initial=[["A","U","R"]]
[table.child]
columns=["id","t","u"]
primary=["id"]
nullable=["u"]
unique=[["t","u"]]
references=["parent"]
initial=[["X","A","U"]]
[table.audit]
columns=["t","u"]
primary=["t","u"]
references=["parent"]
initial=[["A","U"]]
[action.remove]
table="parent"
op="delete"
row=["A","U","R"]
[action.move]
table="parent"
op="update"
row=["A","U","R"]
to=["B","U","R"]
[action.edit]
table="parent"
op="update"
row=["A","U","R"]
to=["A","U","S"]
[action.detach]
table="child"
op="update"
row=["X","A","U"]
to=["X","B","NULL"]
[action.append]
table="child"
op="insert"
row=["Y","B","NULL"]
[action.erase]
table="audit"
op="delete"
row=["A","U"]
"""
        sql = dict(remove="DELETE FROM parent", move="UPDATE parent SET t='B'",
                   edit="UPDATE parent SET r='S'", detach="UPDATE child SET t='B',u=NULL",
                   append="INSERT INTO child VALUES ('Y','B',NULL)", erase="DELETE FROM audit")
        scenarios = ["move", "edit", "remove", "detach -> remove", "erase -> remove",
                     "detach -> append -> erase -> remove"]
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "keys.toml"
            model.write_text(schema)
            args = [arg for path in scenarios for arg in ("--capability", path)]
            checks = json.loads(self.cli("capability", *PLUGIN, "--json", *args, model, code=1))["checks"]
        self.assertCountEqual([c["spec"] for c in checks], scenarios)
        for check in checks:
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.executescript(ddl)
            observed = []
            try:
                for action in check["spec"].split(" -> "):
                    self.assertEqual(db.execute(sql[action]).rowcount, 1)
                    observed.append({"_".join([t, *(v or "NULL" for v in row)])
                                     for t in ("parent", "child", "audit")
                                     for row in db.execute(f"SELECT * FROM {t}")})
            except sqlite3.IntegrityError as exc:
                self.assertEqual(exc.sqlite_errorname, "SQLITE_CONSTRAINT_FOREIGNKEY")
                self.assertEqual(check["status"], "UNSATISFIED")
            else:
                self.assertEqual(check["status"], "SATISFIED")
                self.assertEqual(observed, [{k for k, v in s["state"].items() if v is True}
                                            for s in check["witness"][1:]])

    def test_refinement(self):
        for model, version, code in (("overwrite", "v1", 0), ("overwrite", "v2", 1),
                                     ("reject", "v2", 0), ("rows", "v2", 0)):
            out = self.cli("refine", *PLUGIN, model + ".toml", "../membership/" + version + ".dsl",
                           "map.txt", code=code)
            self.assertIn("REFINEMENT VIOLATION: Step(add_b)" if code else "REFINES", out)

    def test_membership(self):
        # One representative history per reachable state, then try every action.
        actions = ["join_a", "join_b", "add_b"]
        observations = {"none": (False, False), "row_a": (True, False),
                        "row_b": (False, True), "two_rows": (True, True)}
        for model in ("overwrite", "reject", "rows"):
            paths = ["", "join_a", "join_b"]
            if model == "rows":
                paths.append("join_a -> add_b")
            options = []
            for path in paths:
                for action in actions:
                    options.extend(["--capability", path + " -> " + action if path else action])
            manual = self.cli("capability", "--domain", "state_machine", "--json", *options,
                              "../membership/" + model + ".dsl", code=1)
            actual = self.cli("capability", *PLUGIN, "--json", *options, model + ".toml", code=1)
            expected = json.loads(manual)["checks"]
            checks = json.loads(actual)["checks"]
            self.assertEqual(len(checks), len(paths) * len(actions))
            for a, b in zip(expected, checks, strict=True):
                self.assertEqual((a["spec"], a["status"]), (b["spec"], b["status"]))
                if a["status"] == "SATISFIED":
                    self.assertEqual([observations[w["state"]["state"]] for w in a["witness"]],
                                     [(w["state"]["member_U_A"], w["state"]["member_U_B"])
                                      for w in b["witness"]])
            result = self.cli("capability", *PLUGIN, "--json", "--must-enable",
                              "add_b when member_U_A and not member_U_B", model + ".toml",
                              code=int(model == "reject"))
            self.assertEqual(json.loads(result)["status"],
                             "UNSATISFIED" if model == "reject" else "SATISFIED")

    def test_tenant_requirements(self):
        # Keep the obligations independent of the candidate's domains and keys.
        source = (HERE / "tenants.toml").read_text()
        required = [f"(grant_{t}_{u}_reader or grant_{t}_{u}_admin) -> member_{t}_{u}"
                    for t in "ABCD" for u in "UV"]
        self.assertCountEqual(tomllib.loads(source)["invariants"], required)
        with tempfile.TemporaryDirectory() as tmp:
            reduced = Path(tmp) / "reduced.toml"
            reduced.write_text("invariants = " + json.dumps(required[:1]) + "\n[domain]" +
                               source.split("[domain]", 1)[1])
            report = json.loads(self.cli("diff", *PLUGIN, "--json", "--depth", "32",
                                         "--max-states", "70000", "tenants.toml", reduced))
            self.assertEqual(report["status"], "MATCH")
            self.assertTrue(report["bounds"]["complete"])
            self.assertEqual(report["changes"], ["requirements"])
            self.assertEqual(len(report["affected_properties"]), 7)

    def test_revoke_regression(self):
        source = (HERE / "tenants.toml").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            changed = Path(tmp) / "blocked.toml"
            changed.write_text(source.replace("[action.revoke]",
                                              '[action.revoke]\nwhen = "not member_C_U"'))
            diff = json.loads(self.cli("diff", *PLUGIN, "--json", "--depth", "4",
                                       "tenants.toml", changed, code=1))
            self.assertEqual(diff["status"], "REMOVED")
            self.assertEqual(diff["step"], 3)
            self.assertTrue(diff["old_trace"][-1]["action"].startswith("revoke_C_U_"))
            report = json.loads(self.cli("capability", *PLUGIN, "--json", "--must-enable",
                                         "revoke_C_U_admin when grant_C_U_admin", changed, code=1))
            check = report["checks"][0]
            self.assertEqual(check["status"], "UNSATISFIED")
            self.assertEqual([step["action"] for step in check["counterexample"][1:]],
                             ["join_C_U", "assign_C_U_admin"])

    def test_tenants(self):
        report = self.cli("check", *PLUGIN, "--json", "tenants.toml")
        self.assertEqual(json.loads(report)["results"][0]["status"], "VERIFIED")
        obligations = []
        for tenant in "ABCD":
            for user in "UV":
                pair = f"{tenant}_{user}"
                free = f"member_{pair} and not grant_{pair}_admin and not grant_{pair}_reader"
                obligations.extend(["--must-enable", f"join_{pair} when not member_{pair}",
                                    "--must-enable", f"leave_{pair} when {free}"])
                for role in ("admin", "reader"):
                    obligations.extend(["--must-enable", f"assign_{pair}_{role} when {free}",
                                        "--must-enable", f"revoke_{pair}_{role} when grant_{pair}_{role}"])
        result = json.loads(self.cli("capability", *PLUGIN, "--json", "--max-states", "70000",
                            *obligations,
                            "--req", "../scenarios/tenant.req", "tenants.toml"))
        self.assertEqual([c["status"] for c in result["checks"] if c["kind"] == "must_enable"],
                         ["SATISFIED"] * 48)
        self.assertTrue(result["complete"])
        self.assertEqual(result["explored_states"], 4**8)
        steps = next(c for c in result["checks"] if c["name"] == "promotion")["witness"]
        expected = {k for k, v in steps[0]["state"].items() if v is True}
        self.assertEqual(expected, {"org_A", "org_B", "org_C", "org_D", "account_U", "account_V"})
        for step, (remove, add) in zip(steps[1:], [
            (None, "member_A_U"), (None, "grant_A_U_reader"),
            ("grant_A_U_reader", "grant_A_U_admin"), (None, "member_B_U"),
            (None, "grant_B_U_admin"), ("grant_A_U_admin", None), ("member_A_U", None)
        ], strict=True):
            if remove:
                expected.remove(remove)
            if add:
                expected.add(add)
            self.assertEqual({k for k, v in step["state"].items() if v is True}, expected)
        blocked = self.cli("capability", *PLUGIN, "--json",
                           "--capability", "join_A_U -> assign_A_U_admin -> leave_A_U",
                           "--capability", "join_A_U -> assign_A_U_reader -> assign_A_U_admin",
                           "tenants.toml", code=1)
        self.assertEqual([c["status"] for c in json.loads(blocked)["checks"]], ["UNSATISFIED"] * 2)

    def test_global_role_limit_blocks_second_tenant(self):
        source = (HERE / "tenants.toml").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "legacy.toml"
            legacy.write_text(source.replace('unique = [["tenant","user"]]', 'unique = [["user"]]'))
            path = "join_A_U -> assign_A_U_admin -> join_B_U -> assign_B_U_reader"
            for model, code in [(legacy, 1), ("tenants.toml", 0)]:
                out = self.cli("capability", *PLUGIN, "--json", "--capability", path, model, code=code)
                result = json.loads(out)
                self.assertEqual(result["status"], "UNSATISFIED" if code else "SATISFIED")
                if not code:
                    final = result["checks"][0]["witness"][-1]["state"]
                    self.assertTrue(final["grant_A_U_admin"] and final["grant_B_U_reader"])

    def test_lost_scope(self):
        source = (HERE / "tenants.toml").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            weak = Path(tmp) / "weak.toml"
            weak.write_text(source.replace('references = ["member"]', 'references = ["org","account"]'))
            out = self.cli("check", *PLUGIN, "--json", weak, code=1)
            result = json.loads(out)["results"][0]
            self.assertEqual(result["status"], "VIOLATION")
            changes = result["translator_trace"]["changes"]
            self.assertEqual(len(changes), 1)
            self.assertEqual(len(changes[0]), 1)
            self.assertTrue(next(iter(changes[0])).startswith("grant_"))
            self.assertTrue(next(iter(changes[0].values())))

    def test_invalid_designs(self):
        source = (HERE / "tenants.toml").read_text()
        for field in ('initial = [["A","U","admin"]]', 'unknown = true',
                      'initial = [["A","U","admin"],["A","U","reader"]]'):
            with self.assertRaises(ValueError):
                compile_source(source.replace("[table.grant]", "[table.grant]\n" + field))


if __name__ == "__main__":
    unittest.main()
