"""Review source statically. Only --probe-python executes a trusted driver."""
import argparse
import json
from pathlib import Path
import re
import sys
import tomllib

import native

LANGUAGES = {".py": "python", ".ts": "typescript", ".tsx": "tsx", ".rs": "rust",
             ".go": "go", ".kt": "kotlin", ".swift": "swift"}


def parse(path, language):
    text = native.read(path)
    if language == "python":
        from source_review.python import parse as parse_python
        return parse_python(text)
    from source_review.trees import parse as parse_tree
    return parse_tree(text, language)


def inspect(args):
    language = args.language or LANGUAGES.get(args.source.suffix.lower())
    structural = getattr(args, "structure", False)
    if not language:
        raise ValueError("unknown source extension, specify --language")
    source = parse(args.source, language)
    driver = parse(args.driver, LANGUAGES.get(args.driver.suffix.lower(), language)) if args.driver else source
    spec_text, obs_text = native.read(args.spec), native.read(args.obs)
    model = native.Model(args)
    mapping = tomllib.loads(obs_text.lstrip("\ufeff")).get("map", {})
    available = source.operations
    def include(symbol):
        method = symbol.split(".")[-1]
        if structural and language == "python" and method in ("__setitem__", "__getitem__", "__delitem__"):
            return True
        hook = symbol if language == "python" else method.lower()
        return not method.startswith("_") and hook not in ("step", "reset", "snapshot")

    selected = args.operation or [s for s in available if include(s)]
    if getattr(args, "explain_survivors", False):
        selected = list(selected)
        selected_names = {s.partition("=")[0] for s in selected}
        selected.extend(s for s in available if s.split(".")[-1] == args.function and s not in selected_names)
    if not selected:
        raise ValueError("no public operations found, select a function with --operation")
    results = []
    for selector in selected:
        symbol, sep, alias = selector.partition("=")
        if symbol not in available:
            raise ValueError(f"unknown {language.title()} operation {symbol}")
        fn = available[symbol]
        action = alias if sep else fn.name
        if sep and action not in model.roles:
            raise ValueError(f"unknown DSFL action {action}")
        writes = model.writes.get(action, set())
        item = dict(symbol=symbol, line=fn.line, action=action, signals=[])
        if action not in model.roles:
            item["missing_action"] = dict(name=action, review=["driver dispatch", "guard", "effect"])
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", action):
                item["missing_action"]["capability_example"] = f"capability review_{action}: {action}"
        groups = {}
        for kind, target, line in fn.signals:
            groups.setdefault((kind, target), []).append(line)
        for (kind, target), lines in groups.items():
            sources = driver.assignments.get(symbol, set()) if kind == "return" else {target}
            keys = sorted({k for ref in sources for k in driver.fields.get((fn.owner, ref), ())})
            signal = dict(kind=kind, lines=lines, target=target, candidates=[])
            for key in keys or [None]:
                suffix = "result" if kind == "return" else target.replace(".", "_")
                field = key or (fn.name + "_" + suffix)
                mapped = [k for k, path in mapping.items() if key and path == "$." + key]
                if len(mapped) == 1:
                    field = mapped[0]
                candidate = dict(field=field, snapshot_key=key)
                if not key:
                    candidate["review"] = "instrument_driver"
                elif field not in model.variables:
                    candidate["review"] = "declare_state"
                elif field in model.hidden:
                    candidate["review"] = "observe_hidden"
                elif field not in writes:
                    candidate["review"] = "check_effect"
                else:
                    candidate["review"] = "check_semantics"
                if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", field):
                    if field not in model.variables:
                        candidate["boolean_example"] = "flags " + field
                    if field not in model.variables or field in model.hidden:
                        candidate["mapping_example"] = {field: "$." + field}
                signal["candidates"].append(candidate)
            item["signals"].append(signal)
        results.append(item)
    report = dict(schema="xiryu-source-review/v1", language=language, source=args.source.name,
                driver=(args.driver or args.source).name,
                operations=results, scope="Static hints only. Check API intent, driver, types and effects independently.")
    if structural:
        from source_review import structure
        report["structure"] = structure.audit(args)
        if language == "python":
            symbols = structure.python_inputs(args, results)
        if args.probe_python:
            if language != "python" or not args.driver or args.driver.suffix != ".py":
                raise ValueError("--probe-python requires Python source and --driver FILE.py")
            report["probe"] = structure.run(args, model, report["structure"], symbols, results)
            report["scope"] = "Sampled Python calls and state differences only. Review intent and replay the plan."
            if args.propose:
                from source_review.feedback import review
                report["proposals"] = review(args, report, model, spec_text, obs_text)
    return report


def api_review(args):
    """Compare all Python candidates with the native action list and optional probe."""
    from source_review import api_coverage, structure

    if (args.language or LANGUAGES.get(args.source.suffix.lower())) != "python":
        raise ValueError("--api-coverage requires Python source")
    if args.propose:
        raise ValueError("--api-coverage cannot be combined with --propose")
    if args.probe_python and (not args.driver or args.driver.suffix != ".py"):
        raise ValueError("--probe-python requires --driver FILE.py")
    same_driver = args.driver is not None and args.driver.resolve() == args.source.resolve()
    symbols = api_coverage.inventory(native.read(args.source), driver=same_driver,
                                     include_inherited=args.include_inherited)
    model = native.Model(args)
    bindings = api_coverage.bind(symbols, model.roles, args.operation)
    report = dict(schema="xiryu-api-coverage/v1", source=args.source.name,
                  scope="Python definitions and sampled step calls only. "
                        "Neither action names nor calls verify behavior.")
    if args.structure:
        report["structure"] = structure.audit(args)
    traces = None
    if args.probe_python:
        by_line = {line: name for name, lines in symbols.items() for line in lines or ()}
        probe = structure.run(args, model, report["structure"], by_line, [])
        report["probe"] = probe
        traces = probe["traces"]
    report.update(api_coverage.summarize(symbols, bindings, traces))
    if report["counts"]["OBSERVED"] != len(symbols):
        report["result"] = "COVERAGE_INSUFFICIENT"
    elif report.get("structure", {}).get("result") == "FAIL" or any(
            report["probe"][k] for k in ("differences", "rejected", "no_path")):
        report["result"] = "REVIEW_REQUIRED"
    else:
        report["result"] = "CALLS_OBSERVED"
    if args.suggest_tests:
        report["test_candidates"] = test_candidates(
            report, model, args.domain, args.suggest_sequences, args.select_checks, args.compare_list)
    return report


def test_candidates(report, model, domain, include_sequences=False, select_checks=False,
                    compare_list=False):
    """Reuse probe inputs if present. Generating suggestions never starts a driver."""
    from source_review import api_candidates, structure

    operations = report["operations"]
    paths, note = [], None
    if "probe" in report:
        paths = [[step["action"] for step in case["steps"]]
                 for case in report["probe"]["plan"]["cases"]]
    elif any(op["action"] is not None for op in operations):
        try:
            paths, _, _ = structure.paths_for(model, {"repeatable": [], "commuting": []})
        except structure.ProbeLimit as exc:
            note = str(exc)
    result = api_candidates.suggest(operations, paths, domain, model.inputs)
    if not note and any(i["action"] and not i["case_id"] for i in result["items"]):
        note = "No enabled path found for the bound operations without a case."
    result["plan_note"] = note
    if include_sequences:
        result["sequences"] = api_candidates.sequences(operations)
    if select_checks:
        result["selection"] = api_candidates.select_checks(operations)
    if compare_list:
        result["list_comparisons"] = api_candidates.list_comparisons(operations)
        result["list_reinitializations"] = api_candidates.list_reinitializations(result["list_comparisons"])
        result["list_result_types"] = api_candidates.list_result_types(operations)
        result["list_item_edits"] = api_candidates.list_item_edits(operations)
        result["list_shallow_copies"] = api_candidates.list_shallow_copies(operations)
    return result


def source_options(p):
    p.add_argument("--domain", required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--language", choices=sorted(LANGUAGES.values()), help="override source extension")
    p.add_argument("--driver", type=Path, help="separate step and snapshot functions")
    p.add_argument("--operation", action="append", help="function or Class.method, optionally =existing_action")
    p.add_argument("spec", type=Path)
    p.add_argument("obs", type=Path)


def main():
    if any(arg.split("=")[0] == "--read-review" for arg in sys.argv[1:]):
        from source_review.context import read
        return read(sys.argv[1:])
    p = argparse.ArgumentParser(description=__doc__, epilog="For saved evidence use test source --read-review DIR --help")
    source_options(p)
    p.add_argument("--api-coverage", action="store_true",
                   help="compare public Python candidates with actions and sampled calls; "
                        "--operation SYMBOL=ACTION binds without filtering")
    p.add_argument("--include-inherited", action="store_true",
                   help="include inherited Python method candidates in --api-coverage")
    p.add_argument("--compare-list", action="store_true",
                   help="suggest comparisons with list (implies --include-inherited and "
                        "--suggest-tests, requires --api-coverage)")
    p.add_argument("--suggest-tests", action="store_true",
                   help="add review-only test candidates and reachable replay cases to --api-coverage")
    # Previously unambiguous argparse prefixes of --suggest-tests.
    p.add_argument("--su", "--sug", "--sugg", "--sugge", "--sugges", "--suggest", "--suggest-",
                   dest="suggest_tests", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--suggest-sequences", action="store_true",
                   help="include review-only Python operation sequences (implies --suggest-tests, requires --api-coverage)")
    p.add_argument("--select-checks", action="store_true",
                   help="select or defer review-only Python checks by class methods "
                        "(implies --suggest-tests, requires --api-coverage)")
    p.add_argument("--structure", action="store_true", help="also run the native strict structure audit")
    p.add_argument("--probe-python", metavar="PYTHON", help="execute a trusted Python driver twice with --structure")
    p.add_argument("--watch-sequence", metavar="GLOBAL", help="also compare a JSON sequence in the driver")
    p.add_argument("--propose", type=Path, metavar="DIR", help="generate and replay protocol candidates in a new directory")
    p.add_argument("--req", type=Path, help="preserve existing requirements in --propose candidates")
    p.add_argument("--candidate", type=Path, help="evaluate a separate protocol model, observations and optional additional requirements")
    p.add_argument("--candidate-driver", type=Path, help="explicitly run a trusted Python driver with --candidate")
    p.add_argument("--unit", type=Path, help="trusted project-relative unit reporter for --project")
    p.add_argument("--unit-gaps", action="store_true", help="compare in-process unit and Plan calls on fresh samples")
    p.add_argument("--explain-survivors", action="store_true",
                   help="trace surviving Python edits separately, including short source excerpts in the review")
    p.add_argument("--verify-target", action="store_true", help="require isolated Python module execution")
    p.add_argument("--max-rounds", type=int, help="review budget for candidate history")
    p.add_argument("--previous", type=Path, help="extend the review history of a previous --candidate run")
    p.add_argument("--project", type=Path, help="copy a trusted Python project for unit sampling or mutation comparisons")
    p.add_argument("--function", help="single Python function to mutate in --source")
    args = p.parse_args()
    if args.compare_list:
        if not args.api_coverage:
            p.error("--compare-list requires --api-coverage")
        args.include_inherited = args.suggest_tests = True
    if args.include_inherited and not args.api_coverage:
        p.error("--include-inherited requires --api-coverage")
    if args.select_checks:
        if not args.api_coverage:
            p.error("--select-checks requires --api-coverage")
        args.suggest_tests = True
    if args.suggest_sequences:
        if not args.api_coverage:
            p.error("--suggest-sequences requires --api-coverage")
        args.suggest_tests = True
    if args.suggest_tests and not args.api_coverage:
        p.error("--suggest-tests requires --api-coverage")
    if args.probe_python and not args.structure or args.watch_sequence and not args.probe_python:
        p.error("--probe-python requires --structure, --watch-sequence requires --probe-python")
    if args.propose and (not args.probe_python or args.domain != "protocol") or args.req and not args.propose:
        p.error("--req requires --propose, which requires --domain protocol and --probe-python")
    if args.unit_gaps and not (args.unit and args.project):
        p.error("--unit-gaps requires --project and --unit")
    if args.unit_gaps and not args.function and (args.explain_survivors or args.verify_target):
        p.error("mutation controls require --function")
    if args.explain_survivors and not args.project:
        p.error("--explain-survivors requires --project")
    if args.verify_target and not args.project:
        p.error("--verify-target requires --project")
    if args.max_rounds is not None and (not args.candidate or args.max_rounds < 1):
        p.error("--max-rounds requires --candidate and a positive budget")
    if args.unit and not args.project:
        p.error("--unit requires --project")
    if args.candidate_driver and (not args.candidate or args.candidate_driver.suffix != ".py"):
        p.error("--candidate-driver requires --candidate and a Python file")
    if args.previous and not args.candidate:
        p.error("--previous requires --candidate")
    if args.project and args.source.suffix != ".py":
        p.error("--project requires --source FILE.py")
    if bool(args.function or args.unit_gaps) != bool(args.project) or ((args.project or args.candidate) and not args.req):
        p.error("--candidate and --project/--function require --propose and --req")
    if args.previous and args.max_rounds:
        try:
            history = json.loads((args.previous/"report.json").read_bytes())["history"]
            if len(history) >= args.max_rounds:
                p.error("review budget already exhausted")
        except (OSError, ValueError, TypeError, KeyError):
            p.error("invalid previous review")
    try:
        report = api_review(args) if args.api_coverage else inspect(args)
    except (OSError, ValueError, SyntaxError) as exc:
        print(f"dsfl_source: {exc}", file=sys.stderr)
        return 2
    if args.propose:
        print((args.propose/"review.md").read_text(encoding="utf-8"), end="")
        return 3
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.api_coverage:
        return 0 if report["result"] == "CALLS_OBSERVED" else 3
    if report.get("structure", {}).get("result") == "FAIL":
        return 3
    if any(report.get("probe", {}).get(k) for k in ("differences", "rejected", "no_path")):
        return 3
    return 3 if any("missing_action" in op or op["signals"] or op.get("review_inputs") or op.get("boundary_sites")
                    or op.get("dispatch", "observed") != "observed" for op in report["operations"]) else 0


if __name__ == "__main__":
    sys.exit(main())
