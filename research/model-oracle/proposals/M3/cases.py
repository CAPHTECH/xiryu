import re

from lockstep import C, S, V

CASES = [
    # Zero, absent and negative positions in list slicing and searching.
    C("c01", {"xs": [1, 2, 3, 4]}, [
        S("take_right", V("xs"), 0),
        S("drop_right", V("xs"), 0),
        S("last_index_of", [2, 1, 2], 2, 0),
        S("sorted_last_index_of", [], 5),
        S("drop_right_while", V("xs"), lambda v, i: i >= 2),
        S("slice_", V("xs"), -1),
    ]),
    # Predicates on boundary values and on values of another kind.
    C("c02", {}, [
        S("in_range", -1, -3, 0),
        S("is_empty", {1}),
        S("is_json", None),
        S("is_match", {"a": 1}, {"b": None}),
        S("is_negative", "a"),
        S("is_nan", float("nan")),
    ]),
    # Ranges and index-aware iteration.
    C("c03", {}, [
        S("sample_size", [1, 2, 3], 0),
        S("find_last_index", [5, 6, 7], lambda v, i: i == 0),
        S("partition", [{"a": 5}, {"a": 0}, {"a": "x"}], "a"),
        S("range_", 5, 1, -2),
        S("range_", -3),
        S("range_right", 1, 8, 3),
    ]),
    # Conversions.
    C("c04", {}, [
        S("parse_int", "0x1F"),
        S("to_boolean", "yes", true_values=("y",)),
        S("to_boolean", "yes", true_values=("Yes",)),
        S("to_number", None),
        S("to_number", "1251", -2),
        S("to_integer", float("inf")),
    ]),
    # String matching at the ends of the text.
    C("c05", {}, [
        S("ends_with", "abc", "abc", 0),
        S("number_format", -123456.78, 1),
        S("split", "abc", None),
        S("unescape", "&amp;lt;"),
        S("replace_start", "xb", "a|b", "-", escape=False),
        S("replace_end", "abc", "a|b", "-", escape=False),
    ]),
    # Substrings without a match, short inputs.
    C("c06", {}, [
        S("lower_first", ""),
        S("series_phrase", ["a", "b"], serial=True),
        S("escape", "a`b"),
        S("substr_right", "abc", "x"),
        S("substr_right_end", "abc", "x"),
        S("substr_left_end", "abc", "x"),
    ]),
    # In-place list changes: the list itself is compared after every step.
    C("c07", {"a": [1, 2, 3, 4], "b": [1, 2, 3], "c": [1, 2, 3], "d": [1], "e": [1, 2, 3, 4], "f": [1, 2, 3, 4]}, [
        S("remove", V("a"), lambda v, i: i % 2 == 0),
        S("fill", V("b"), 9, 0, 0),
        S("splice", V("c"), 1, 0, 9),
        S("set_", V("d"), "[3]", 9),
        S("pull_at", V("e"), 1, 1),
        S("pull_at", V("f"), -1, -2),
    ]),
    # Nested objects: None values, aliasing with the source, empty containers, negative splice.
    C("c08", {"src": {"a": {"b": 1}}, "o": {"a": {"b": 1, "c": 2}}, "xs": [1, 2, 3, 4],
              "deep": {"a": 1, "b": {}, "c": [2, []]}}, [
        S("get", {"a": None}, "a", 5),
        S("merge", {}, V("src"), into="m"),
        S("set_", V("m"), "a.b", 99),
        S("omit", V("o"), "a.b"),
        S("splice", V("xs"), -1, 1, 9),
        S("map_values_deep", V("deep"), lambda v: str(v)),
    ]),
    # Created functions, URL joining, missing property.
    C("c09", {}, [
        S("over_args", lambda x, y: [x, y], lambda x: x * x, into="f"),
        S(V("f"), 5, 10),
        S("iterated", lambda x: x * 2, into="g"),
        S(V("g"), 4, 0),
        S("url", "/p?x=1", y=2),
        S("conforms_to", {}, {"b": lambda n: n > 1}),
    ]),
    # Zero bounds, falsy accumulators and results, customizer fallback, rounding.
    C("c10", {}, [
        S("clamp", 5, -3, 0),
        S("median", [{"v": 3}, {"v": 1}, {"v": 2}], "v"),
        S("transform", {"a": 1, "b": 2}, lambda acc, v, k: acc.update({k: v}) or 0, {}),
        S("truncate", "hi-diddly-ho there, neighborino", 24, separator=re.compile(",? +")),
        S("is_equal_with", [1, 2], [1, 2], lambda a, b: None),
        S("ceil", 1.1, 2),
    ]),
]
