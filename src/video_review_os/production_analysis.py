from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from .config import VideoReviewConfig
from .production_review import apply_machine_results
from .scenes import extract_frame, scene_frame_times
from .silence import detect_silence
from .utils import atomic_write_json, ensure_dir, read_json, utc_now_iso

ANALYSIS_FILE = "production_analysis.json"
_BLACK_RE = re.compile(r"black_start:(?P<start>[\d.]+)\s+black_end:(?P<end>[\d.]+)")
_FREEZE_START_RE = re.compile(r"freeze_start:\s*(?P<start>[\d.]+)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*(?P<end>[\d.]+)")
_PTS_RE = re.compile(r"pts_time:(?P<time>[\d.]+)")


def analyze_production(
    project_dir: Path,
    config: VideoReviewConfig,
    *,
    frame_count: int = 12,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Path:
    """Run deterministic technical checks and prepare visual-review evidence."""
    source = read_json(project_dir / "source.json")
    video_path = Path(source["source"]["active_path"])
    media = source.get("media") or {}
    duration = float(media.get("duration_seconds") or 0.0)
    findings: list[dict[str, Any]] = []
    errors: list[str] = []

    findings.append(_export_finding(media))
    loudness_result = _run_filter(
        video_path,
        config.media.ffmpeg_path,
        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
        runner,
    )
    loudness = parse_loudnorm(loudness_result.stderr)
    if loudness:
        findings.append(_audio_finding(loudness))
    else:
        errors.append("loudness analysis produced no metrics")

    black_result = _run_video_filter(video_path, config.media.ffmpeg_path, "blackdetect=d=0.5:pix_th=0.10", runner)
    black_ranges = parse_black_ranges(black_result.stderr)
    findings.append(_range_finding("black_frames", "Black frames", black_ranges))

    freeze_result = _run_video_filter(video_path, config.media.ffmpeg_path, "freezedetect=n=-50dB:d=2", runner)
    freeze_ranges = parse_freeze_ranges(freeze_result.stderr)
    findings.append(_range_finding("frozen_video", "Frozen video", freeze_ranges))

    cut_result = _run_video_filter(
        video_path,
        config.media.ffmpeg_path,
        "select='gt(scene,0.35)',showinfo",
        runner,
        vsync=True,
    )
    cuts = parse_scene_cuts(cut_result.stderr)
    cuts_per_minute = round(len(cuts) / max(duration / 60.0, 1 / 60.0), 2)
    findings.append(
        {
            "check_id": "multicam_cadence",
            "status": "review",
            "severity": "info",
            "summary": f"{len(cuts)} detected cuts ({cuts_per_minute}/minute); review cadence and reaction shots.",
            "evidence": [{"timestamp": timestamp} for timestamp in cuts],
            "metrics": {"cut_count": len(cuts), "cuts_per_minute": cuts_per_minute},
        }
    )

    silence_path = detect_silence(project_dir, config)
    silence = read_json(silence_path)
    long_silence = [
        {**item, "duration": round(float(item["end"]) - float(item["start"]), 3)}
        for item in silence.get("intervals", [])
    ]
    findings.append(
        {
            "check_id": "dialogue_edits",
            "status": "review" if long_silence else "clear",
            "severity": "warning" if long_silence else "info",
            "summary": f"{len(long_silence)} pause(s) exceeded the configured silence threshold.",
            "evidence": long_silence,
        }
    )

    frames = prepare_review_frames(project_dir, video_path, duration, frame_count, config)
    frame_errors = [item for item in frames if item["status"] == "error"]
    if frame_errors:
        errors.append(f"{len(frame_errors)} review frame(s) could not be extracted")
    findings.append(
        {
            "check_id": "visual_review",
            "status": "review",
            "severity": "info",
            "summary": (
                "Use the sampled frames to review color/lighting, skin retouch, framing, "
                "eye-contact artifacts, and brand treatment."
            ),
            "evidence": frames,
        }
    )

    artifact = {
        "schema_version": "video_review_os.production_analysis.v1",
        "created_at": utc_now_iso(),
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "status": "ok" if not errors else "partial",
        "errors": errors,
        "findings": findings,
        "policy": {
            "analysis_is_not_approval": True,
            "human_review_required": True,
            "auto_publish_enabled": False,
        },
    }
    out = project_dir / ANALYSIS_FILE
    atomic_write_json(out, artifact)
    export_finding = next(item for item in findings if item["check_id"] == "export_spec")
    apply_machine_results(
        project_dir,
        {
            "source_identity": {
                "status": "pass",
                "evidence": [f"source.json#sha256={source['source']['sha256']}"],
                "notes": "Exact analyzed source hash recorded.",
            },
            "export_spec": {
                "status": "pass" if export_finding["status"] == "clear" else "fail",
                "evidence": ["production_analysis.json#export_spec"],
                "notes": export_finding["summary"],
            },
        },
    )
    return out


def prepare_review_frames(
    project_dir: Path,
    video_path: Path,
    duration: float,
    count: int,
    config: VideoReviewConfig,
) -> list[dict[str, Any]]:
    frame_dir = ensure_dir(project_dir / "review_frames")
    records = []
    for index, timestamp in enumerate(scene_frame_times(0.0, duration, count), start=1):
        path = frame_dir / f"frame-{index:03d}.jpg"
        try:
            extract_frame(video_path, path, timestamp, config)
            records.append({"timestamp": timestamp, "path": str(path), "status": "written"})
        except RuntimeError as error:
            records.append({"timestamp": timestamp, "path": str(path), "status": "error", "error": str(error)})
    return records


def parse_loudnorm(stderr: str) -> dict[str, float | None]:
    blocks = re.findall(r"\{\s*\"input_i\"[\s\S]*?\}", stderr)
    if not blocks:
        return {}
    try:
        raw = json.loads(blocks[-1])
    except json.JSONDecodeError:
        return {}
    result = {}
    for key in ("input_i", "input_tp", "input_lra", "input_thresh"):
        try:
            value = float(raw[key])
            result[key] = value if math.isfinite(value) else None
        except (KeyError, TypeError, ValueError):
            continue
    return result


def parse_black_ranges(stderr: str) -> list[dict[str, float]]:
    return [
        {"start": float(match.group("start")), "end": float(match.group("end"))}
        for match in _BLACK_RE.finditer(stderr)
    ]


def parse_freeze_ranges(stderr: str) -> list[dict[str, float]]:
    ranges = []
    pending = None
    for line in stderr.splitlines():
        start = _FREEZE_START_RE.search(line)
        if start:
            pending = float(start.group("start"))
        end = _FREEZE_END_RE.search(line)
        if end and pending is not None:
            ranges.append({"start": pending, "end": float(end.group("end"))})
            pending = None
    return ranges


def parse_scene_cuts(stderr: str) -> list[float]:
    return [round(float(match.group("time")), 3) for match in _PTS_RE.finditer(stderr)]


def _run_filter(video: Path, ffmpeg: str, audio_filter: str, runner: Callable[..., Any]):
    return runner(
        [ffmpeg, "-hide_banner", "-nostats", "-i", str(video), "-af", audio_filter, "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _run_video_filter(
    video: Path,
    ffmpeg: str,
    video_filter: str,
    runner: Callable[..., Any],
    *,
    vsync: bool = False,
):
    command = [ffmpeg, "-hide_banner", "-nostats", "-i", str(video), "-vf", video_filter]
    if vsync:
        command.extend(["-vsync", "vfr"])
    command.extend(["-f", "null", "-"])
    return runner(command, capture_output=True, text=True, encoding="utf-8", errors="replace")


def _export_finding(media: dict[str, Any]) -> dict[str, Any]:
    video = media.get("video") or {}
    width = video.get("width")
    height = video.get("height")
    ok = bool(media.get("ok")) and isinstance(width, int) and isinstance(height, int) and width >= 1920 and height >= 1080
    return {
        "check_id": "export_spec",
        "status": "clear" if ok else "fail",
        "severity": "info" if ok else "error",
        "summary": f"Export is {width or '?'}x{height or '?'} using {video.get('codec') or 'unknown codec'}.",
        "evidence": [{"width": width, "height": height, "codec": video.get("codec")}],
    }


def _audio_finding(metrics: dict[str, float | None]) -> dict[str, Any]:
    integrated = metrics.get("input_i")
    true_peak = metrics.get("input_tp")
    outside_target = integrated is None or integrated < -19 or integrated > -13
    clipping_risk = true_peak is not None and true_peak > -0.5
    fail = outside_target or clipping_risk
    return {
        "check_id": "audio_integrity",
        "status": "review" if fail else "clear",
        "severity": "warning" if fail else "info",
        "summary": f"Integrated loudness {integrated} LUFS; true peak {true_peak} dBTP.",
        "evidence": [metrics],
    }


def _range_finding(check_id: str, label: str, ranges: list[dict[str, float]]) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "review" if ranges else "clear",
        "severity": "warning" if ranges else "info",
        "summary": f"{len(ranges)} {label.lower()} range(s) detected.",
        "evidence": ranges,
    }
