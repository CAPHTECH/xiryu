import re

from lockstep import C, S, V


def all_args(*args):
    return args


def first_arg(*args):
    return args[0]


CASES = [
    # missing keys against empty or None expectations; paths into lists
    C("c01", {"p": {"a": [1, 2]}}, [
        S("is_match", {"a": 1}, {"b": None}),
        S("is_match", {"a": {}}, {"a": {"b": {}}}),
        S("pick", {"a": 1, "b": 2}, "a", "z"),
        S("unset", V("p"), "a.0"),
        S("rename_keys", {"a": 1, "b": 2}, {"a": "b", "b": "a"}),
        S("is_match", {"a": 1}, {"a": {}}),
    ]),
    # only the destination may be modified
    C("c02", {"d": {}, "m": {}, "s1": {"a": {"b": 1}}, "s2": {"a": {"c": 2}}, "o": {"a": {"b": 1, "c": 2}}}, [
        S("defaults_deep", V("d"), V("s1"), V("s2")),
        S("merge", V("m"), V("s1"), V("s2")),
        S("set_", V("m"), "a.b", 9),
        S("omit", V("o"), "a.b"),
        S("clone_with", {"a": 1, "b": 2}, lambda v, k: 0 if k == "a" else None),
        S("merge", V("m"), {"a": None}),
    ]),
    # zero counts, empty lists, default iteratee
    C("c03", {"xs": [1, 2, 3]}, [
        S("take_right", V("xs"), 0),
        S("drop_right", V("xs"), 0),
        S("sorted_last_index_of", [], 1),
        S("sample_size", V("xs"), 0),
        S("flatten_depth", [[1], [2, [3]]], 0),
        S("difference_by", [1, 2, 3], [2, 3]),
    ]),
    # positions: negative, zero, repeated
    C("c04", {"xs": [1, 2, 3, 4], "ds": [1, 2, 1], "ps": [1, 2, 3, 4], "zs": [1, 2]}, [
        S("slice_", V("xs"), -1),
        S("remove", V("ds"), lambda v, i: i == 2),
        S("last_index_of", [2, 1, 2], 2, 0),
        S("fill", V("xs"), 0, 0, 0),
        S("splice", V("zs"), 1, 0, "x"),
        S("pull_at", V("ps"), 1, 1),
    ]),
    # regular expressions, entities
    C("c05", {}, [
        S("replace_end", "abab", "a|b", "X", escape=False),
        S("reg_exp_js_match", "abcabc", "/(b)c/g"),
        S("truncate", "aaa bbb ccc ddd", 12, separator=re.compile(" ")),
        S("unescape", "&amp;lt;"),
        S("escape", "it's `x`"),
        S("ends_with", "abc", "c", 0),
    ]),
    # matches at the edge, no match, empty input
    C("c06", {}, [
        S("substr_left", "abc", "a"),
        S("substr_right_end", "abc", "x"),
        S("lower_first", ""),
        S("series_phrase", []),
        S("unquote", "##abc##", "##"),
        S("url", "http://a.b/p?x=", y="1"),
    ]),
    # numbers
    C("c07", {}, [
        S("is_nan", float("nan")),
        S("clamp", 3, -5, 0),
        S("in_range", -1, -5, 0),
        S("transpose", [[1, 2, 3], [4, 5, 6]]),
        S("to_number", "1234.5", -2),
        S("ceil", 1.1, 2),
    ]),
    # conversions
    C("c08", {}, [
        S("to_boolean", "yes", ("YES",), ("NO",)),
        S("to_integer", "9007199254740993"),
        S("to_integer", float("inf")),
        S("parse_int", "0x1F"),
        S("is_json", 5),
        S("parse_int", 10),
    ]),
    # index and order seen by callbacks
    C("c09", {"ws": ["a", "b", "c"]}, [
        S("reduce_right", V("ws"), lambda acc, x, i: acc + [(i, x)], []),
        S("find_last", V("ws"), lambda v, i: i == 0),
        S("some", {"a": 0, "b": None}),
        S("for_each_right", V("ws"), lambda v, i, obj: obj.__setitem__(i, (i, v))),
        S("reduce_", [1, 2, 3], lambda total, x, i: total + x * i),
        S("order_by", [{"a": 1, "b": 2}, {"a": 1, "b": 1}, {"a": 2, "b": 1}], ["a", "b"], [False]),
    ]),
    # stepped ranges and wrapped functions at their limits
    C("c10", {}, [
        S("range_right", 0, 5, 3),
        S("ary", all_args, 0, into="none"),
        S(V("none"), 1, 2),
        S("once", first_arg, into="one"),
        S(V("one"), None),
        S(V("one"), 6),
    ]),
]
