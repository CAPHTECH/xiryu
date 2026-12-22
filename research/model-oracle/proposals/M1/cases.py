from lockstep import C, S, V

CASES = [
    # merging must not touch or share the sources; derived objects must not touch the original
    C("c01", {"base": {}, "s1": {"a": {"x": 1}}, "s2": {"a": {"y": [2]}}}, [
        S("merge", V("base"), V("s1"), V("s2")),
        S("set_", V("base"), "a.y[0]", 9),
        S("merge_with", V("base"), {"a": {"z": 3}}, lambda old, new: None),
        S("omit", V("base"), "a.x"),
        S("rename_keys", {"a": 1, "b": 2}, {"a": "b", "b": "a"}),
        S("apply_catch", 2, lambda x: x / 0, [ZeroDivisionError], None),
    ]),
    # nested defaults from several sources, list padding, paths through None
    C("c02", {"cfg": {}, "d1": {"a": {"x": 1}}, "d2": {"a": {"x": 5, "y": 2}}, "box": {"list": []}}, [
        S("transform", [7, 8], lambda acc, value, key: acc.update({key: value}), {}),
        S("set_", V("box"), "list[2].k", 5),
        S("unset", V("box"), "list[0]"),
        S("get", V("box"), "list[0].k", "none"),
        S("get", {"a": None}, "a", "none"),
        S("defaults_deep", V("cfg"), V("d1"), V("d2")),
    ]),
    # text building and anchored regex replacement
    C("c03", {}, [
        S("replace", "AaAa", "a", "x", ignore_case=True, count=3),
        S("camel_case", ""),
        S("number_format", -123456.789, 2),
        S("slugify", "It's d\u00e9j\u00e0 vu!"),
        S("url", "http://a.com/", "/b/", "c", q=[1, 2]),
        S("replace_start", "xb", "a|b", "-", escape=False),
    ]),
    # text taken apart again
    C("c04", {}, [
        S("escape", "a`b"),
        S("ends_with", "abcdef", "abc", 3),
        S("chop_right", "abcdefgh", 3),
        S("unquote", "##a##", "##"),
        S("unescape", "&amp;lt;"),
        S("replace_end", "ab\n", "b", "X"),
    ]),
    # numbers at zero, in other notations and where binary fractions are inexact
    C("c05", {}, [
        S("clamp", 5, -5, 0),
        S("divide", 0, 5),
        S("median", [{"n": 9}, {"n": 1}, {"n": 4}], "n"),
        S("parse_int", "0x1f"),
        S("to_number", 1234.5, -2),
        S("ceil", 1.1, 2),
    ]),
    # wrappers with zero arguments and with a None result
    C("c06", {}, [
        S("default_to_any", None, 0, 5),
        S("ary", lambda *args: args, 0, into="none"),
        S(V("none"), 1, 2),
        S("once", lambda x: None if x == 1 else x, into="first"),
        S(V("first"), 1),
        S(V("first"), 2),
    ]),
    # positions given to predicates, and edits of the same list
    C("c07", {"xs": [10, 20, 30, 40, 50]}, [
        S("drop_right_while", V("xs"), lambda value, index: index >= 2),
        S("find_last_index", V("xs"), lambda value, index: index < 2),
        S("remove", V("xs"), lambda value, index: index % 2 == 0),
        S("drop_right", V("xs"), 0),
        S("splice", V("xs"), 1, 0, "new"),
        S("sorted_last_index_of", [], 1),
    ]),
    # zero and negative bounds, incomplete sort orders
    C("c08", {"rows": [{"a": 1, "b": 2}, {"a": 2, "b": 2}, {"a": 2, "b": 1}, {"a": 1, "b": 1}]}, [
        S("take_right", [1, 2, 3], 0),
        S("includes", [1, 2, 3], 1, -2),
        S("in_range", -3, -5, 0),
        S("range_right", 0, 8, 3),
        S("range_", -3),
        S("order_by", V("rows"), ["a", "b"], [False]),
    ]),
    # a partly applied function used twice; case-insensitive words; a separator special in regexes
    C("c09", {}, [
        S("curry", lambda a, b, c: (a, b, c), into="f"),
        S(V("f"), 1, into="g"),
        S(V("g"), 2, 3),
        S(V("g"), 4, 5),
        S("to_boolean", "yes", ("YES",), ("NO",)),
        S("truncate", "a.b-c-d-e-f", 9, separator="."),
    ]),
    # lists with repeats, None, nothing, and first/last positions
    C("c10", {}, [
        S("duplicates", [1, 1, 1, 2]),
        S("intersection", [1, 2], []),
        S("interleave", [None, 1, 2], [3]),
        S("last_index_of", [1, 2, 1], 1, from_index=0),
        S("is_match", {}, {"a": None}),
        S("slice_", [1, 2, 3, 4], -1),
    ]),
]
