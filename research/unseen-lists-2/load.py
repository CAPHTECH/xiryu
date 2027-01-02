"""Load one class from a source tree and run each task in a forked, limited process."""
import importlib
import importlib.abc
import importlib.machinery
import json
import os
import pathlib
import re
import resource
import signal
import sys
import types

GENERATED = {"urwid.version", "napari._version", "bokeh._version"}


class Stub(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return Stub(name, (), {})


class Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Stand in for files generated at build time. Integers never reach the parser."""

    def find_spec(self, name, path, target=None):
        if name in GENERATED or name.startswith("omegaconf.grammar.gen."):
            return importlib.machinery.ModuleSpec(name, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.version = module.__version__ = "0"
        module.VERSION = module.version_tuple = module.__version_tuple__ = (0,)
        setattr(module, module.__name__.rpartition(".")[2], Stub("Stub", (), {}))


def load(root, module, name, mode):
    sys.path.insert(0, root)
    sys.meta_path.insert(0, Finder())
    if mode == "bare":  # skip parent __init__ files
        parts = module.split(".")[:-1]
        for size in range(1, len(parts) + 1):
            parent = types.ModuleType(".".join(parts[:size]))
            parent.__path__ = [os.path.join(root, *parts[:size])]
            sys.modules[parent.__name__] = parent
    target = importlib.import_module(module)
    if not pathlib.Path(target.__file__).is_relative_to(root):
        raise ImportError(target.__file__)
    return getattr(target, name)


def execute(code, call, scope):
    """Return the outcome of one task. The child is killed at ten seconds or 1 GiB."""
    read, write = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read)
        signal.alarm(10)
        resource.setrlimit(resource.RLIMIT_AS, (1024 ** 3, 1024 ** 3))
        try:
            exec(code, scope)
            value = eval(call, scope)
            outcome = "pass" if value is None else value
        except MemoryError:
            outcome = "resource_limit"
        except Exception as error:
            outcome = re.sub(r" at 0x[0-9a-f]+", "", repr(error))[:400]
        os.write(write, json.dumps(outcome).encode())
        os._exit(0)
    os.close(write)
    with os.fdopen(read) as stream:
        text = stream.read()
    os.waitpid(child, 0)
    return json.loads(text) if text else "resource_limit"


def main(root, module, name, mode):
    make, tasks = json.load(sys.stdin)
    cls = load(root, module, name, mode)
    scope = {"cls": cls, "make": eval(make, {"cls": cls})}
    if list(scope["make"]([1, 2])) != [1, 2]:
        raise ValueError("factory does not build the sequence")
    output = [execute(code, call, dict(scope)) for code, call in tasks]
    print("\n" + json.dumps(output))


if __name__ == "__main__":
    main(*sys.argv[1:])
