"""NLE interchange export: OpenTimelineIO (.otio) JSON and CMX3600 EDL.

Per decision D2 in ``docs/AGENT_PLAN.md`` this is **export-only** interchange: the
dashboard remains the primary editing surface, there is no import path, and nothing
here publishes anything. The ``.otio`` document is written by hand with stdlib
``json`` (no ``opentimelineio`` dependency).

Schema choice: source segments are emitted as **``Clip.1``** (single
``media_reference`` field) rather than ``Clip.2``. ``Clip.2`` replaced
``media_reference`` with a ``media_references`` dict plus an
``active_media_reference_key``; OTIO libraries >= 0.15 read ``Clip.1`` and
up-convert it automatically, while older OTIO builds bundled into NLE importers
cannot parse ``Clip.2`` at all. ``Clip.1`` is therefore the most widely parsed
form for a single-reference export like this one.

Hard invariants enforced here:

* A non-renderable assembly (reject member, no source segment) is **never**
  exported — checked with :func:`assembly_is_renderable`, defense in depth at both
  the batch and the per-assembly level.
* All writes are atomic.
* Export bodies are deterministic: stable ordering, integer frame math, and no
  wall-clock values inside the ``.otio``/``.edl`` files themselves. ``created_at``
  lives only in the ``exports.json`` manifest.
* The manifest records the ``assembly_signature`` each export was cut from and
  recomputes a ``stale`` flag on every rebuild, so an export that no longer
  matches ``assemblies.json`` is detectable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .assembly import assembly_is_renderable
from .config import VideoReviewConfig
from .utils import atomic_write_json, atomic_write_text, read_json, utc_now_iso

EXPORT_FORMATS = ("otio", "edl")
FALLBACK_FPS = 30.0

EXPORTS_SCHEMA_VERSION = "video_review_os.exports.v1"


# ---------------------------------------------------------------------------
# Frame / timecode math
# ---------------------------------------------------------------------------


def source_fps(source: dict[str, Any]) -> float:
    """Source video fps from ``source.json`` media facts (``r_frame_rate``), else 30.0."""
    raw = source.get("media", {}).get("video", {}).get("r_frame_rate")
    if raw is None:
        return FALLBACK_FPS
    try:
        text = str(raw).strip()
        if "/" in text:
            num_text, den_text = text.split("/", 1)
            num, den = float(num_text), float(den_text)
            value = num / den if den else 0.0
        else:
            value = float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return FALLBACK_FPS
    return value if value > 0 else FALLBACK_FPS


def seconds_to_frames(seconds: float, fps: float) -> int:
    """Nearest whole frame at the true rate. All timeline math goes through this
    single rounding point so positions/durations never accumulate float drift."""
    return int(round(float(seconds) * fps))


def frames_to_timecode(frames: int, fps: float) -> str:
    """HH:MM:SS:FF non-drop-frame timecode.

    Frame counts are at the TRUE rate; the display is formatted against the nominal
    integer rate (``round(fps)``). For fractional rates (e.g. 23.976, 29.97) this is
    standard NDF behavior: the timecode counts real frames and therefore runs
    slightly ahead of wall-clock time — it never drops or duplicates frame numbers.
    """
    nominal = max(1, int(round(fps)))
    frames = max(0, int(frames))
    ff = frames % nominal
    total_seconds = frames // nominal
    ss = total_seconds % 60
    mm = (total_seconds // 60) % 60
    hh = total_seconds // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def seconds_to_timecode(seconds: float, fps: float) -> str:
    """Exact integer frame math: round once to total frames, then divmod — no
    per-field float arithmetic, so long durations cannot drift."""
    return frames_to_timecode(seconds_to_frames(seconds, fps), fps)


# ---------------------------------------------------------------------------
# OTIO (.otio JSON) writer
# ---------------------------------------------------------------------------


def _rational_time(frames: int, rate: float) -> dict[str, Any]:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": rate, "value": frames}


def _time_range(start_frames: int, duration_frames: int, rate: float) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _rational_time(start_frames, rate),
        "duration": _rational_time(duration_frames, rate),
    }


def _otio_clip(segment: dict[str, Any], index: int, source: dict[str, Any], fps: float) -> dict[str, Any]:
    start_frames = seconds_to_frames(float(segment.get("start", 0.0)), fps)
    end_frames = seconds_to_frames(float(segment.get("end", 0.0)), fps)
    duration_frames = max(0, end_frames - start_frames)
    media_path = Path(str(source["source"]["active_path"])).as_posix()
    available_range = None
    media_duration = source.get("media", {}).get("duration_seconds")
    if media_duration is not None:
        available_range = _time_range(0, seconds_to_frames(float(media_duration), fps), fps)
    meta = {
        "video_review_os": {
            "source_sha256": segment.get("source_sha256", ""),
            "from_clip_id": segment.get("from_clip_id"),
        }
    }
    return {
        "OTIO_SCHEMA": "Clip.1",
        "name": segment.get("from_clip_id") or f"segment-{index:03d}",
        "source_range": _time_range(start_frames, duration_frames, fps),
        "media_reference": {
            "OTIO_SCHEMA": "ExternalReference.1",
            "name": source["source"].get("filename", ""),
            "target_url": media_path,
            "available_range": available_range,
            "metadata": {"video_review_os": {"source_sha256": segment.get("source_sha256", "")}},
        },
        "effects": [],
        "markers": [],
        "metadata": meta,
    }


def _otio_card_gap(segment: dict[str, Any], index: int, fps: float) -> dict[str, Any]:
    duration_frames = seconds_to_frames(float(segment.get("duration", 0.0)), fps)
    text = str(segment.get("text", ""))
    card_meta = {
        "video_review_os": {
            "card_kind": segment.get("card_kind", ""),
            "text": text,
            "svg_path": segment.get("svg_path"),
        }
    }
    marker = {
        "OTIO_SCHEMA": "Marker.2",
        "name": text,
        "color": "PURPLE",
        "marked_range": _time_range(0, duration_frames, fps),
        "metadata": card_meta,
    }
    return {
        "OTIO_SCHEMA": "Gap.1",
        "name": f"card-{index:03d}",
        "source_range": _time_range(0, duration_frames, fps),
        "effects": [],
        "markers": [marker],
        "metadata": card_meta,
    }


def _otio_document(assembly: dict[str, Any], source: dict[str, Any], fps: float) -> dict[str, Any]:
    children: list[dict[str, Any]] = []
    for index, segment in enumerate(assembly.get("segments", []), start=1):
        if segment.get("kind") == "source":
            children.append(_otio_clip(segment, index, source, fps))
        else:
            children.append(_otio_card_gap(segment, index, fps))
    track = {
        "OTIO_SCHEMA": "Track.1",
        "name": "V1",
        "kind": "Video",
        "children": children,
        "source_range": None,
        "effects": [],
        "markers": [],
        "metadata": {},
    }
    return {
        "OTIO_SCHEMA": "Timeline.1",
        "name": f"{source['project_id']}/{assembly['assembly_id']}",
        "global_start_time": None,
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "children": [track],
            "source_range": None,
            "effects": [],
            "markers": [],
            "metadata": {},
        },
        "metadata": {
            "video_review_os": {
                "assembly_id": assembly.get("assembly_id"),
                "assembly_signature": assembly.get("assembly_signature"),
                "project_id": source.get("project_id"),
                "source_sha256": source["source"].get("sha256"),
                "export_only": True,
            }
        },
    }


def export_assembly_otio(
    project_dir: Path,
    assembly: dict[str, Any],
    source: dict[str, Any],
    config: VideoReviewConfig,
) -> Path:
    """Write ``exports/<assembly_id>.otio``. Raises on non-renderable assemblies."""
    if not assembly_is_renderable(assembly):
        raise ValueError(f"Assembly is not renderable and is never exported: {assembly.get('assembly_id')}")
    fps = source_fps(source)
    document = _otio_document(assembly, source, fps)
    out = project_dir / "exports" / f"{assembly['assembly_id']}.otio"
    atomic_write_json(out, document)
    return out


# ---------------------------------------------------------------------------
# CMX3600 EDL writer
# ---------------------------------------------------------------------------


def _edl_comment_text(value: str) -> str:
    # EDL comments are single-line; collapse any embedded newlines.
    return " ".join(str(value).split())


def _edl_lines(assembly: dict[str, Any], source: dict[str, Any], fps: float) -> list[str]:
    clip_name = source["source"].get("filename", "")
    lines = [
        f"TITLE: {source['project_id']} {assembly['assembly_id']}",
        "FCM: NON-DROP FRAME",
        "",
    ]
    record_frames = 0
    event = 0
    for segment in assembly.get("segments", []):
        event += 1
        if segment.get("kind") == "source":
            src_in = seconds_to_frames(float(segment.get("start", 0.0)), fps)
            src_out = seconds_to_frames(float(segment.get("end", 0.0)), fps)
            duration = max(0, src_out - src_in)
            reel = "AX"
            comment = f"* FROM CLIP NAME: {_edl_comment_text(clip_name)}"
        else:
            duration = seconds_to_frames(float(segment.get("duration", 0.0)), fps)
            src_in, src_out = 0, duration
            reel = "BL"
            comment = f"* CARD: {_edl_comment_text(segment.get('text', ''))}"
        rec_in = record_frames
        rec_out = record_frames + duration
        record_frames = rec_out
        lines.append(
            f"{event:03d}  {reel:<9}V     C        "
            f"{frames_to_timecode(src_in, fps)} {frames_to_timecode(src_out, fps)} "
            f"{frames_to_timecode(rec_in, fps)} {frames_to_timecode(rec_out, fps)}"
        )
        lines.append(comment)
        lines.append("")
    return lines


def export_assembly_edl(
    project_dir: Path,
    assembly: dict[str, Any],
    source: dict[str, Any],
    config: VideoReviewConfig,
) -> Path:
    """Write ``exports/<assembly_id>.edl``. Raises on non-renderable assemblies."""
    if not assembly_is_renderable(assembly):
        raise ValueError(f"Assembly is not renderable and is never exported: {assembly.get('assembly_id')}")
    fps = source_fps(source)
    out = project_dir / "exports" / f"{assembly['assembly_id']}.edl"
    atomic_write_text(out, "\n".join(_edl_lines(assembly, source, fps)) + "\n")
    return out


# ---------------------------------------------------------------------------
# Batch export + manifest
# ---------------------------------------------------------------------------


def _skip_reason(assembly: dict[str, Any]) -> str:
    if any(str(decision).lower() == "reject" for decision in assembly.get("member_decisions", [])):
        return "Assembly has a reject member; reject is never exported."
    if not assembly.get("renderable", False):
        return "Assembly is not marked renderable."
    return "Assembly has no source segments."


def export_assemblies(
    project_dir: Path,
    config: VideoReviewConfig,
    formats: Iterable[str],
    assembly_id: str | None = None,
) -> Path:
    """Export every renderable assembly in ``assemblies.json`` to the requested
    formats and rebuild the ``exports/exports.json`` manifest.

    Non-renderable assemblies are skipped and the reason recorded. Prior manifest
    entries are carried forward and every entry's ``stale`` flag is recomputed
    against the signatures currently in ``assemblies.json``.
    """
    formats = [str(fmt).lower() for fmt in formats]
    unknown = sorted(set(formats) - set(EXPORT_FORMATS))
    if unknown:
        raise ValueError(f"Unknown export format(s): {', '.join(unknown)}")
    if not formats:
        raise ValueError("No export formats requested.")

    source = read_json(project_dir / "source.json")
    assemblies_doc = read_json(project_dir / "assemblies.json")
    assemblies = assemblies_doc.get("assemblies", [])
    current_signatures = {a.get("assembly_id"): a.get("assembly_signature") for a in assemblies}
    if assembly_id is not None and assembly_id not in current_signatures:
        raise ValueError(f"Assembly not found: {assembly_id}")

    manifest_path = project_dir / "exports" / "exports.json"
    prior_entries: dict[tuple[str, str], dict[str, Any]] = {}
    if manifest_path.exists():
        for entry in read_json(manifest_path).get("exports", []):
            prior_entries[(entry.get("assembly_id"), entry.get("format"))] = entry

    skipped: list[dict[str, Any]] = []
    new_entries: dict[tuple[str, str], dict[str, Any]] = {}
    for assembly in assemblies:
        current_id = assembly.get("assembly_id")
        if assembly_id is not None and current_id != assembly_id:
            continue
        if not assembly_is_renderable(assembly):
            skipped.append({"assembly_id": current_id, "reason": _skip_reason(assembly)})
            continue
        for fmt in formats:
            if fmt == "otio":
                path = export_assembly_otio(project_dir, assembly, source, config)
            else:
                path = export_assembly_edl(project_dir, assembly, source, config)
            new_entries[(current_id, fmt)] = {
                "assembly_id": current_id,
                "format": fmt,
                "path": str(path),
                "assembly_signature": assembly.get("assembly_signature"),
            }

    merged = {**prior_entries, **new_entries}
    exports: list[dict[str, Any]] = []
    for key in sorted(merged, key=lambda item: (str(item[0]), str(item[1]))):
        entry = dict(merged[key])
        # Stale = the signature this export was cut from no longer matches the
        # assembly currently in assemblies.json (or the assembly is gone).
        entry["stale"] = current_signatures.get(entry.get("assembly_id")) != entry.get("assembly_signature")
        exports.append(entry)

    artifact = {
        "schema_version": EXPORTS_SCHEMA_VERSION,
        "created_at": utc_now_iso(),
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "reject_never_exported": True,
        "export_only": True,
        "exports": exports,
        "skipped": skipped,
    }
    atomic_write_json(manifest_path, artifact)
    return manifest_path
