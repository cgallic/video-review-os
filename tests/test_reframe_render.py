"""fit_mode = "subject": the perception window reaching the actual filtergraph."""

import pytest

from video_review_os.assembly import assembly_signature, build_assemblies
from video_review_os.config import AssemblyConfig, VideoReviewConfig
from video_review_os.render import _build_assembly_filtergraph, _subject_crop, plan_assembly_render
from video_review_os.utils import atomic_write_json, read_json

WINDOW = {"x_pct": 0.25, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}


def segment(reframe=None):
    seg = {
        "kind": "source",
        "source_sha256": "a" * 64,
        "start": 0.0,
        "end": 4.0,
        "duration": 4.0,
        "from_clip_id": "clip-001",
        "intermediate": "/tmp/seg-001.mp4",
    }
    if reframe is not None:
        seg["reframe"] = reframe
    return seg


def plan(segments):
    return {"segments": segments, "source_has_audio": True, "output_path": "/tmp/out.mp4"}


def config(fit_mode="subject"):
    return VideoReviewConfig(assembly=AssemblyConfig(fit_mode=fit_mode))


# --- crop expression ------------------------------------------------------------------


def test_subject_crop_builds_a_resolution_independent_expression():
    assert _subject_crop(segment({"crop": WINDOW})) == "iw*0.5000:ih*1.0000:iw*0.2500:ih*0.0000"


def test_subject_crop_is_none_without_a_window():
    assert _subject_crop(segment()) is None
    assert _subject_crop(None) is None
    assert _subject_crop(segment({"crop": None})) is None


def test_subject_crop_rejects_a_window_that_leaves_the_frame():
    assert _subject_crop(segment({"crop": {"x_pct": 0.8, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}})) is None
    assert _subject_crop(segment({"crop": {"x_pct": -0.1, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}})) is None


def test_subject_crop_rejects_a_malformed_window():
    assert _subject_crop(segment({"crop": {"x_pct": "left"}})) is None
    assert _subject_crop(segment({"crop": {"w_pct": 0.5}})) is None


def test_full_frame_window_is_not_a_crop():
    assert _subject_crop(segment({"crop": {"x_pct": 0.0, "y_pct": 0.0, "w_pct": 1.0, "h_pct": 1.0}})) is None


# --- filtergraph ----------------------------------------------------------------------


def test_subject_mode_crops_to_the_window():
    _, graph, _ = _build_assembly_filtergraph("v.mp4", plan([segment({"crop": WINDOW})]), config(), False)
    assert "crop=iw*0.5000:ih*1.0000:iw*0.2500:ih*0.0000" in graph
    assert "boxblur" not in graph


def test_subject_mode_falls_back_to_blur_without_a_window():
    """No window is not a licence to guess a crop."""
    _, graph, _ = _build_assembly_filtergraph("v.mp4", plan([segment()]), config(), False)
    assert "boxblur" in graph


@pytest.mark.parametrize("mode", ["blur", "crop", "pad"])
def test_other_fit_modes_ignore_the_window(mode):
    _, graph, _ = _build_assembly_filtergraph("v.mp4", plan([segment({"crop": WINDOW})]), config(mode), False)
    assert "iw*0.5000" not in graph


def test_render_stays_single_pass_under_subject_mode():
    _, graph, _ = _build_assembly_filtergraph(
        "v.mp4", plan([segment({"crop": WINDOW}), segment({"crop": WINDOW})]), config(), False
    )
    assert graph.count("concat=") == 1


# --- plan + signature -----------------------------------------------------------------


def test_the_render_plan_carries_the_window_through(tmp_path):
    assembly = {"assembly_id": "asm-001", "segments": [segment({"crop": WINDOW})]}
    planned = plan_assembly_render(assembly, tmp_path, VideoReviewConfig())
    assert planned["segments"][0]["reframe"]["crop"] == WINDOW


def test_changing_the_window_invalidates_the_signature():
    """Invariant #3: anything that changes what renders changes the signature."""
    wide = {"segments": [segment({"crop": WINDOW})]}
    tight = {"segments": [segment({"crop": {**WINDOW, "x_pct": 0.3}})]}
    assert assembly_signature(wide) != assembly_signature(tight)


def test_a_segment_without_a_window_signs_exactly_as_before():
    """Projects that never ran perception must keep their existing approvals."""
    plain = {"segments": [segment()]}
    empty_window = {"segments": [segment({"needed": False, "crop": None})]}
    assert assembly_signature(plain) == assembly_signature(empty_window)


# --- end to end through assemble ------------------------------------------------------


def project_fixture(tmp_path, perception=None):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": "clip-aaaaaaaaaaaa",
            "source": {"sha256": "a" * 64, "active_path": str(tmp_path / "v.mp4")},
            "media": {"duration_seconds": 30.0, "video": {"width": 1920, "height": 1080}, "audio": {"codec": "aac"}},
        },
    )
    atomic_write_json(
        project / "clips.json",
        {
            "project_id": "clip-aaaaaaaaaaaa",
            "source_sha256": "a" * 64,
            "candidates": [
                {"clip_id": "clip-001", "decision": "keep", "start": 0.0, "end": 20.0, "text": "hello", "words": []}
            ],
        },
    )
    if perception is not None:
        atomic_write_json(project / "perception.json", perception)
    return project


def test_assemble_attaches_the_window_from_perception(tmp_path):
    project = project_fixture(
        tmp_path,
        {
            "clips": [
                {"clip_id": "clip-001", "status": "ok", "reframe": {"needed": True, "crop": WINDOW}}
            ]
        },
    )
    assembly = read_json(build_assemblies(project, VideoReviewConfig()))["assemblies"][0]
    assert assembly["segments"][0]["reframe"]["crop"] == WINDOW


def test_assemble_works_unchanged_without_perception(tmp_path):
    project = project_fixture(tmp_path)
    assembly = read_json(build_assemblies(project, VideoReviewConfig()))["assemblies"][0]
    assert "reframe" not in assembly["segments"][0]


def test_a_window_marked_not_needed_is_not_attached(tmp_path):
    project = project_fixture(
        tmp_path,
        {"clips": [{"clip_id": "clip-001", "status": "ok", "reframe": {"needed": False, "crop": None}}]},
    )
    assembly = read_json(build_assemblies(project, VideoReviewConfig()))["assemblies"][0]
    assert "reframe" not in assembly["segments"][0]
