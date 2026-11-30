"""Persistent undo journals for Photo Triage file moves."""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

JOURNAL_VERSION = 1
JOURNAL_PREFIX = ".image-editor-triage-"
JOURNAL_SUFFIX = ".json"
TRIAGE_JOURNAL_SETTINGS_KEY = "triage/last_journal"


def _write_payload(path: Path, entries: list[dict[str, str]], created: str | None = None) -> None:
    payload = {
        "version": JOURNAL_VERSION,
        "created": created or datetime.now().isoformat(timespec="seconds"),
        "entries": entries,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def write_triage_journal(moves: list[tuple[str, str]], directory: Path) -> Path:
    """Persist successfully moved/renamed files and return the journal path."""
    if not moves:
        raise ValueError("No moved files to journal")
    directory = Path(os.path.abspath(directory))
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = directory / f"{JOURNAL_PREFIX}{now.strftime('%Y%m%d-%H%M%S-%f')}{JOURNAL_SUFFIX}"
    entries = [{"src": src, "dst": dst} for src, dst in moves]
    _write_payload(path, entries, now.isoformat(timespec="seconds"))
    return path


def _read_journal(path: Path) -> tuple[list[dict[str, str]], str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"Not a valid Photo Triage journal: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("version") != JOURNAL_VERSION:
        raise ValueError("Unsupported Photo Triage journal version")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise ValueError("Photo Triage journal has no entries list")
    validated = []
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("src"), str)
            or not isinstance(entry.get("dst"), str)
            or not entry["src"]
            or not entry["dst"]
        ):
            raise ValueError("Photo Triage journal contains a malformed entry")
        validated.append({"src": entry["src"], "dst": entry["dst"]})
    return validated, str(payload.get("created", ""))


def undo_triage_journal(path: Path) -> list[str]:
    """Restore moves in reverse order, retaining only entries needing attention."""
    path = Path(path)
    entries, created = _read_journal(path)
    remaining: list[dict[str, str]] = []
    warnings: list[str] = []

    for entry in reversed(entries):
        src = Path(entry["src"])
        dst = Path(entry["dst"])
        if src.exists():
            if not dst.exists():
                continue
            warnings.append(f"{src.name}: original path already exists")
            remaining.append(entry)
            continue
        if not dst.exists():
            warnings.append(f"{dst.name}: moved file is missing")
            remaining.append(entry)
            continue
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
        except OSError as exc:
            warnings.append(f"{dst.name}: {exc}")
            remaining.append(entry)

    if remaining:
        _write_payload(path, list(reversed(remaining)), created)
    else:
        path.unlink(missing_ok=True)
    return warnings
