from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .utils import atomic_write_text


@dataclass(frozen=True)
class PathsConfig:
    watch_dir: Path = Path("raw")
    projects_dir: Path = Path("projects")
    dashboard_dir: Path = Path("dashboard")
    library_dir: Path = Path("library")


@dataclass(frozen=True)
class MediaConfig:
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    copy_source_to_project: bool = False


@dataclass(frozen=True)
class TranscriptionConfig:
    provider: str = "fallback"
    model: str = "base"
    language: str | None = None
    device: str = "cpu"
    compute_type: str = "int8"
    hosted_endpoint_env: str = "VIDEO_REVIEW_TRANSCRIBE_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_TRANSCRIBE_API_KEY"


@dataclass(frozen=True)
class DiarizationConfig:
    provider: str = "none"  # none, generic-http
    hosted_endpoint_env: str = "VIDEO_REVIEW_DIARIZE_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_DIARIZE_API_KEY"


@dataclass(frozen=True)
class GateConfig:
    keep_threshold: int = 80
    trim_threshold: int = 65
    review_threshold: int = 45
    min_clip_seconds: float = 12.0
    ideal_min_seconds: float = 18.0
    max_clip_seconds: float = 90.0
    awkward_pause_seconds: float = 2.2
    opening_word_window: int = 8


@dataclass(frozen=True)
class CopyConfig:
    provider: str = "fallback"
    hosted_endpoint_env: str = "VIDEO_REVIEW_COPY_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_COPY_API_KEY"


@dataclass(frozen=True)
class PluginsConfig:
    """Third-party provider discovery. See ``providers.py``."""

    modules: tuple[str, ...] = ()  # import paths registered at startup
    use_entry_points: bool = True  # honour installed `video_review_os.providers` entry points


@dataclass(frozen=True)
class PerceptionConfig:
    """Visual perception — reads the picture, not the words.

    ``provider`` names a registered implementation; nothing here is vendor-specific.
    ``base_url_env``/``model`` drive the openai-compatible provider, which is equally
    happy pointed at a local runtime or any hosted vision model.
    """

    provider: str = "fallback"
    include_decisions: tuple[str, ...] = ("keep", "trim", "review")
    target_aspect: str = "9:16"
    # Deterministic sampling budget. Small on purpose: signal, not fidelity.
    sample_fps: float = 4.0
    sample_width: int = 48
    sample_height: int = 27
    max_frames: int = 48
    sample_timeout_seconds: float = 60.0
    # Hosted provider knobs.
    base_url_env: str = "VIDEO_REVIEW_VISION_BASE_URL"
    api_key_env: str = "VIDEO_REVIEW_VISION_API_KEY"
    model: str = ""
    max_frames_per_clip: int = 3
    timeout_seconds: float = 120.0
    hosted_endpoint_env: str = "VIDEO_REVIEW_PERCEPTION_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_PERCEPTION_API_KEY"
    # Free-ish labels are sanitized against this list so tags stay filterable.
    areas: tuple[str, ...] = (
        "office",
        "studio",
        "venue",
        "stage",
        "dance_floor",
        "outside",
        "vehicle",
        "home",
        "kitchen",
        "gym",
        "retail",
    )
    max_objects: int = 8


@dataclass(frozen=True)
class CaptionConfig:
    """Caption timing follows subtitle practice, not vibes.

    ``max_reading_cps`` (characters per second) is the accessibility constraint that
    actually governs legibility; ``min_seconds`` stops one-word cues from flashing.
    ``max_lines``/``max_chars_per_line`` keep a cue inside the safe area on a phone.
    """

    max_chars: int = 42
    max_seconds: float = 3.5
    min_seconds: float = 1.0
    max_lines: int = 2
    max_chars_per_line: int = 21
    max_reading_cps: float = 17.0
    break_on_clauses: bool = True
    include_decisions: tuple[str, ...] = ("keep", "trim", "review")


@dataclass(frozen=True)
class SceneConfig:
    frames_per_clip: int = 3
    image_extension: str = "jpg"
    include_decisions: tuple[str, ...] = ("keep", "trim", "review")


@dataclass(frozen=True)
class VisualConfig:
    thumbnail_width: int = 1280
    thumbnail_height: int = 720
    scene_card_width: int = 1080
    scene_card_height: int = 1920
    brand_accent: str = "#2563eb"
    background: str = "#111827"
    text_color: str = "#ffffff"
    mascot_image_path: Path | None = None
    logo_image_path: Path | None = None
    include_decisions: tuple[str, ...] = ("keep", "trim", "review")


@dataclass(frozen=True)
class TaggingConfig:
    provider: str = "fallback"
    hosted_endpoint_env: str = "VIDEO_REVIEW_TAG_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_TAG_API_KEY"
    roster: tuple[str, ...] = ()  # performer names to match in filename/transcript
    venues: tuple[str, ...] = ()  # venue names to match in filename/transcript
    buckets: tuple[str, ...] = (
        "broll_trending",
        "real_gfa",
        "direct_camera",
        "broll_own_audio",
        "broll_no_text_trending",
    )
    default_bucket: str = "broll_trending"
    max_topics: int = 6  # per-clip keyword topics in the v2 record


@dataclass(frozen=True)
class StoryboardConfig:
    provider: str = "fallback"
    hosted_endpoint_env: str = "VIDEO_REVIEW_STORYBOARD_ENDPOINT"
    hosted_api_key_env: str = "VIDEO_REVIEW_STORYBOARD_API_KEY"


@dataclass(frozen=True)
class AssemblyConfig:
    include_decisions: tuple[str, ...] = ("keep", "trim", "review")
    apply_repair_ops: bool = True
    combine: bool = True
    max_segments: int = 12
    max_total_seconds: float = 60.0
    title_card_position: str = "tail"  # head | tail | none — hook-first keeps content up front
    width: int = 1080
    height: int = 1920
    fps: int = 30
    # blur | crop | pad | subject — how source aspect maps into the target frame.
    # "subject" uses the perception reframe window and falls back to blur without one.
    fit_mode: str = "blur"
    card_background: str = "#111827"
    card_text_color: str = "#ffffff"
    card_font_path: str = ""
    card_font_size: int = 72
    card_seconds: float = 1.6
    min_segment_seconds: float = 0.4
    loudness_lufs: float = -14.0
    music_path: str = ""
    music_volume: float = 0.12
    silence_min_seconds: float = 0.6
    silence_noise: str = "-30dB"
    caption_style: str = (
        "FontName=Arial,FontSize=16,Bold=1,Outline=3,Shadow=0,Alignment=2,MarginV=120,"
        "PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&"
    )


@dataclass(frozen=True)
class RenderConfig:
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    preset: str = "veryfast"
    crf: int = 23
    default_decisions: tuple[str, ...] = ("keep",)


@dataclass(frozen=True)
class VideoReviewConfig:
    paths: PathsConfig = field(default_factory=PathsConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    diarization: DiarizationConfig = field(default_factory=DiarizationConfig)
    gate: GateConfig = field(default_factory=GateConfig)
    copy: CopyConfig = field(default_factory=CopyConfig)
    tagging: TaggingConfig = field(default_factory=TaggingConfig)
    perception: PerceptionConfig = field(default_factory=PerceptionConfig)
    captions: CaptionConfig = field(default_factory=CaptionConfig)
    scenes: SceneConfig = field(default_factory=SceneConfig)
    visuals: VisualConfig = field(default_factory=VisualConfig)
    storyboard: StoryboardConfig = field(default_factory=StoryboardConfig)
    assembly: AssemblyConfig = field(default_factory=AssemblyConfig)
    render: RenderConfig = field(default_factory=RenderConfig)

    @classmethod
    def from_file(cls, path: Path | None) -> "VideoReviewConfig":
        if path is None:
            return cls()
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        base = path.parent
        return cls(
            paths=_paths_config(raw.get("paths", {}), base),
            media=_section(MediaConfig, raw.get("media", {})),
            plugins=_tuple_section(PluginsConfig, raw.get("plugins", {}), ("modules",)),
            transcription=_section(TranscriptionConfig, raw.get("transcription", {})),
            diarization=_section(DiarizationConfig, raw.get("diarization", {})),
            gate=_section(GateConfig, raw.get("quality_gate", {})),
            copy=_section(CopyConfig, raw.get("copy", {})),
            tagging=_tagging_config(raw.get("tagging", {})),
            perception=_tuple_section(
                PerceptionConfig, raw.get("perception", {}), ("include_decisions", "areas")
            ),
            captions=_caption_config(raw.get("captions", {})),
            scenes=_scene_config(raw.get("scenes", {})),
            visuals=_visual_config(raw.get("visuals", {}), base),
            storyboard=_section(StoryboardConfig, raw.get("storyboard", {})),
            assembly=_assembly_config(raw.get("assembly", {})),
            render=_render_config(raw.get("render", {})),
        )


def _section(cls: type[Any], values: dict[str, Any]) -> Any:
    allowed = cls.__dataclass_fields__.keys()  # type: ignore[attr-defined]
    clean = {key: value for key, value in values.items() if key in allowed}
    return cls(**clean)


def _tuple_section(cls: type[Any], values: dict[str, Any], tuple_keys: tuple[str, ...]) -> Any:
    """Build a dataclass whose TOML lists must land as tuples (frozen configs stay hashable)."""
    defaults = cls()
    scalars = {key: value for key, value in values.items() if key not in tuple_keys}
    config = _section(cls, scalars)
    overrides = {
        key: tuple(values[key]) for key in tuple_keys if isinstance(values.get(key), (list, tuple))
    }
    return replace(config, **overrides) if overrides else config


def _paths_config(values: dict[str, Any], base: Path) -> PathsConfig:
    def path_value(name: str, default: str) -> Path:
        raw = values.get(name, default)
        path = Path(os.path.expandvars(str(raw))).expanduser()
        return path if path.is_absolute() else base / path

    return PathsConfig(
        watch_dir=path_value("watch_dir", "raw"),
        projects_dir=path_value("projects_dir", "projects"),
        dashboard_dir=path_value("dashboard_dir", "dashboard"),
        library_dir=path_value("library_dir", "library"),
    )


def _render_config(values: dict[str, Any]) -> RenderConfig:
    defaults = RenderConfig()
    decisions = values.get("default_decisions", list(defaults.default_decisions))
    clean = {key: value for key, value in values.items() if key != "default_decisions"}
    config = _section(RenderConfig, clean)
    return RenderConfig(
        video_codec=config.video_codec,
        audio_codec=config.audio_codec,
        preset=config.preset,
        crf=config.crf,
        default_decisions=tuple(decisions),
    )


def _tagging_config(values: dict[str, Any]) -> TaggingConfig:
    defaults = TaggingConfig()
    tuple_keys = {"roster", "venues", "buckets"}
    clean = {key: value for key, value in values.items() if key not in tuple_keys}
    config = _section(TaggingConfig, clean)
    return replace(
        config,
        roster=tuple(values.get("roster", defaults.roster)),
        venues=tuple(values.get("venues", defaults.venues)),
        buckets=tuple(values.get("buckets", defaults.buckets)),
    )


def _caption_config(values: dict[str, Any]) -> CaptionConfig:
    return _tuple_section(CaptionConfig, values, ("include_decisions",))


def _assembly_config(values: dict[str, Any]) -> AssemblyConfig:
    include_decisions = values.get("include_decisions")
    clean = {key: value for key, value in values.items() if key != "include_decisions"}
    config = _section(AssemblyConfig, clean)
    if include_decisions is not None:
        config = replace(config, include_decisions=tuple(include_decisions))
    return config


def _scene_config(values: dict[str, Any]) -> SceneConfig:
    defaults = SceneConfig()
    include_decisions = values.get("include_decisions", list(defaults.include_decisions))
    clean = {key: value for key, value in values.items() if key != "include_decisions"}
    config = _section(SceneConfig, clean)
    return SceneConfig(
        frames_per_clip=config.frames_per_clip,
        image_extension=config.image_extension,
        include_decisions=tuple(include_decisions),
    )


def _visual_config(values: dict[str, Any], base: Path) -> VisualConfig:
    defaults = VisualConfig()
    include_decisions = values.get("include_decisions", list(defaults.include_decisions))
    clean = {
        key: value
        for key, value in values.items()
        if key not in {"include_decisions", "mascot_image_path", "logo_image_path"}
    }
    config = _section(VisualConfig, clean)

    def optional_path(name: str) -> Path | None:
        raw = values.get(name)
        if raw is None or str(raw).strip() == "":
            return None
        path = Path(os.path.expandvars(str(raw))).expanduser()
        return path if path.is_absolute() else base / path

    return VisualConfig(
        thumbnail_width=config.thumbnail_width,
        thumbnail_height=config.thumbnail_height,
        scene_card_width=config.scene_card_width,
        scene_card_height=config.scene_card_height,
        brand_accent=config.brand_accent,
        background=config.background,
        text_color=config.text_color,
        mascot_image_path=optional_path("mascot_image_path"),
        logo_image_path=optional_path("logo_image_path"),
        include_decisions=tuple(include_decisions),
    )


EXAMPLE_CONFIG = """# Video Review OS local config.
# All paths are local. Keep secrets in environment variables, not this file.

[paths]
watch_dir = "./raw"
projects_dir = "./projects"
dashboard_dir = "./dashboard"
library_dir = "./library"

[media]
ffmpeg_path = "ffmpeg"
ffprobe_path = "ffprobe"
copy_source_to_project = false

[plugins]
# Third-party providers. Each module is imported at startup; anything it registers
# (via video_review_os.providers.register) becomes selectable by name below.
# Installed packages can also advertise a "video_review_os.providers" entry point.
# Run `video-review-os providers` to see everything currently selectable.
modules = []
use_entry_points = true

[transcription]
# Options: fallback, whisper, faster-whisper, generic-http
provider = "fallback"
model = "base"
language = ""
device = "cpu"
compute_type = "int8"
hosted_endpoint_env = "VIDEO_REVIEW_TRANSCRIBE_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_TRANSCRIBE_API_KEY"

[diarization]
# Optional per-word speaker metadata (issue #14). Options: none, generic-http.
# Existing transcripts without diarization remain valid either way.
provider = "none"
hosted_endpoint_env = "VIDEO_REVIEW_DIARIZE_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_DIARIZE_API_KEY"

[quality_gate]
keep_threshold = 80
trim_threshold = 65
review_threshold = 45
min_clip_seconds = 12.0
ideal_min_seconds = 18.0
max_clip_seconds = 90.0
awkward_pause_seconds = 2.2
opening_word_window = 8

[copy]
# Options: fallback, generic-http
provider = "fallback"
hosted_endpoint_env = "VIDEO_REVIEW_COPY_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_COPY_API_KEY"

[tagging]
# Content tag record per source video (event/performer/venue/energy/orientation/bucket).
# Auto-tags are a deterministic first pass; inspect and refine them.
# Options: fallback (heuristics), generic-http (your own LLM endpoint).
provider = "fallback"
hosted_endpoint_env = "VIDEO_REVIEW_TAG_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_TAG_API_KEY"
# Names matched (whole-word) in filename + transcript to fill performer/venue.
roster = []
venues = []
# First-class content buckets. A clip never leaves the tagger without one.
buckets = ["broll_trending", "real_gfa", "direct_camera", "broll_own_audio", "broll_no_text_trending"]
default_bucket = "broll_trending"
# Per-clip keyword topics in the v2 record (source-level tags are unchanged from v1).
max_topics = 6

[perception]
# What the pixels say: shot/scene attributes, motion, exposure, and a subject-aware
# reframe window. No vendor is hardcoded — pick any registered provider.
#   fallback          deterministic, offline, dependency-free (default)
#   openai-compatible any vision model behind a chat-completions base_url
#   generic-http      your own perception service
provider = "fallback"
include_decisions = ["keep", "trim", "review"]
target_aspect = "9:16"
# Deterministic sampling budget — small grids, evenly spread across the clip.
sample_fps = 4.0
sample_width = 48
sample_height = 27
max_frames = 48
sample_timeout_seconds = 60.0
# For provider = "openai-compatible". Point base_url at anything that speaks the shape:
# a local runtime (Ollama/vLLM/LM Studio) or any hosted vision model. Model is a string.
base_url_env = "VIDEO_REVIEW_VISION_BASE_URL"
api_key_env = "VIDEO_REVIEW_VISION_API_KEY"
model = ""
max_frames_per_clip = 3
timeout_seconds = 120.0
# For provider = "generic-http".
hosted_endpoint_env = "VIDEO_REVIEW_PERCEPTION_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_PERCEPTION_API_KEY"
# Free-ish location labels are sanitized to this list so tags stay filterable.
areas = ["office", "studio", "venue", "stage", "dance_floor", "outside", "vehicle", "home", "kitchen", "gym", "retail"]
max_objects = 8

[captions]
max_chars = 42                 # hard ceiling for a whole cue
max_seconds = 3.5
min_seconds = 1.0              # no strobing one-word flashes
max_lines = 2                  # subtitle practice: never more than two lines on screen
max_chars_per_line = 21        # keeps a line inside the safe area on a phone
max_reading_cps = 17.0         # characters per second a viewer can comfortably read
break_on_clauses = true        # split at punctuation/conjunctions, not mid-phrase
include_decisions = ["keep", "trim", "review"]

[scenes]
frames_per_clip = 3
image_extension = "jpg"
include_decisions = ["keep", "trim", "review"]

[visuals]
thumbnail_width = 1280
thumbnail_height = 720
scene_card_width = 1080
scene_card_height = 1920
brand_accent = "#2563eb"
background = "#111827"
text_color = "#ffffff"
# Optional local brand assets. Leave blank for the generic open-source theme.
mascot_image_path = ""
logo_image_path = ""
include_decisions = ["keep", "trim", "review"]

[storyboard]
# Proposes how candidate clips become finished assemblies (repair + combine + reorder).
# Options: fallback (one assembly per non-reject clip), generic-http (your own LLM endpoint).
provider = "fallback"
hosted_endpoint_env = "VIDEO_REVIEW_STORYBOARD_ENDPOINT"
hosted_api_key_env = "VIDEO_REVIEW_STORYBOARD_API_KEY"

[assembly]
# Auto-generated edit drafts. Reject clips are never included. Default stays review-only.
include_decisions = ["keep", "trim", "review"]
apply_repair_ops = true
combine = true                 # merge mid-thought clips with their lead-in + adjacent short clips
max_segments = 12
max_total_seconds = 60.0       # platform target; longer assemblies are flagged and trimmed
title_card_position = "tail"   # head | tail | none — "tail" keeps the hook up front
width = 1080
height = 1920
fps = 30
# blur | crop | pad | subject. "subject" crops to the window perception picked for each
# clip (keeping the subject in frame) and falls back to blur for clips without one.
fit_mode = "blur"
card_background = "#111827"
card_text_color = "#ffffff"
# Font used to draw card text into the video. Leave blank to auto-detect a system font;
# if none is found the card renders as a clean color slate (text still lives in the SVG sidecar).
card_font_path = ""
card_font_size = 72
card_seconds = 1.6
min_segment_seconds = 0.4
loudness_lufs = -14.0          # normalize the final mix (EBU R128)
music_path = ""                # optional background music bed, ducked under the voice
music_volume = 0.12
silence_min_seconds = 0.6      # waveform dead-air longer than this is dropped
silence_noise = "-30dB"
caption_style = "FontName=Arial,FontSize=16,Bold=1,Outline=3,Shadow=0,Alignment=2,MarginV=120,PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&"

[render]
video_codec = "libx264"
audio_codec = "aac"
preset = "veryfast"
crf = 23
default_decisions = ["keep"]
"""


def write_example_config(path: Path) -> None:
    atomic_write_text(path, EXAMPLE_CONFIG)
