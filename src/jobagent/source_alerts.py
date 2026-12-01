"""Which sources keep returning 0 jobs: the daily workflow turns this into GitHub issues.

A source that reads a page but finds no postings notes `<name>: 0 jobs (check layout)`
(discovery/base.py). One empty run is often a quiet board; the same note in the last
`streak` finished runs usually means the page layout changed and the parser needs fixing.
"""

from __future__ import annotations

from collections.abc import Sequence

ZERO_SUFFIX = ": 0 jobs (check layout)"


def zero_sources(notes: Sequence[str]) -> set[str]:
    return {n[: -len(ZERO_SUFFIX)] for n in notes if n.endswith(ZERO_SUFFIX)}


def source_alerts(runs_notes: Sequence[Sequence[str]], streak: int = 3) -> dict[str, list[str]]:
    """`runs_notes` holds each finished run's notes, newest first.

    broken: 0 jobs in each of the last `streak` runs (open or comment on an issue).
    zero_latest: 0 jobs in the newest run (an open issue for any other source is closed).
    """
    latest = zero_sources(runs_notes[0]) if runs_notes else set()
    broken = set(latest)
    if len(runs_notes) < streak:
        broken = set()
    for notes in runs_notes[1:streak]:
        broken &= zero_sources(notes)
    return {"broken": sorted(broken), "zero_latest": sorted(latest)}
