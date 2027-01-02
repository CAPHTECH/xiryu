"""List every non-merge change to each target class across renames. Never print subjects or diffs."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unseen-lists"))
from select_pairs import class_source, git

# key -> (repository, last commit, paths from git log --follow, class)
TARGETS = {
    "bokeh.PropertyValueList": ("bokeh", "fa325cfeb4ee4ccf89532938a2e8a951383d2df8", (
        "src/bokeh/core/property/wrappers.py", "bokeh/core/property/wrappers.py",
        "bokeh/core/property/containers.py", "bokeh/core/property_containers.py",
        "bokeh/property_containers.py"), "PropertyValueList"),
    "mongoengine.BaseList": ("mongoengine", "3d4dfb840382f7873fd5ff70e79379c1b0e5b9d2", (
        "mongoengine/base/datastructures.py",), "BaseList"),
    "napari.EventedList": ("napari", "2c255b0913a9322ef8b120d78fb46ff56acfaef3", (
        "src/napari/utils/events/containers/_evented_list.py",
        "napari/utils/events/containers/_evented_list.py"), "EventedList"),
    "napari.TypedMutableSequence": ("napari", "2c255b0913a9322ef8b120d78fb46ff56acfaef3", (
        "src/napari/utils/events/containers/_typed.py",
        "napari/utils/events/containers/_typed.py"), "TypedMutableSequence"),
    "omegaconf.ListConfig": ("omegaconf", "3bf1edf31c8859797b23c3715e410efa625ae3f7", ("omegaconf/listconfig.py",), "ListConfig"),
    "urwid.MonitoredFocusList": ("urwid", "a81ae02052dfac6f50d8c64cd53cab4c14f88564", (
        "urwid/widget/monitored_list.py", "urwid/monitored_list.py"), "MonitoredFocusList"),
    "urwid.MonitoredList": ("urwid", "a81ae02052dfac6f50d8c64cd53cab4c14f88564", (
        "urwid/widget/monitored_list.py", "urwid/monitored_list.py"), "MonitoredList"),
}


def locate(repo, revision, paths, name):
    """Return (path, class text) for the first path that defines the class, or None."""
    for path in paths:
        source = class_source(repo, revision, path, name)
        if source:
            return path, source
    return None


def main(repos):
    for key, (project, end, paths, name) in TARGETS.items():
        repo = str(Path(repos) / project)
        lines = git(repo, "log", "--no-merges", "--format=%H %P", end, "--", *paths)
        for line in sorted(lines.splitlines()):
            fix, *parents = line.split()
            if len(parents) != 1:
                continue
            before, after = (locate(repo, revision, paths, name) for revision in (parents[0], fix))
            if before and after and before[1] != after[1]:
                print(key, fix, parents[0], before[0], after[0])


if __name__ == "__main__":
    main(*sys.argv[1:])
