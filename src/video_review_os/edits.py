"""Human-in-the-loop edit ops for assemblies (`assembly_edits.json` sidecar).

A human can nudge a segment's in/out point, drop a segment, move it, or fix a
card's text without hand-editing JSON. Edits are stored per project in a sidecar
keyed by ``(assembly_id, segment_uid)`` — a content hash, never an array index —
so they survive regeneration of ``assemblies.json``.

The sidecar is plumbing only: it records intent. Application happens at assemble
time (see ``assembly._apply_assembly_edits``); edits that no longer match a
segment are recorded as ``unmatched_edits`` on the assembly, never guessed at.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .utils import atomic_write_json, read_json, utc_now_iso

EDITS_SCHEMA_VERSION = "video_review_os.assembly_edits.v1"
EDIT_OPS = ("nudge_in", "nudge_out", "drop", "move", "set_card_text")


def edits_path(project_dir: Path) -> Path:
    return project_dir / "assembly_edits.json"


def load_assembly_edits(project_dir: Path) -> dict[str, Any]:
    path = edits_path(project_dir)
    if not path.exists():
        return {"schema_version": EDITS_SCHEMA_VERSION, "edits": []}
    return read_json(path)


def edits_for_assembly(edits_doc: dict[str, Any], assembly_id: str) -> list[dict[str, Any]]:
    return [edit for edit in edits_doc.get("edits", []) if edit.get("assembly_id") == assembly_id]


def add_assembly_edit(
    project_dir: Path,
    assembly_id: str,
    segment_uid: str,
    op: str,
    *,
    delta: float | None = None,
    to_position: int | None = None,
    text: str | None = None,
    note: str = "",
) -> Path:
    """Validate and append one edit record to the sidecar (atomic write)."""
    if op not in EDIT_OPS:
        raise ValueError(f"Unknown edit op: {op!r} (expected one of {', '.join(EDIT_OPS)})")
    if not str(segment_uid).strip():
        raise ValueError("segment_uid must be non-empty")

    record: dict[str, Any] = {
        "assembly_id": str(assembly_id),
        "segment_uid": str(segment_uid).strip(),
        "op": op,
        "created_at": utc_now_iso(),
    }
    if op in ("nudge_in", "nudge_out"):
        if delta is None:
            raise ValueError(f"{op} requires a delta in seconds")
        record["delta"] = round(float(delta), 3)
    elif op == "move":
        if to_position is None:
            raise ValueError("move requires a to_position")
        record["to_position"] = int(to_position)
    elif op == "set_card_text":
        if text is None or not str(text).strip():
            raise ValueError("set_card_text requires non-empty text")
        record["text"] = str(text).strip()
    if note:
        record["note"] = str(note)

    edits_doc = load_assembly_edits(project_dir)
    edits_doc.setdefault("edits", []).append(record)
    edits_doc["schema_version"] = EDITS_SCHEMA_VERSION
    out = edits_path(project_dir)
    atomic_write_json(out, edits_doc)
    return out


def clear_assembly_edits(project_dir: Path, assembly_id: str) -> Path:
    edits_doc = load_assembly_edits(project_dir)
    edits_doc["edits"] = [
        edit for edit in edits_doc.get("edits", []) if edit.get("assembly_id") != assembly_id
    ]
    edits_doc["schema_version"] = EDITS_SCHEMA_VERSION
    out = edits_path(project_dir)
    atomic_write_json(out, edits_doc)
    return out
