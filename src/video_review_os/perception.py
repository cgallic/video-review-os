"""Visual perception: what the *pixels* say about a clip.

Everything upstream of this module reads words. Tags were text-only, `shot_type`
did not exist, and `horizontal_needs_reframe` was a sticker with nothing behind it.
This layer looks at the picture and writes `perception.json`: per-clip visual
attributes plus a subject-aware reframe window that the renderer can actually use.

**No vendor is named anywhere in here.** Perception is a registered provider kind
(see ``providers.py``); which implementation runs is a string in `config.toml`:

* ``fallback`` — deterministic, dependency-free, offline. Samples a small RGB grid
  straight out of ffmpeg and derives motion, exposure, contrast, saturation,
  letterboxing, cut density, and a saliency-weighted crop window in pure Python.
  No model, no key, no network. This is what runs when nothing else is configured.
* ``openai-compatible`` — sends the clip's already-extracted `scenes/` stills to any
  chat-completions endpoint that accepts image content. ``base_url`` is config, so the
  same code path serves a local runtime (Ollama, vLLM, LM Studio) or any hosted vision
  model behind an OpenAI-shaped gateway. Swapping models is a config edit, not a patch.
* ``generic-http`` — POST the clip payload to your own service, the house shape used by
  every other stage.

Hosted answers are advisory. They are sanitized to the enums in ``PerceptionConfig``
and merged *over* the deterministic reading, so a provider can enrich the picture but
can never invent an enum value, and any failure degrades silently to the local pass.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import providers
from .config import PerceptionConfig, VideoReviewConfig
from .utils import atomic_write_json, clamp, read_json, utc_now_iso

SCHEMA_VERSION = "video_review_os.perception.v1"
PROVIDER_KIND = "perception"

# --- Taxonomy (D6a). Every value a provider may return lives in one of these tuples. ---
SHOT_TYPES = ("wide", "medium", "close_up", "extreme_close_up", "insert", "screen", "unknown")
SCENE_TYPES = (
    "talking_head",
    "demo",
    "performance",
    "crowd",
    "product",
    "environment",
    "b_roll_abstract",
    "unknown",
)
SETTINGS = ("indoor", "outdoor", "unknown")
PEOPLE_COUNTS = ("0", "1", "2", "group", "unknown")
CAMERA_MOTIONS = ("static", "handheld", "pan", "zoom", "moving", "unknown")
MOTION_LEVELS = ("still", "low", "medium", "high", "unknown")
EXPOSURE_LEVELS = ("underexposed", "ok", "overexposed", "unknown")
CONTRAST_LEVELS = ("flat", "normal", "high", "unknown")
SATURATION_LEVELS = ("desaturated", "normal", "vivid", "unknown")
REGIONS = ("left", "center", "right", "unknown")

# Luma thresholds on a 0-255 scale, tuned to be forgiving: a flag here nudges a
# human to look, it never blocks a render.
_DARK_LUMA = 46.0
_BRIGHT_LUMA = 208.0
_FLAT_SPREAD = 45.0
_HIGH_SPREAD = 165.0
_DESATURATED = 0.12
_VIVID = 0.42
# Mean absolute inter-frame luma delta, same scale.
_MOTION_STILL = 1.6
_MOTION_LOW = 5.0
_MOTION_MEDIUM = 14.0
# A frame delta this large is a cut, not movement.
_CUT_DELTA = 38.0
# Edge density in the top/bottom band vs the middle, above which burned-in text is likely.
_BANNER_RATIO = 1.85
_BANNER_FLOOR = 7.0
# A row/column this dark across its whole length is a letterbox/pillarbox bar...
_BAR_LUMA = 18.0
# ...but only up to this fraction of the dimension. Beyond it we would be eating dark
# *content* (a night shot, a black-background title card), not trimming a bar.
_BAR_MAX_PCT = 0.2


@dataclass(frozen=True)
class FrameGrid:
    """A clip reduced to a handful of tiny frames — enough signal, no dependencies."""

    width: int
    height: int
    luma: list[list[float]]  # frame -> flattened row-major luma
    saturation: list[float]  # frame -> mean saturation 0..1

    @property
    def frame_count(self) -> int:
        return len(self.luma)


# --------------------------------------------------------------------------------------
# Deterministic pass
# --------------------------------------------------------------------------------------


def sample_frame_grid(
    video_path: Path,
    start: float,
    end: float,
    config: VideoReviewConfig,
) -> FrameGrid | None:
    """Decode a clip into a low-resolution RGB grid via one ffmpeg call.

    Returns ``None`` when ffmpeg is missing or the range yields nothing — perception
    then falls back to metadata-only inference rather than failing the stage.
    """
    perception = config.perception
    duration = max(0.0, float(end) - float(start))
    if duration <= 0:
        return None
    width = max(8, int(perception.sample_width))
    height = max(8, int(perception.sample_height))
    command = [
        config.media.ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{float(start):.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        str(video_path),
        "-vf",
        f"fps={perception.sample_fps},scale={width}:{height}",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=True,
            timeout=perception.sample_timeout_seconds,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None

    return _grid_from_rgb(result.stdout, width, height, max_frames=int(perception.max_frames))


def _grid_from_rgb(data: bytes, width: int, height: int, *, max_frames: int) -> FrameGrid | None:
    frame_size = width * height * 3
    if frame_size <= 0 or len(data) < frame_size:
        return None
    total = len(data) // frame_size
    # Sample evenly across the clip instead of truncating to the first N frames — the
    # tail of a clip is exactly where drift and dead air live.
    if total > max_frames > 0:
        indices = [round(idx * (total - 1) / (max_frames - 1)) for idx in range(max_frames)] if max_frames > 1 else [0]
    else:
        indices = list(range(total))

    luma_frames: list[list[float]] = []
    saturations: list[float] = []
    for index in indices:
        offset = index * frame_size
        chunk = data[offset : offset + frame_size]
        luma: list[float] = []
        sat_total = 0.0
        for pixel in range(0, frame_size, 3):
            red = chunk[pixel]
            green = chunk[pixel + 1]
            blue = chunk[pixel + 2]
            luma.append(0.299 * red + 0.587 * green + 0.114 * blue)
            high = max(red, green, blue)
            low = min(red, green, blue)
            sat_total += (high - low) / high if high else 0.0
        luma_frames.append(luma)
        saturations.append(sat_total / (width * height))
    if not luma_frames:
        return None
    return FrameGrid(width=width, height=height, luma=luma_frames, saturation=saturations)


def analyze_grid(grid: FrameGrid) -> dict[str, Any]:
    """Turn the sampled grid into named, bounded signals. Pure arithmetic, no I/O."""
    width, height = grid.width, grid.height
    frames = grid.luma
    flat = [value for frame in frames for value in frame]
    mean_luma = sum(flat) / len(flat)
    ordered = sorted(flat)
    p05 = ordered[int(0.05 * (len(ordered) - 1))]
    p95 = ordered[int(0.95 * (len(ordered) - 1))]
    spread = p95 - p05
    mean_saturation = sum(grid.saturation) / len(grid.saturation)

    # Temporal: mean absolute inter-frame delta, and per-column motion for saliency.
    column_motion = [0.0] * width
    row_motion = [0.0] * height
    deltas: list[float] = []
    cuts = 0
    for previous, current in zip(frames, frames[1:]):
        total = 0.0
        for index, (before, after) in enumerate(zip(previous, current)):
            change = abs(after - before)
            total += change
            column_motion[index % width] += change
            row_motion[index // width] += change
        delta = total / len(current)
        deltas.append(delta)
        if delta >= _CUT_DELTA:
            cuts += 1
    motion = sum(deltas) / len(deltas) if deltas else 0.0

    # Spatial: gradient energy locates detail (faces, text, edges) within the frame.
    column_detail = [0.0] * width
    row_detail = [0.0] * height
    band_detail = [0.0, 0.0, 0.0]  # top / middle / bottom thirds
    band_bounds = (height / 3.0, 2.0 * height / 3.0)
    detail_total = 0.0
    for frame in frames:
        for row in range(height):
            for col in range(width):
                value = frame[row * width + col]
                gradient = 0.0
                if col + 1 < width:
                    gradient += abs(value - frame[row * width + col + 1])
                if row + 1 < height:
                    gradient += abs(value - frame[(row + 1) * width + col])
                column_detail[col] += gradient
                row_detail[row] += gradient
                detail_total += gradient
                band = 0 if row < band_bounds[0] else (1 if row < band_bounds[1] else 2)
                band_detail[band] += gradient
    cells = max(1, width * height * len(frames))
    detail_density = detail_total / cells

    return {
        "frames_sampled": grid.frame_count,
        "mean_luma": round(mean_luma, 2),
        "luma_spread": round(spread, 2),
        "mean_saturation": round(mean_saturation, 4),
        "motion": round(motion, 3),
        "cut_count": cuts,
        "detail_density": round(detail_density, 3),
        "band_detail": [round(value / cells, 3) for value in band_detail],
        "column_energy": _combine_energy(column_motion, column_detail),
        "row_energy": _combine_energy(row_motion, row_detail),
        "bars": _detect_bars(frames, width, height),
    }


def _combine_energy(motion: list[float], detail: list[float]) -> list[float]:
    """Saliency weight per column/row: what moves plus what has detail, normalized.

    Motion is weighted higher than static detail — a subject that moves is more likely
    to be the subject than a busy background is.
    """
    combined = [(2.0 * m) + d for m, d in zip(motion, detail)]
    peak = max(combined) if combined else 0.0
    if peak <= 0:
        return [0.0] * len(combined)
    return [round(value / peak, 4) for value in combined]


def _detect_bars(frames: list[list[float]], width: int, height: int) -> dict[str, float]:
    """Fraction of the frame lost to letterbox (top/bottom) or pillarbox (left/right) bars."""
    reference = frames[len(frames) // 2]
    # A frame with nothing bright anywhere is a dark *shot*, not a matted one. Bars are
    # only meaningful as a contrast against picture, so without picture there are none.
    if max(reference) <= _BAR_LUMA:
        return {"top_pct": 0.0, "bottom_pct": 0.0, "left_pct": 0.0, "right_pct": 0.0}

    def row_dark(row: int) -> bool:
        start = row * width
        return max(reference[start : start + width]) <= _BAR_LUMA

    def col_dark(col: int) -> bool:
        return max(reference[row * width + col] for row in range(height)) <= _BAR_LUMA

    def measure(dark, extent: int) -> tuple[int, int]:
        # Walk inward from each edge, but never past the cap: beyond it we would be
        # trimming dark *content* (a shadowed foreground, a black-background card).
        limit = int(extent * _BAR_MAX_PCT)
        low = 0
        while low < limit and dark(low):
            low += 1
        high = 0
        while high < limit and dark(extent - 1 - high):
            high += 1
        return low, high

    top, bottom = measure(row_dark, height)
    left, right = measure(col_dark, width)
    return {
        "top_pct": round(top / height, 4),
        "bottom_pct": round(bottom / height, 4),
        "left_pct": round(left / width, 4),
        "right_pct": round(right / width, 4),
    }


def _energy_centroid(energy: list[float]) -> float:
    """Centre of mass of an energy profile, as a 0..1 position. 0.5 when featureless."""
    total = sum(energy)
    if total <= 0:
        return 0.5
    weighted = sum(value * (index + 0.5) for index, value in enumerate(energy))
    return clamp(weighted / total / len(energy), 0.0, 1.0)


def plan_reframe(
    signals: dict[str, Any],
    *,
    source_width: int | None,
    source_height: int | None,
    target_aspect: str,
) -> dict[str, Any]:
    """Pick the crop window that keeps the subject in frame at the target aspect.

    Deterministic and explainable: the window is centred on the saliency centroid,
    clamped inside the frame, and biased back toward centre by ``pull`` so a noisy
    single-clip reading can never slam the crop to an edge. Bars found by
    ``_detect_bars`` are excluded first, so a letterboxed source reframes on its real
    picture rather than on black.
    """
    target = _aspect_ratio(target_aspect)
    if not source_width or not source_height or target is None:
        return {
            "needed": False,
            "target_aspect": target_aspect,
            "method": "none",
            "crop": None,
            "confidence": 0.0,
            "reason": "Unknown source geometry or target aspect.",
        }

    bars = signals.get("bars") or {}
    x_offset = float(bars.get("left_pct", 0.0) or 0.0)
    y_offset = float(bars.get("top_pct", 0.0) or 0.0)
    inner_w = max(0.05, 1.0 - x_offset - float(bars.get("right_pct", 0.0) or 0.0))
    inner_h = max(0.05, 1.0 - y_offset - float(bars.get("bottom_pct", 0.0) or 0.0))

    source_ratio = (source_width * inner_w) / (source_height * inner_h)
    if abs(source_ratio - target) < 0.02 and x_offset <= 0.0 and y_offset <= 0.0:
        return {
            "needed": False,
            "target_aspect": target_aspect,
            "method": "none",
            "crop": None,
            "confidence": 1.0,
            "reason": "Source already matches the target aspect.",
        }

    energy_x = signals.get("column_energy") or []
    energy_y = signals.get("row_energy") or []
    has_energy = bool(energy_x) and sum(energy_x) > 0

    if source_ratio > target:
        # Too wide: keep full height, slide a narrower window horizontally.
        crop_w = inner_w * (target / source_ratio)
        crop_h = inner_h
        centre = _energy_centroid(energy_x) if has_energy else 0.5
        pull = _centre_pull(energy_x, crop_w / inner_w) if has_energy else 1.0
        centre = x_offset + (centre * inner_w)
        crop_x = _window_origin(centre, crop_w, x_offset, inner_w, pull=pull)
        crop_y = y_offset
    else:
        # Too tall: keep full width, slide the window vertically.
        crop_w = inner_w
        crop_h = inner_h * (source_ratio / target)
        has_rows = bool(energy_y) and sum(energy_y) > 0
        # 0.42 rather than 0.5: when nothing is measurable, framing slightly high is the
        # safer default — faces live above centre far more often than below it.
        centre = _energy_centroid(energy_y) if has_rows else 0.42
        pull = _centre_pull(energy_y, crop_h / inner_h) if has_rows else 1.0
        centre = y_offset + (centre * inner_h)
        crop_y = _window_origin(centre, crop_h, y_offset, inner_h, pull=pull)
        crop_x = x_offset

    return {
        "needed": True,
        "target_aspect": target_aspect,
        "method": "saliency-energy" if has_energy else "center",
        "crop": {
            "x_pct": round(crop_x, 4),
            "y_pct": round(crop_y, 4),
            "w_pct": round(crop_w, 4),
            "h_pct": round(crop_h, 4),
        },
        "confidence": 0.55 if has_energy else 0.2,
        "reason": "Saliency-weighted window." if has_energy else "No pixel signal; centred window.",
    }


def _window_origin(centre: float, size: float, lower: float, extent: float, *, pull: float = 0.35) -> float:
    """Origin of a ``size``-wide window centred on ``centre``, pulled toward the middle.

    ``pull`` blends the measured centroid with the geometric centre: 0 trusts the
    measurement completely, 1 ignores it and centres the window.
    """
    middle = lower + (extent / 2.0)
    blended = (centre * (1.0 - pull)) + (middle * pull)
    origin = blended - (size / 2.0)
    return clamp(origin, lower, max(lower, lower + extent - size))


def _centre_pull(energy: list[float], window_fraction: float) -> float:
    """How far to drag the window back toward centre, given how sure we are.

    When the energy sits almost entirely inside a window of this size, the subject is
    clearly localized and dragging the crop toward centre would slice it in half — trust
    the measurement. When the energy is spread across the frame there is no subject to
    follow, so a centred window is the safer answer. Everything between scales smoothly.
    """
    concentration = _energy_concentration(energy, window_fraction)
    return clamp(0.55 - (0.5 * concentration), 0.05, 0.55)


def _energy_concentration(energy: list[float], window_fraction: float) -> float:
    """Share of total energy captured by the best-placed window of this width (0..1).

    Uniform energy scores ~``window_fraction`` (nothing gained by aiming); a single
    localized subject scores ~1. Rescaled so the return value is 0 for the uniform case.
    """
    total = sum(energy)
    if total <= 0 or not energy:
        return 0.0
    span = max(1, min(len(energy), round(window_fraction * len(energy))))
    best = max(sum(energy[start : start + span]) for start in range(0, len(energy) - span + 1))
    captured = best / total
    baseline = span / len(energy)
    if baseline >= 1.0:
        return 1.0
    return clamp((captured - baseline) / (1.0 - baseline), 0.0, 1.0)


def _aspect_ratio(value: str) -> float | None:
    text = str(value or "").strip().lower().replace("x", ":")
    if ":" in text:
        left, _, right = text.partition(":")
        try:
            width, height = float(left), float(right)
        except ValueError:
            return None
        return width / height if height else None
    try:
        return float(text) or None
    except ValueError:
        return None


def evaluate_clip(
    candidate: dict[str, Any],
    signals: dict[str, Any] | None,
    *,
    source_width: int | None,
    source_height: int | None,
    has_audio: bool,
    config: PerceptionConfig,
) -> dict[str, Any]:
    """Deterministic visual reading of one clip.

    Deliberately conservative. Shot type, people count, setting, and objects are not
    knowable from a luma grid, so they stay ``unknown`` for a vision provider to fill —
    a plausible guess in those fields would poison every downstream filter that trusts
    them. What *is* measurable (motion, exposure, contrast, saturation, bars, cuts,
    subject position) is reported with the evidence that produced it.
    """
    text = str(candidate.get("text", "")).strip()
    has_speech = bool(text) and has_audio
    evidence: list[str] = []
    flags: list[str] = []

    if not signals:
        visual = _unknown_visual()
        visual["scene_type"] = "talking_head" if has_speech else "unknown"
        visual["confidence"] = 0.1 if has_speech else 0.0
        visual["evidence"] = ["metadata-only"]
        flags.append("no_pixel_signal")
        return {
            "visual": visual,
            "reframe": plan_reframe(
                {}, source_width=source_width, source_height=source_height, target_aspect=config.target_aspect
            ),
            "signals": {},
            "quality_flags": flags,
        }

    evidence.append("luma-grid")
    motion = float(signals.get("motion", 0.0))
    mean_luma = float(signals.get("mean_luma", 0.0))
    spread = float(signals.get("luma_spread", 0.0))
    saturation = float(signals.get("mean_saturation", 0.0))
    bands = signals.get("band_detail") or [0.0, 0.0, 0.0]
    bars = signals.get("bars") or {}

    motion_energy = _motion_level(motion)
    # A whole-frame luma delta cannot tell a panning camera from a subject moving in
    # front of a locked-off one. Only "nothing changed at all" implies a static camera;
    # every other reading stays unknown for a vision provider to resolve. Reporting
    # "handheld" from this signal alone would be a guess dressed as a measurement.
    camera_motion = "static" if motion_energy == "still" else "unknown"

    exposure = "unknown"
    if mean_luma <= _DARK_LUMA:
        exposure = "underexposed"
        flags.append("underexposed")
    elif mean_luma >= _BRIGHT_LUMA:
        exposure = "overexposed"
        flags.append("overexposed")
    else:
        exposure = "ok"

    if spread <= _FLAT_SPREAD:
        contrast = "flat"
        flags.append("flat_contrast")
    elif spread >= _HIGH_SPREAD:
        contrast = "high"
    else:
        contrast = "normal"

    if saturation <= _DESATURATED:
        saturation_level = "desaturated"
    elif saturation >= _VIVID:
        saturation_level = "vivid"
    else:
        saturation_level = "normal"

    text_on_screen = _banner_text(bands)
    if text_on_screen:
        evidence.append("band-edge-density")

    if any(float(bars.get(key, 0.0) or 0.0) > 0.02 for key in ("top_pct", "bottom_pct")):
        flags.append("letterboxed")
    if any(float(bars.get(key, 0.0) or 0.0) > 0.02 for key in ("left_pct", "right_pct")):
        flags.append("pillarboxed")
    if int(signals.get("cut_count", 0)) > 0:
        flags.append("contains_cuts")
    if motion_energy == "high":
        flags.append("high_motion")

    scene_type, scene_confidence = _scene_guess(has_speech, motion_energy)
    if scene_type != "unknown":
        evidence.append("speech+motion")

    centroid = _energy_centroid(signals.get("column_energy") or [])
    region = "left" if centroid < 0.38 else ("right" if centroid > 0.62 else "center")

    visual = {
        "shot_type": "unknown",
        "scene_type": scene_type,
        "setting": "unknown",
        "area": None,
        "people_count": "unknown",
        "camera_motion": camera_motion,
        "motion_energy": motion_energy,
        "text_on_screen": text_on_screen,
        "exposure": exposure,
        "contrast": contrast,
        "saturation": saturation_level,
        "subject_region": region,
        "subject_x_pct": round(centroid, 4),
        "objects": [],
        "confidence": round(scene_confidence, 2),
        "evidence": evidence,
    }
    return {
        "visual": visual,
        "reframe": plan_reframe(
            signals,
            source_width=source_width,
            source_height=source_height,
            target_aspect=config.target_aspect,
        ),
        "signals": {
            key: signals[key]
            for key in ("frames_sampled", "mean_luma", "luma_spread", "mean_saturation", "motion", "cut_count", "detail_density")
            if key in signals
        },
        "quality_flags": flags,
    }


def _motion_level(motion: float) -> str:
    if motion < _MOTION_STILL:
        return "still"
    if motion < _MOTION_LOW:
        return "low"
    if motion < _MOTION_MEDIUM:
        return "medium"
    return "high"


def _banner_text(bands: list[float]) -> bool | None:
    """Burned-in text usually parks in the top or bottom third with far more edge
    energy than the middle. Anything less clear-cut stays ``None`` (unknown)."""
    if len(bands) != 3:
        return None
    top, middle, bottom = bands
    if middle <= 0:
        return None
    edge = max(top, bottom)
    if edge >= _BANNER_FLOOR and (edge / middle) >= _BANNER_RATIO:
        return True
    if edge < _BANNER_FLOOR:
        return False
    return None


def _scene_guess(has_speech: bool, motion_energy: str) -> tuple[str, float]:
    if has_speech and motion_energy in {"still", "low"}:
        return "talking_head", 0.45
    if not has_speech and motion_energy == "high":
        return "performance", 0.3
    if not has_speech and motion_energy in {"still", "low"}:
        return "b_roll_abstract", 0.3
    return "unknown", 0.15


def _unknown_visual() -> dict[str, Any]:
    return {
        "shot_type": "unknown",
        "scene_type": "unknown",
        "setting": "unknown",
        "area": None,
        "people_count": "unknown",
        "camera_motion": "unknown",
        "motion_energy": "unknown",
        "text_on_screen": None,
        "exposure": "unknown",
        "contrast": "unknown",
        "saturation": "unknown",
        "subject_region": "unknown",
        "subject_x_pct": 0.5,
        "objects": [],
        "confidence": 0.0,
        "evidence": [],
    }


# --------------------------------------------------------------------------------------
# Sanitizing — a provider enriches the local reading, it never replaces the schema
# --------------------------------------------------------------------------------------


def sanitize_visual(raw: Any, deterministic: dict[str, Any], config: PerceptionConfig) -> dict[str, Any]:
    """Merge a provider's answer over the deterministic one, dropping anything unknown."""
    visual = dict(deterministic)
    if not isinstance(raw, dict):
        return visual

    enum_fields = {
        "shot_type": SHOT_TYPES,
        "scene_type": SCENE_TYPES,
        "setting": SETTINGS,
        "people_count": PEOPLE_COUNTS,
        "camera_motion": CAMERA_MOTIONS,
        "motion_energy": MOTION_LEVELS,
        "exposure": EXPOSURE_LEVELS,
        "contrast": CONTRAST_LEVELS,
        "saturation": SATURATION_LEVELS,
        "subject_region": REGIONS,
    }
    for field_name, allowed in enum_fields.items():
        value = raw.get(field_name)
        if isinstance(value, str) and value.strip().lower() in allowed:
            visual[field_name] = value.strip().lower()
        elif isinstance(value, (int, float)) and field_name == "people_count":
            # A model answering "2" as a number is answering correctly; a big number is "group".
            count = int(value)
            visual[field_name] = str(count) if count <= 2 else "group"

    area = raw.get("area")
    if isinstance(area, str):
        slug = area.strip().lower().replace(" ", "_")
        visual["area"] = slug if slug in config.areas else None

    if isinstance(raw.get("text_on_screen"), bool):
        visual["text_on_screen"] = raw["text_on_screen"]

    objects = raw.get("objects")
    if isinstance(objects, list):
        cleaned: list[str] = []
        for item in objects:
            label = str(item).strip().lower()
            if label and label not in cleaned:
                cleaned.append(label[:40])
            if len(cleaned) >= config.max_objects:
                break
        visual["objects"] = cleaned

    try:
        confidence = float(raw.get("confidence"))
    except (TypeError, ValueError):
        confidence = None
    if confidence is not None:
        visual["confidence"] = round(clamp(confidence, 0.0, 1.0), 2)

    evidence = list(deterministic.get("evidence") or [])
    if "provider" not in evidence:
        evidence.append("provider")
    visual["evidence"] = evidence
    return visual


def sanitize_reframe(raw: Any, deterministic: dict[str, Any]) -> dict[str, Any]:
    """Accept a provider's crop only if it is a valid, in-frame window."""
    if not isinstance(raw, dict) or not isinstance(raw.get("crop"), dict):
        return deterministic
    crop = raw["crop"]
    try:
        values = {key: float(crop[key]) for key in ("x_pct", "y_pct", "w_pct", "h_pct")}
    except (KeyError, TypeError, ValueError):
        return deterministic
    if values["w_pct"] <= 0 or values["h_pct"] <= 0:
        return deterministic
    if values["x_pct"] < 0 or values["y_pct"] < 0:
        return deterministic
    if values["x_pct"] + values["w_pct"] > 1.001 or values["y_pct"] + values["h_pct"] > 1.001:
        return deterministic
    out = dict(deterministic)
    out["crop"] = {key: round(value, 4) for key, value in values.items()}
    out["needed"] = True
    out["method"] = "provider"
    out["confidence"] = 0.7
    out["reason"] = "Provider-supplied subject window."
    return out


# --------------------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------------------


class PerceptionProvider:
    """Enrich a deterministic per-clip reading. Must never raise."""

    name = "fallback"

    def perceive(self, clips: list[dict[str, Any]], context: dict[str, Any], config: VideoReviewConfig) -> dict[str, Any]:
        raise NotImplementedError


class FallbackPerceptionProvider(PerceptionProvider):
    """The local reading, unmodified. Always available, offline, no key."""

    name = "fallback"

    def perceive(self, clips: list[dict[str, Any]], context: dict[str, Any], config: VideoReviewConfig) -> dict[str, Any]:
        return {"provider": "fallback", "status": "ok", "clips": clips}


class GenericHttpPerceptionProvider(PerceptionProvider):
    """POST the deterministic reading to your own service and take its refinements."""

    name = "generic-http"

    def __init__(self, config: PerceptionConfig) -> None:
        self.config = config

    def perceive(self, clips: list[dict[str, Any]], context: dict[str, Any], config: VideoReviewConfig) -> dict[str, Any]:
        endpoint = os.getenv(self.config.hosted_endpoint_env, "")
        if not endpoint:
            return {"provider": "fallback", "status": "ok", "clips": clips}
        try:
            import requests  # type: ignore[import-not-found]
        except ImportError:
            return {"provider": "fallback", "status": "ok", "clips": clips}

        api_key = os.getenv(self.config.hosted_api_key_env, "")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            response = requests.post(
                endpoint,
                headers=headers,
                json={
                    "clips": clips,
                    "context": context,
                    "taxonomy": taxonomy(config.perception),
                },
                timeout=self.config.timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:  # noqa: BLE001 - any provider failure degrades, never aborts.
            return {
                "provider": "fallback",
                "status": "fallback",
                "errors": ["Perception provider failed; used the deterministic reading."],
                "clips": clips,
            }
        return {
            "provider": "generic-http",
            "status": "ok",
            "clips": _merge_provider_clips(payload.get("clips"), clips, config.perception),
        }


class OpenAICompatiblePerceptionProvider(PerceptionProvider):
    """Any vision model behind a chat-completions endpoint.

    ``base_url`` is configuration, so this one class covers a local runtime and every
    hosted vendor that speaks the same shape. Model choice is a config string; there is
    no vendor branch in this code and there never should be.
    """

    name = "openai-compatible"

    def __init__(self, config: PerceptionConfig) -> None:
        self.config = config

    def perceive(self, clips: list[dict[str, Any]], context: dict[str, Any], config: VideoReviewConfig) -> dict[str, Any]:
        base_url = os.getenv(self.config.base_url_env, "").strip().rstrip("/")
        if not base_url or not self.config.model:
            return {"provider": "fallback", "status": "ok", "clips": clips}
        try:
            import requests  # type: ignore[import-not-found]
        except ImportError:
            return {"provider": "fallback", "status": "ok", "clips": clips}

        api_key = os.getenv(self.config.api_key_env, "")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        enriched: list[dict[str, Any]] = []
        errors: list[str] = []
        used_provider = False
        for clip in clips:
            frames = _encode_frames(clip.get("frames") or [], self.config.max_frames_per_clip)
            if not frames:
                enriched.append(clip)
                continue
            content: list[dict[str, Any]] = [{"type": "text", "text": _vision_prompt(clip, config.perception)}]
            for mime, payload in frames:
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{payload}"}})
            body = {
                "model": self.config.model,
                "temperature": 0,
                "max_tokens": 700,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
            }
            try:
                response = requests.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json=body,
                    timeout=self.config.timeout_seconds,
                )
                response.raise_for_status()
                message = response.json()["choices"][0]["message"]["content"]
                raw = json.loads(message if isinstance(message, str) else json.dumps(message))
            except Exception as error:  # noqa: BLE001 - per-clip failure, per-clip fallback.
                errors.append(f"{clip.get('clip_id', '?')}: {type(error).__name__}")
                enriched.append(clip)
                continue
            used_provider = True
            enriched.append(_apply_provider_clip(clip, raw, config.perception))

        result: dict[str, Any] = {
            "provider": "openai-compatible" if used_provider else "fallback",
            "status": "ok" if used_provider and not errors else ("partial" if used_provider else "fallback"),
            "clips": enriched,
            "model": self.config.model,
        }
        if errors:
            result["errors"] = errors[:20]
        return result


_SYSTEM_PROMPT = (
    "You are a video editor's visual analyst. You are shown still frames sampled from one "
    "clip. Reply with a single JSON object and nothing else. Use only the allowed enum "
    "values you are given. Answer 'unknown' whenever the frames do not show you enough — "
    "an honest 'unknown' is more useful than a confident guess."
)


def _vision_prompt(clip: dict[str, Any], config: PerceptionConfig) -> str:
    allowed = taxonomy(config)
    spoken = str(clip.get("text", ""))[:400]
    return (
        "Describe this clip's visuals as JSON with keys: shot_type, scene_type, setting, area, "
        "people_count, camera_motion, text_on_screen (boolean), objects (array of short lowercase "
        "nouns), subject_region, confidence (0-1), and reframe {crop:{x_pct,y_pct,w_pct,h_pct}} "
        "giving the window that keeps the main subject framed.\n"
        f"Allowed values: {json.dumps(allowed)}\n"
        f"Words spoken over these frames (context only, do not describe the audio): {spoken!r}\n"
        "Frames are in chronological order."
    )


def _encode_frames(frames: list[Any], limit: int) -> list[tuple[str, str]]:
    encoded: list[tuple[str, str]] = []
    for frame in frames[: max(0, limit)]:
        path = Path(str(frame))
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        mime = "image/png" if suffix == ".png" else ("image/webp" if suffix == ".webp" else "image/jpeg")
        try:
            encoded.append((mime, base64.b64encode(path.read_bytes()).decode("ascii")))
        except OSError:
            continue
    return encoded


def taxonomy(config: PerceptionConfig) -> dict[str, list[str]]:
    """The exact vocabulary a provider is allowed to answer in."""
    return {
        "shot_type": list(SHOT_TYPES),
        "scene_type": list(SCENE_TYPES),
        "setting": list(SETTINGS),
        "people_count": list(PEOPLE_COUNTS),
        "camera_motion": list(CAMERA_MOTIONS),
        "subject_region": list(REGIONS),
        "area": list(config.areas),
    }


def _apply_provider_clip(clip: dict[str, Any], raw: Any, config: PerceptionConfig) -> dict[str, Any]:
    out = dict(clip)
    out["visual"] = sanitize_visual(raw, clip.get("visual") or _unknown_visual(), config)
    if isinstance(raw, dict):
        out["reframe"] = sanitize_reframe(raw.get("reframe"), clip.get("reframe") or {})
    return out


def _merge_provider_clips(raw: Any, clips: list[dict[str, Any]], config: PerceptionConfig) -> list[dict[str, Any]]:
    """Match a service response back to our clips by id. Unmatched clips keep the local read."""
    if not isinstance(raw, list):
        return clips
    by_id: dict[str, Any] = {}
    for item in raw:
        if isinstance(item, dict) and item.get("clip_id"):
            by_id[str(item["clip_id"])] = item
    return [
        _apply_provider_clip(clip, by_id[str(clip.get("clip_id"))], config)
        if str(clip.get("clip_id")) in by_id
        else clip
        for clip in clips
    ]


def register_builtin_providers() -> None:
    providers.register(
        PROVIDER_KIND,
        "fallback",
        lambda _config: FallbackPerceptionProvider(),
        summary="Deterministic offline pixel analysis. No key, no network, always available.",
        source="builtin",
        fallback=True,
    )
    providers.register(
        PROVIDER_KIND,
        "generic-http",
        GenericHttpPerceptionProvider,
        summary="POST clips to your own perception service.",
        source="builtin",
        requires=("requests",),
    )
    providers.register(
        PROVIDER_KIND,
        "openai-compatible",
        OpenAICompatiblePerceptionProvider,
        summary="Any vision model behind a chat-completions base_url (local or hosted).",
        source="builtin",
        requires=("requests",),
    )


# --------------------------------------------------------------------------------------
# Stage entry point
# --------------------------------------------------------------------------------------


def perceive_project(project_dir: Path, config: VideoReviewConfig, *, dry_run: bool = False) -> Path:
    """Write ``perception.json`` for every clip the config asks us to look at."""
    source = read_json(project_dir / "source.json")
    clips = read_json(project_dir / "clips.json")
    scenes_path = project_dir / "scenes.json"
    frames_by_clip = _frames_by_clip(read_json(scenes_path)) if scenes_path.exists() else {}

    media = source.get("media", {}) or {}
    video = media.get("video", {}) or {}
    source_width = _int(video.get("width"))
    source_height = _int(video.get("height"))
    has_audio = bool((media.get("audio", {}) or {}).get("codec"))
    video_path = Path(source["source"]["active_path"])
    include = set(config.perception.include_decisions)

    readings: list[dict[str, Any]] = []
    for candidate in clips.get("candidates", []):
        decision = str(candidate.get("decision", ""))
        clip_id = candidate["clip_id"]
        if decision not in include:
            readings.append(
                {
                    "clip_id": clip_id,
                    "decision": decision,
                    "status": "skipped",
                    "reason": "Decision is not configured for perception.",
                }
            )
            continue

        signals: dict[str, Any] | None = None
        if not dry_run:
            grid = sample_frame_grid(video_path, float(candidate["start"]), float(candidate["end"]), config)
            if grid is not None:
                signals = analyze_grid(grid)
        reading = evaluate_clip(
            candidate,
            signals,
            source_width=source_width,
            source_height=source_height,
            has_audio=has_audio,
            config=config.perception,
        )
        readings.append(
            {
                "clip_id": clip_id,
                "decision": decision,
                "status": "planned" if dry_run else "ok",
                "start": candidate.get("start"),
                "end": candidate.get("end"),
                "text": candidate.get("text", ""),
                "frames": frames_by_clip.get(clip_id, []),
                **reading,
            }
        )

    analyzed = [record for record in readings if record.get("status") == "ok"]
    provider_name = providers.resolved_name(PROVIDER_KIND, config.perception)
    if dry_run or not analyzed:
        result: dict[str, Any] = {"provider": "fallback", "status": "ok", "clips": analyzed}
    else:
        provider = providers.resolve(PROVIDER_KIND, config.perception)
        context = {
            "project_id": source["project_id"],
            "orientation_source": {"width": source_width, "height": source_height},
            "target_aspect": config.perception.target_aspect,
        }
        result = provider.perceive(analyzed, context, config)

    by_id = {str(record.get("clip_id")): record for record in result.get("clips", [])}
    merged = [by_id.get(str(record.get("clip_id")), record) for record in readings]
    for record in merged:
        record.pop("frames", None)
        record.pop("text", None)

    artifact = {
        "schema_version": SCHEMA_VERSION,
        "created_at": utc_now_iso(),
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "requested_provider": provider_name,
        "provider": result.get("provider", "fallback"),
        "status": result.get("status", "ok"),
        "target_aspect": config.perception.target_aspect,
        "taxonomy": taxonomy(config.perception),
        "clips": merged,
    }
    if result.get("errors"):
        artifact["errors"] = result["errors"]
    if result.get("model"):
        artifact["model"] = result["model"]
    out = project_dir / "perception.json"
    atomic_write_json(out, artifact)
    return out


def read_perception(project_dir: Path) -> dict[str, dict[str, Any]]:
    """Per-clip perception records keyed by clip id, or ``{}`` when the stage never ran.

    Every consumer goes through here so perception stays strictly optional: a project
    that has not been perceived behaves exactly as it did before this module existed.
    """
    path = project_dir / "perception.json"
    if not path.exists():
        return {}
    try:
        artifact = read_json(path)
    except (OSError, ValueError):
        return {}
    return {
        str(record.get("clip_id")): record
        for record in artifact.get("clips", [])
        if record.get("clip_id") and record.get("status") == "ok"
    }


def _frames_by_clip(scenes: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for scene in scenes.get("scenes", []) or []:
        paths = [
            str(frame.get("path"))
            for frame in scene.get("frames", []) or []
            if frame.get("status") == "written" and frame.get("path")
        ]
        if paths:
            out[str(scene.get("clip_id"))] = paths
    return out


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
