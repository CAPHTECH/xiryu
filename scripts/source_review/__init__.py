"""Language-independent facts only. The CLI owns all DSFL interpretations."""
from dataclasses import dataclass, field

MUTATORS = set("add append clear discard extend insert pop remove update write send publish put delete save".split())


@dataclass
class Operation:
    name: str
    line: int
    # (kind, target or simple returned name, one-based source line)
    signals: list[tuple[str, str | None, int]]
    owner: str = ""


@dataclass
class Source:
    operations: dict[str, Operation] = field(default_factory=dict)
    # Called symbol -> assignment targets, then expression names -> snapshot keys.
    assignments: dict[str, set[str]] = field(default_factory=dict)
    fields: dict[tuple[str, str], set[str]] = field(default_factory=dict)
