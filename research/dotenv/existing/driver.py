"""Compose records, check exact source recovery and compare the ordered bindings."""
from io import StringIO
from dotenv.parser import parse_stream


records = {
    "plain": ("A=a b", "A", "a b"),
    "spaces": ("B=a  b", "B", "a  b"),
    "tabbed": ("C=c\t# tail", "C", "c"),
    "inline": ("D=d#e", "D", "d#e"),
    "quote": ("E='a # b'", "E", "a # b"),
    "escape": ('F="x\\ny"', "F", "x\ny"),
    "multi": ("G='g\nh'", "G", "g\nh"),
    "blank": ("H=  ", "H", ""),
    "prefix": ("export I = 你好", "I", "你好"),
    "comment": ("# line", None, None),
    "quoted_key": ("'a b'=j", "a b", "j"),
    "whitespace": ("   ", None, None),
}


def reset():
    global source, expected, failed
    source, expected, failed = "", [], False


def step(action):
    global source, failed
    line, key, value = records[action]
    if source:
        source += "\r\n"
    source += line
    if key is not None:
        expected.append((key, value))
    rows = list(parse_stream(StringIO(source)))
    text = "".join(getattr(r.original, "string", r.original) for r in rows)
    failed = text != source or [(r.key, r.value) for r in rows if r.key is not None] != expected
    return "applied", None


def snapshot():
    return dict(failed=failed)
