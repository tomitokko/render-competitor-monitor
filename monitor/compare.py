"""Line-level comparison of two page snapshots."""

import difflib

MAX_LINES = 150


def diff_texts(previous: str | None, current: str) -> dict:
    if previous is None:
        return {"status": "baseline", "added": [], "removed": [], "truncated": False}
    if previous == current:
        return {"status": "unchanged", "added": [], "removed": [], "truncated": False}

    added, removed = [], []
    for line in difflib.unified_diff(previous.splitlines(), current.splitlines(), lineterm="", n=0):
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])

    return {
        "status": "changed",
        "added": added[:MAX_LINES],
        "removed": removed[:MAX_LINES],
        "truncated": len(added) > MAX_LINES or len(removed) > MAX_LINES,
    }
