"""Pure Python API inventory and evidence classification for #527."""


def inventory(text):
    """Map qualified symbol to sorted first lines (including decorators)."""
    raise NotImplementedError


def bind(symbols, roles, overrides):
    """Map each symbol to (action or None, 'explicit' | 'name' | 'none')."""
    raise NotImplementedError


def summarize(symbols, bindings, traces):
    """Return counts and per-operation evidence. None means no probe."""
    raise NotImplementedError
