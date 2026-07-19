"""Cross-project speech search (issue #8): archive mining over the whole local library.

`video-review-os` normally works one project at a time. This module searches
spoken phrases across *every* ingested project's transcript, so a user can find
hooks, objections, proof points, and reusable quotes anywhere in the local
video library — not just in one source file.

Read-only by design: it returns stable, project-qualified refs
(``<project_id>::<start>-<end>``) and text context only. It never creates,
renders, queues, or publishes anything — that stays downstream of the existing
speech-clip / quote / approval gates.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import VideoReviewConfig
from .diarization import speaker_role_map
from .speech import _filter_by_speaker, _query_tokens, find_matches
from .utils import atomic_write_json, read_json, utc_now_iso

LIBRARY_INDEX_SCHEMA_VERSION = "video_review_os.library_index.v1"
REF_RE = re.compile(r"^(?P<project_id>[^:]+)::(?P<start>-?\d+(?:\.\d+)?)-(?P<end>-?\d+(?:\.\d+)?)$")


def discover_projects(projects_dir: Path) -> list[Path]:
    """Every project folder with a ``source.json``, sorted for deterministic ordering."""
    if not projects_dir.exists():
        return []
    return sorted(
        (path for path in projects_dir.iterdir() if path.is_dir() and (path / "source.json").exists()),
        key=lambda path: path.name,
    )


def format_ref(project_id: str, start: float, end: float) -> str:
    return f"{project_id}::{float(start):.1f}-{float(end):.1f}"


def parse_ref(ref: str) -> dict[str, Any]:
    match = REF_RE.match(str(ref).strip())
    if not match:
        raise ValueError(f"Not a library ref (expected project_id::start-end): {ref!r}")
    return {
        "project_id": match.group("project_id"),
        "start": float(match.group("start")),
        "end": float(match.group("end")),
    }


def _load_project(project_dir: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Best-effort load of (source, transcript). Returns None for a project that is
    missing or has unreadable/malformed artifacts — callers skip it, never crash."""
    try:
        source = read_json(project_dir / "source.json")
    except (OSError, ValueError):
        return None
    transcript_path = project_dir / "transcript.json"
    if not transcript_path.exists():
        return None
    try:
        transcript = read_json(transcript_path)
    except (OSError, ValueError):
        return None
    if transcript.get("source_sha256") and source.get("source", {}).get("sha256"):
        if transcript["source_sha256"] != source["source"]["sha256"]:
            return None  # stale transcript: re-ingested source no longer matches it
    return source, transcript


def build_library_index(config: VideoReviewConfig) -> dict[str, Any]:
    """Scan every project and summarize its transcript. This is a convenience/inspection
    artifact — ``library_search`` always re-reads projects fresh, so a stale index file
    here can never produce a stale search result."""
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for project_dir in discover_projects(config.paths.projects_dir):
        loaded = _load_project(project_dir)
        if loaded is None:
            reason = "missing or unreadable source.json/transcript.json, or transcript is stale for this source"
            skipped.append({"project_path": str(project_dir), "reason": reason})
            continue
        source, transcript = loaded
        words = transcript.get("words") or []
        entries.append(
            {
                "project_id": source.get("project_id"),
                "project_path": str(project_dir),
                "source_sha256": source.get("source", {}).get("sha256"),
                "transcript_provider": transcript.get("provider"),
                "transcript_status": transcript.get("status"),
                "word_count": len(words),
                "segment_count": len(transcript.get("segments") or []),
                "duration_seconds": source.get("media", {}).get("duration_seconds"),
                "has_diarization": any(word.get("speaker_id") for word in words),
            }
        )
    return {
        "schema_version": LIBRARY_INDEX_SCHEMA_VERSION,
        "built_at": utc_now_iso(),
        "projects_dir": str(config.paths.projects_dir),
        "projects": entries,
        "skipped": skipped,
    }


def write_library_index(config: VideoReviewConfig) -> Path:
    out = config.paths.library_dir / "index.json"
    atomic_write_json(out, build_library_index(config))
    return out


def library_search(
    config: VideoReviewConfig,
    query: str,
    project: str | None = None,
    min_score: float | None = None,
    speaker: str | None = None,
    speaker_role: str | None = None,
) -> list[dict[str, Any]]:
    """Search transcript text across every project in the library. Read-only.

    ``min_score`` filters on transcript word-confidence scaled to 0-100 (the only
    numeric quality signal transcripts carry); matches with no confidence always pass.
    ``project`` restricts to one project id. ``speaker``/``speaker_role`` mirror the
    per-project speech-search filters (issue #14).
    """
    if not _query_tokens(query):
        raise ValueError("Query contains no searchable words.")

    results: list[dict[str, Any]] = []
    for project_dir in discover_projects(config.paths.projects_dir):
        loaded = _load_project(project_dir)
        if loaded is None:
            continue
        source, transcript = loaded
        project_id = source.get("project_id")
        if project is not None and project_id != project:
            continue
        roles = speaker_role_map(project_dir)
        matches = _filter_by_speaker(find_matches(transcript, query, speaker_roles=roles), speaker, speaker_role)
        for match in matches:
            confidence = match.get("confidence")
            if min_score is not None and confidence is not None and confidence * 100 < min_score:
                continue
            results.append(
                {
                    "ref": format_ref(project_id, match["start"], match["end"]),
                    "project_id": project_id,
                    "project_path": str(project_dir),
                    "source_sha256": source.get("source", {}).get("sha256"),
                    "start": match["start"],
                    "end": match["end"],
                    "text": match["text"],
                    "context": match.get("context"),
                    "speaker_id": match.get("speaker_id"),
                    "speaker_role": match.get("speaker_role"),
                    "confidence": confidence,
                    "match_kind": match.get("match_kind"),
                }
            )
    results.sort(key=lambda item: (str(item["project_id"]), item["start"]))
    return results
