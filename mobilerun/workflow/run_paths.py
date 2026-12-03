"""Run lookup across flat and date-partitioned workflow directories."""

from __future__ import annotations

import re
from datetime import timedelta, timezone
from pathlib import Path

BROKER_WORKFLOW_ID = "broker-daily-inspection"
INSPECTION_TZ = timezone(timedelta(hours=8))

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")


def run_day(run_id: str) -> str | None:
    day, separator, _ = run_id.partition("_")
    return day if separator and _DAY.fullmatch(day) else None


def find_run_dir(runs_dir: Path, run_id: str) -> Path | None:
    if not _RUN_ID.fullmatch(run_id) or _DAY.fullmatch(run_id):
        return None
    flat = runs_dir / run_id
    day = run_day(run_id)
    if day:
        dated = runs_dir / day / run_id
        if dated.is_dir():
            if flat.is_dir():
                raise ValueError(f"Run ID {run_id!r} exists in both flat and dated directories")
            return dated
    return flat if flat.is_dir() else None


def list_run_dirs(runs_dir: Path, *, evidence: str | None = None) -> list[Path]:
    """Return run directories in run-ID order, optionally requiring an evidence file."""
    runs = []
    for entry in runs_dir.glob("*"):
        if not entry.is_dir() or not _RUN_ID.fullmatch(entry.name):
            continue
        if _DAY.fullmatch(entry.name):
            runs.extend(
                child
                for child in entry.iterdir()
                if run_day(child.name) == entry.name
                and _RUN_ID.fullmatch(child.name)
                and child.is_dir()
            )
        else:
            runs.append(entry)
    return sorted(
        (run for run in runs if evidence is None or (run / evidence).is_file()),
        key=lambda run: run.name,
    )
