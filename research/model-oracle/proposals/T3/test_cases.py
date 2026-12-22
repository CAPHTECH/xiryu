from collections import defaultdict
from decimal import Decimal

import pydash


def test_c01():
    """Directed rounding must not move a number that already has the requested precision."""
    assert pydash.floor(0.29, 2) == 0.29
    assert pydash.ceil(1.1, 2) == 1.1
    assert pydash.floor(-1.25, 1) == -1.3
    assert pydash.ceil(-1.25, 1) == -1.2
    assert pydash.round_(1234, -2) == 1200
    assert pydash.to_number("1234.5", -2) == 1200.0


def test_c02():
    """Conversions fall back as documented for unconvertible or unrecognised input."""
    assert pydash.to_integer(float("inf")) == 0
    assert pydash.to_integer(float("nan")) == 0
    assert pydash.to_boolean("10") is None
    assert pydash.to_boolean("yes", true_values=("YES",)) is True
    assert pydash.parse_int("0x1F") == 31
    assert pydash.parse_int("12", 2) is None


def test_c03():
    """Number predicates at their boundary values."""
    assert pydash.is_nan(float("nan")) is True
    assert pydash.is_even(0) is True
    assert pydash.is_odd(-3) is True
    assert pydash.is_number(Decimal("1.5")) is True
    assert pydash.is_json("nope") is False
    assert pydash.is_json(None) is False


def test_c04():
    """Zero, negative and past-the-end positions in slicing and searching."""
    assert pydash.slice_([1, 2, 3, 4], -1) == [4]
    assert pydash.drop_right([1, 2, 3], 0) == [1, 2, 3]
    assert pydash.take_right([1, 2, 3], 0) == []
    assert pydash.last_index_of([1, 2, 3, 1], 1, from_index=0) == 0
    assert pydash.fill([1, 2, 3], 0, 0, 0) == [1, 2, 3]
    assert pydash.sorted_index_of([1, 2], 3) == -1


def test_c05():
    """The index given to a callback is the element's index in the original list."""
    assert pydash.drop_right_while([1, 2, 3, 4], lambda v, i: i >= 2) == [1, 2]
    assert pydash.take_right_while([1, 2, 3, 4], lambda v, i: i >= 2) == [3, 4]

    seen = []
    pydash.for_each_right(["a", "b", "c"], lambda v, i: seen.append((i, v)))
    assert seen == [(2, "c"), (1, "b"), (0, "a")]

    assert pydash.find_last_index([5, 5, 5], lambda v, i: i == 0) == 0
    # 5, then +1*1, then +1*0
    assert pydash.reduce_right([1, 1, 5], lambda acc, v, i: acc + v * i) == 6
    # 5, then +1*1, then +1*2
    assert pydash.reduce_([5, 1, 1], lambda acc, v, i: acc + v * i) == 8


def test_c06():
    """Anchored replacement applies to the whole pattern; HTML escaping is reversible."""
    assert pydash.replace_start("foobar", "x|bar", "-", escape=False) == "foobar"
    assert pydash.replace_end("foobar", "foo|x", "-", escape=False) == "foobar"
    assert pydash.replace_end("abc\n", "c", "X") == "abc\n"
    assert pydash.escape("`") == "&#96;"
    assert pydash.unescape("&amp;lt;") == "&lt;"


def test_c07():
    """Text shortening and number formatting."""
    assert len(pydash.truncate("hello world", 2)) <= len("...")
    assert pydash.number_format(-123456) == "-123,456"
    assert pydash.number_format(-1234.56, 1) == "-1,234.6"
    assert (
        pydash.truncate("hi-diddly-ho there, neighborino", 24, separator=" ")
        == "hi-diddly-ho there,..."
    )
    assert pydash.prune("Hello, cruel world", 15) == "Hello, cruel..."
    assert pydash.series_phrase(["a", "b"], serial=True) == "a and b"


def test_c08():
    """Nested writes when the existing value has another shape or is missing."""
    assert pydash.set_({"a": None}, "a.b", 1) == {"a": {"b": 1}}
    assert pydash.merge({"a": {"b": 1}}, {"a": [1]}) == {"a": [1]}
    assert pydash.defaults_deep({"a": 1}, {"a": {"b": 2}, "c": 3}) == {"a": 1, "c": 3}

    obj = {"a": {}}
    assert pydash.unset(obj, "a.b.c") is False
    assert obj == {"a": {}}

    source = {"a": {"b": 1, "c": 2}}
    assert pydash.omit(source, "a.b", "x.y") == {"a": {"c": 2}}
    assert source == {"a": {"b": 1, "c": 2}}


def test_c09():
    """A missing property is different from a property holding None."""
    assert pydash.conforms_to({"a": 1}, {"b": lambda v: v > 1}) is False
    assert pydash.is_match({"b": 1}, {"a": None}) is False

    counts = defaultdict(int)
    assert pydash.has(counts, "a") is False
    assert dict(counts) == {}

    assert pydash.get({"a": None}, "a", 5) is None
    assert pydash.get({"a": None}, "a.b", 5) == 5


def test_c10():
    """Negative splice start, arguments without a transform, and comparator argument order."""
    array = [1, 2, 3, 4]
    assert pydash.splice(array, -1, 1) == [4]
    assert array == [1, 2, 3]

    func = pydash.over_args(lambda x, y: [x, y], lambda x: x**2)
    assert func(5, 10) == [25, 10]

    assert pydash.intersection_with(
        [1, 2, 3], [10, 20], comparator=lambda a, b: a * 10 == b
    ) == [1, 2]
    assert pydash.difference_with(
        [1, 2, 3], [10, 20], comparator=lambda a, b: a * 10 == b
    ) == [3]
    original = {"a": (1, [2])}
    assert pydash.clone_deep(original) == {"a": (1, [2])}
