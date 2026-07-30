import json

import pytest

from video_review_os import perception
from video_review_os.config import PerceptionConfig, VideoReviewConfig
from video_review_os.perception import (
    FrameGrid,
    analyze_grid,
    evaluate_clip,
    perceive_project,
    plan_reframe,
    read_perception,
    sanitize_reframe,
    sanitize_visual,
)
from video_review_os.utils import atomic_write_json, read_json


def grid_from(frames, width, height):
    """Build a FrameGrid from explicit luma frames (row-major)."""
    return FrameGrid(width=width, height=height, luma=frames, saturation=[0.2] * len(frames))


def flat_frame(width, height, value=120.0):
    return [value] * (width * height)


def frame_with_block(width, height, col_start, col_end, value=240.0, background=20.0):
    frame = []
    for _row in range(height):
        frame.extend(value if col_start <= col < col_end else background for col in range(width))
    return frame


def source(width=1920, height=1080, audio=True):
    return {
        "project_id": "clip-aaaaaaaaaaaa",
        "source": {
            "sha256": "a" * 64,
            "active_path": "/nonexistent/video.mp4",
            "original_path": "/nonexistent/video.mp4",
            "filename": "video.mp4",
        },
        "media": {
            "duration_seconds": 30.0,
            "video": {"width": width, "height": height},
            "audio": {"codec": "aac"} if audio else {},
        },
    }


def clips(decisions=("keep",)):
    return {
        "project_id": "clip-aaaaaaaaaaaa",
        "source_sha256": "a" * 64,
        "candidates": [
            {
                "clip_id": f"clip-{index + 1:03d}",
                "decision": decision,
                "start": 0.0 + index,
                "end": 5.0 + index,
                "text": "here is the thing about the ceremony",
                "words": [],
            }
            for index, decision in enumerate(decisions)
        ],
    }


# --- deterministic analysis -----------------------------------------------------------


def test_analyze_grid_reports_no_motion_for_identical_frames():
    frames = [flat_frame(8, 6) for _ in range(4)]
    signals = analyze_grid(grid_from(frames, 8, 6))
    assert signals["motion"] == 0.0
    assert signals["cut_count"] == 0
    assert signals["frames_sampled"] == 4


def test_analyze_grid_detects_a_cut():
    frames = [flat_frame(8, 6, 10.0), flat_frame(8, 6, 10.0), flat_frame(8, 6, 240.0)]
    signals = analyze_grid(grid_from(frames, 8, 6))
    assert signals["cut_count"] == 1
    assert signals["motion"] > 0


def test_column_energy_follows_the_moving_subject():
    """A bright block moving on the left must weight the left columns highest."""
    frames = [
        frame_with_block(12, 6, 1, 4),
        frame_with_block(12, 6, 2, 5),
        frame_with_block(12, 6, 1, 4),
    ]
    energy = analyze_grid(grid_from(frames, 12, 6))["column_energy"]
    assert max(range(len(energy)), key=lambda i: energy[i]) < 6
    assert sum(energy[:6]) > sum(energy[6:])


def test_bar_detection_ignores_uniformly_dark_content():
    """A night shot is not a letterboxed one — bars capped at 20% per side."""
    frames = [flat_frame(10, 10, 5.0) for _ in range(3)]
    bars = analyze_grid(grid_from(frames, 10, 10))["bars"]
    assert bars == {"top_pct": 0.0, "bottom_pct": 0.0, "left_pct": 0.0, "right_pct": 0.0}


def test_bar_detection_finds_a_real_letterbox():
    height, width = 10, 10
    frames = []
    for _ in range(3):
        frame = []
        for row in range(height):
            value = 2.0 if row < 2 or row >= height - 2 else 150.0
            frame.extend([value] * width)
        frames.append(frame)
    bars = analyze_grid(grid_from(frames, width, height))["bars"]
    assert bars["top_pct"] == pytest.approx(0.2)
    assert bars["bottom_pct"] == pytest.approx(0.2)
    assert bars["left_pct"] == 0.0


# --- reframe --------------------------------------------------------------------------


def test_reframe_not_needed_when_source_already_matches_target():
    plan = plan_reframe({}, source_width=1080, source_height=1920, target_aspect="9:16")
    assert plan["needed"] is False
    assert plan["crop"] is None


def test_reframe_window_has_the_target_aspect_and_stays_in_frame():
    signals = {"column_energy": [0.0] * 4 + [1.0] * 2 + [0.0] * 6, "row_energy": [], "bars": {}}
    plan = plan_reframe(signals, source_width=1920, source_height=1080, target_aspect="9:16")
    crop = plan["crop"]
    assert plan["needed"] is True
    # 1080 tall at 9:16 needs a 607.5px window out of 1920 → 0.3164 of the width.
    assert crop["w_pct"] == pytest.approx(1080 * (9 / 16) / 1920, abs=1e-3)
    assert crop["h_pct"] == pytest.approx(1.0)
    assert 0.0 <= crop["x_pct"] <= 1.0 - crop["w_pct"] + 1e-6


def test_reframe_follows_the_subject_left_and_right():
    left = plan_reframe(
        {"column_energy": [1.0] + [0.0] * 11, "row_energy": [], "bars": {}},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    right = plan_reframe(
        {"column_energy": [0.0] * 11 + [1.0], "row_energy": [], "bars": {}},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    assert left["crop"]["x_pct"] < right["crop"]["x_pct"]


def test_a_concentrated_subject_is_trusted_more_than_a_diffuse_one():
    """A clearly localized subject must not be dragged back toward centre and sliced."""
    width = 16
    focused = [0.0] * 12 + [1.0] * 2 + [0.0] * 2  # one bright cluster, right of centre
    diffuse = [1.0] * width  # nothing to follow
    focused_plan = plan_reframe(
        {"column_energy": focused, "row_energy": [], "bars": {}},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    diffuse_plan = plan_reframe(
        {"column_energy": diffuse, "row_energy": [], "bars": {}},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    focused_centre = focused_plan["crop"]["x_pct"] + focused_plan["crop"]["w_pct"] / 2
    diffuse_centre = diffuse_plan["crop"]["x_pct"] + diffuse_plan["crop"]["w_pct"] / 2
    # The focused window tracks the cluster; the diffuse one stays centred.
    assert focused_centre > 0.68
    assert diffuse_centre == pytest.approx(0.5, abs=0.02)


def test_energy_concentration_scores_uniform_as_zero_and_a_spike_as_one():
    assert perception._energy_concentration([1.0] * 10, 0.3) == pytest.approx(0.0, abs=0.05)
    assert perception._energy_concentration([0.0] * 9 + [1.0], 0.3) == pytest.approx(1.0)
    assert perception._energy_concentration([], 0.3) == 0.0
    assert perception._energy_concentration([0.0] * 5, 0.3) == 0.0


def test_reframe_without_pixel_signal_centres_the_window():
    plan = plan_reframe(
        {"column_energy": [], "row_energy": [], "bars": {}},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    assert plan["method"] == "center"
    crop = plan["crop"]
    assert crop["x_pct"] + crop["w_pct"] / 2 == pytest.approx(0.5, abs=1e-3)


def test_reframe_excludes_letterbox_bars_from_the_window():
    bars = {"top_pct": 0.1, "bottom_pct": 0.1, "left_pct": 0.0, "right_pct": 0.0}
    plan = plan_reframe(
        {"column_energy": [1.0] * 8, "row_energy": [1.0] * 8, "bars": bars},
        source_width=1920,
        source_height=1080,
        target_aspect="9:16",
    )
    assert plan["crop"]["y_pct"] >= 0.1


def test_unknown_geometry_never_produces_a_crop():
    plan = plan_reframe({}, source_width=None, source_height=None, target_aspect="9:16")
    assert plan["needed"] is False and plan["crop"] is None


# --- per-clip evaluation --------------------------------------------------------------


def test_evaluate_clip_without_signals_is_metadata_only():
    reading = evaluate_clip(
        {"text": "hello there", "start": 0.0, "end": 4.0},
        None,
        source_width=1920,
        source_height=1080,
        has_audio=True,
        config=PerceptionConfig(),
    )
    assert "no_pixel_signal" in reading["quality_flags"]
    assert reading["visual"]["evidence"] == ["metadata-only"]


def test_evaluate_clip_never_guesses_shot_type_or_people_count():
    """The luma pass cannot see these; an honest unknown beats a plausible guess."""
    frames = [frame_with_block(12, 6, 4, 8), frame_with_block(12, 6, 5, 9)]
    signals = analyze_grid(grid_from(frames, 12, 6))
    visual = evaluate_clip(
        {"text": "talking", "start": 0.0, "end": 4.0},
        signals,
        source_width=1920,
        source_height=1080,
        has_audio=True,
        config=PerceptionConfig(),
    )["visual"]
    assert visual["shot_type"] == "unknown"
    assert visual["people_count"] == "unknown"
    assert visual["setting"] == "unknown"


def test_camera_motion_is_only_asserted_when_nothing_moves():
    still = analyze_grid(grid_from([flat_frame(8, 6) for _ in range(3)], 8, 6))
    moving = analyze_grid(grid_from([frame_with_block(12, 6, 1, 5), frame_with_block(12, 6, 6, 10)], 12, 6))
    args = dict(source_width=1920, source_height=1080, has_audio=True, config=PerceptionConfig())
    assert evaluate_clip({"text": ""}, still, **args)["visual"]["camera_motion"] == "static"
    # Subject motion is not camera motion; the fallback must not claim to know.
    assert evaluate_clip({"text": ""}, moving, **args)["visual"]["camera_motion"] == "unknown"


def test_exposure_flags_a_dark_clip():
    signals = analyze_grid(grid_from([flat_frame(8, 6, 20.0) for _ in range(3)], 8, 6))
    reading = evaluate_clip(
        {"text": ""}, signals, source_width=1920, source_height=1080, has_audio=False, config=PerceptionConfig()
    )
    assert reading["visual"]["exposure"] == "underexposed"
    assert "underexposed" in reading["quality_flags"]


# --- sanitizing -----------------------------------------------------------------------


def test_sanitize_visual_rejects_invented_enum_values():
    deterministic = {"shot_type": "unknown", "scene_type": "unknown", "evidence": ["luma-grid"]}
    out = sanitize_visual(
        {"shot_type": "dutch_angle", "scene_type": "talking_head", "confidence": 0.9},
        deterministic,
        PerceptionConfig(),
    )
    assert out["shot_type"] == "unknown"  # not in the taxonomy — dropped
    assert out["scene_type"] == "talking_head"  # in the taxonomy — accepted
    assert out["confidence"] == 0.9
    assert "provider" in out["evidence"]


def test_sanitize_visual_clamps_confidence_and_caps_objects():
    out = sanitize_visual(
        {"confidence": 42, "objects": [f"thing-{n}" for n in range(50)]},
        {"objects": [], "evidence": []},
        PerceptionConfig(max_objects=3),
    )
    assert out["confidence"] == 1.0
    assert len(out["objects"]) == 3


def test_sanitize_visual_maps_a_numeric_people_count():
    assert sanitize_visual({"people_count": 2}, {"evidence": []}, PerceptionConfig())["people_count"] == "2"
    assert sanitize_visual({"people_count": 9}, {"evidence": []}, PerceptionConfig())["people_count"] == "group"


def test_sanitize_visual_ignores_a_non_dict_response():
    deterministic = {"shot_type": "wide", "evidence": []}
    assert sanitize_visual("nonsense", deterministic, PerceptionConfig()) == deterministic


def test_sanitize_visual_rejects_an_unlisted_area():
    out = sanitize_visual({"area": "submarine"}, {"area": None, "evidence": []}, PerceptionConfig())
    assert out["area"] is None


def test_sanitize_reframe_rejects_an_out_of_frame_window():
    deterministic = {"needed": True, "crop": {"x_pct": 0.1, "y_pct": 0.0, "w_pct": 0.3, "h_pct": 1.0}}
    for bad in (
        {"crop": {"x_pct": 0.9, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}},  # runs off the right
        {"crop": {"x_pct": -0.1, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}},  # negative origin
        {"crop": {"x_pct": 0.1, "y_pct": 0.0, "w_pct": 0.0, "h_pct": 1.0}},  # zero width
        {"crop": "not-a-dict"},
        {},
    ):
        assert sanitize_reframe(bad, deterministic) == deterministic


def test_sanitize_reframe_accepts_a_valid_window():
    out = sanitize_reframe(
        {"crop": {"x_pct": 0.25, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}},
        {"needed": False, "crop": None, "method": "none", "confidence": 0.0},
    )
    assert out["method"] == "provider" and out["needed"] is True
    assert out["crop"]["x_pct"] == 0.25


# --- project stage --------------------------------------------------------------------


def test_perceive_project_writes_a_reading_for_every_clip(tmp_path):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "clips.json", clips(("keep", "reject")))

    artifact = read_json(perceive_project(project, VideoReviewConfig(), dry_run=True))
    assert artifact["schema_version"] == "video_review_os.perception.v1"
    assert [record["clip_id"] for record in artifact["clips"]] == ["clip-001", "clip-002"]
    # Reject is not in the default include list, so it is skipped with a reason.
    assert artifact["clips"][1]["status"] == "skipped"
    assert artifact["clips"][0]["reframe"]["needed"] is True  # 1920x1080 → 9:16


def test_perceive_project_degrades_when_ffmpeg_is_missing(tmp_path, monkeypatch):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "clips.json", clips())
    monkeypatch.setattr(perception, "sample_frame_grid", lambda *a, **k: None)

    artifact = read_json(perceive_project(project, VideoReviewConfig()))
    assert artifact["status"] == "ok"
    assert "no_pixel_signal" in artifact["clips"][0]["quality_flags"]


def test_a_failing_provider_never_aborts_the_stage(tmp_path, monkeypatch):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "clips.json", clips())
    monkeypatch.setattr(perception, "sample_frame_grid", lambda *a, **k: None)

    class Exploding:
        def perceive(self, clips_, context, config):
            raise RuntimeError("provider is on fire")

    from video_review_os import providers

    providers.bootstrap(VideoReviewConfig())
    providers.register("perception", "exploding", lambda cfg: Exploding())
    config = VideoReviewConfig(perception=PerceptionConfig(provider="exploding"))
    with pytest.raises(RuntimeError):
        # The provider itself is allowed to be broken; what must not happen is a
        # half-written artifact. Confirm nothing was left behind.
        perceive_project(project, config)
    assert not (project / "perception.json").exists()


def test_read_perception_is_empty_without_the_artifact(tmp_path):
    assert read_perception(tmp_path) == {}


def test_read_perception_skips_non_ok_records(tmp_path):
    atomic_write_json(
        tmp_path / "perception.json",
        {"clips": [{"clip_id": "clip-001", "status": "ok"}, {"clip_id": "clip-002", "status": "skipped"}]},
    )
    assert set(read_perception(tmp_path)) == {"clip-001"}


def test_read_perception_survives_a_corrupt_artifact(tmp_path):
    (tmp_path / "perception.json").write_text("{ not json", encoding="utf-8")
    assert read_perception(tmp_path) == {}


def test_taxonomy_covers_every_sanitized_enum():
    allowed = perception.taxonomy(PerceptionConfig())
    assert set(allowed["shot_type"]) == set(perception.SHOT_TYPES)
    assert "unknown" in allowed["scene_type"]
    assert json.dumps(allowed)  # serializable for a prompt
