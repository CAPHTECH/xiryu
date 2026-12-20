"""Review application source against a declarative DSFL without importing the target."""
import argparse
import json
from pathlib import Path
import re
import sys
import tomllib

import dsfl_plan as plans

LANGUAGES = {".py": "python", ".ts": "typescript", ".tsx": "tsx", ".rs": "rust",
             ".go": "go", ".kt": "kotlin", ".swift": "swift"}


def parse(path, language):
    text = plans.runner._read_input(path)
    if language == "python":
        from source_review.python import parse as parse_python
        return parse_python(text)
    from source_review.trees import parse as parse_tree
    return parse_tree(text, language)


def inspect(args):
    language = args.language or LANGUAGES.get(args.source.suffix.lower())
    if not language:
        raise ValueError("unknown source extension, specify --language")
    source = parse(args.source, language)
    driver = parse(args.driver, LANGUAGES.get(args.driver.suffix.lower(), language)) if args.driver else source
    base, source_name = plans.runner.include_base(args.spec)
    spec, _, naming, roles, _ = plans.cf.load_declarative_conformance_spec(
        plans.runner._read_input(args.spec), args.domain, base_dir=base, source_name=source_name)
    obs_text = plans.runner._read_input(args.obs)
    obs = plans.cf.tr.load_obs(obs_text, spec, str(args.obs), naming=naming)
    mapping = tomllib.loads(obs_text.lstrip("\ufeff")).get("map", {})
    model = plans.cf._Model(spec, obs, roles, naming)
    hidden = {model.pub(k) for k in obs.hidden}
    variables = {model.pub(k) for k in model.names}
    available = source.operations
    def include(symbol):
        method = symbol.split(".")[-1]
        hook = symbol if language == "python" else method.lower()
        return not method.startswith("_") and hook not in ("step", "reset", "snapshot")

    selected = args.operation or [s for s in available if include(s)]
    if not selected:
        raise ValueError("no public operations found, select a function with --operation")
    results = []
    for selector in selected:
        symbol, sep, alias = selector.partition("=")
        if symbol not in available:
            raise ValueError(f"unknown {language.title()} operation {symbol}")
        fn = available[symbol]
        action = alias if sep else fn.name
        if sep and action not in model.to_internal:
            raise ValueError(f"unknown DSFL action {action}")
        internal = model.to_internal.get(action)
        writes = {model.pub(k) for k in model.writes[internal]} if internal else set()
        item = dict(symbol=symbol, line=fn.line, action=action, signals=[])
        if internal is None:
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
                elif field not in variables:
                    candidate["review"] = "declare_state"
                elif field in hidden:
                    candidate["review"] = "observe_hidden"
                elif field not in writes:
                    candidate["review"] = "check_effect"
                else:
                    candidate["review"] = "check_semantics"
                if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", field):
                    if field not in variables:
                        candidate["boolean_example"] = "flags " + field
                    if field not in variables or field in hidden:
                        candidate["mapping_example"] = {field: "$." + field}
                signal["candidates"].append(candidate)
            item["signals"].append(signal)
        results.append(item)
    return dict(schema="xiryu-source-review/v1", language=language, source=args.source.name,
                driver=(args.driver or args.source).name,
                operations=results, scope="Static hints only. Check API intent, driver, types and effects independently.")


def source_options(p):
    p.add_argument("--domain", required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--language", choices=sorted(LANGUAGES.values()), help="override source extension")
    p.add_argument("--driver", type=Path, help="separate step and snapshot functions")
    p.add_argument("--operation", action="append", help="function or Class.method, optionally =existing_action")
    p.add_argument("spec", type=Path)
    p.add_argument("obs", type=Path)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    source_options(p)
    try:
        report = inspect(p.parse_args())
    except (OSError, ValueError, SyntaxError, plans.runner.XiryuError) as exc:
        print(f"dsfl_source: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 3 if any("missing_action" in op or op["signals"] for op in report["operations"]) else 0


if __name__ == "__main__":
    sys.exit(main())
