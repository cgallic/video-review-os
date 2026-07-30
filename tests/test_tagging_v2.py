"""tags.v2: per-clip records and the visual summary, on top of the unchanged v1 source record."""

from video_review_os.config import TaggingConfig, VideoReviewConfig
from video_review_os.tagging import clip_topics, evaluate_clip, summarize_visual, tag_project
from video_review_os.utils import atomic_write_json, read_json


def source(width=1920, height=1080):
    return {
        "project_id": "clip-aaaaaaaaaaaa",
        "source": {
            "sha256": "a" * 64,
            "original_path": "/raw/wedding-reception.mp4",
            "filename": "wedding-reception.mp4",
        },
        "media": {"duration_seconds": 40.0, "video": {"width": width, "height": height}, "audio": {"codec": "aac"}},
    }


def transcript(text="the ceremony begins now"):
    return {"text": text, "words": [{"word": word, "start": 0.0, "end": 0.2} for word in text.split()]}


def clips_artifact(count=2):
    return {
        "project_id": "clip-aaaaaaaaaaaa",
        "source_sha256": "a" * 64,
        "candidates": [
            {
                "clip_id": f"clip-{index + 1:03d}",
                "decision": "keep",
                "start": float(index * 10),
                "end": float(index * 10 + 8),
                "text": "the ceremony begins and the ceremony continues beautifully outside",
                "words": [],
            }
            for index in range(count)
        ],
    }


def perception_artifact(clip_ids, scene_type="talking_head", reframe_needed=True):
    return {
        "clips": [
            {
                "clip_id": clip_id,
                "status": "ok",
                "visual": {
                    "shot_type": "medium",
                    "scene_type": scene_type,
                    "setting": "outdoor",
                    "area": "venue",
                    "people_count": "2",
                    "camera_motion": "static",
                    "motion_energy": "low",
                    "text_on_screen": False,
                    "exposure": "ok",
                    "objects": ["arch", "chairs"],
                    "confidence": 0.6,
                },
                "reframe": {"needed": reframe_needed, "crop": {"x_pct": 0.2, "y_pct": 0.0, "w_pct": 0.5, "h_pct": 1.0}},
                "quality_flags": ["flat_contrast"],
            }
            for clip_id in clip_ids
        ]
    }


# --- topics ---------------------------------------------------------------------------


def test_clip_topics_ranks_by_frequency():
    topics = clip_topics("ceremony ceremony ceremony reception reception venue", 3)
    assert topics[0] == "ceremony"
    assert topics[1] == "reception"


def test_clip_topics_drops_stopwords_and_short_words():
    assert clip_topics("the and but you a to of it is on", 5) == []


def test_clip_topics_respects_the_limit():
    assert len(clip_topics(" ".join(f"topicword{n}" for n in range(20)), 4)) == 4


def test_clip_topics_keeps_words_containing_digits():
    assert "iphone17" in clip_topics("shooting on the iphone17 today", 5)


def test_clip_topics_is_deterministic():
    text = "alpha beta gamma alpha beta gamma delta"
    assert clip_topics(text, 4) == clip_topics(text, 4)


# --- per-clip records -----------------------------------------------------------------


def test_evaluate_clip_merges_perception_attributes():
    candidate = clips_artifact(1)["candidates"][0]
    record = evaluate_clip(candidate, perception_artifact(["clip-001"])["clips"][0], TaggingConfig())
    assert record["scene_type"] == "talking_head"
    assert record["shot_type"] == "medium"
    assert record["area"] == "venue"
    assert record["objects"] == ["arch", "chairs"]
    assert record["reframe_needed"] is True
    assert "ceremony" in record["topics"]


def test_evaluate_clip_without_perception_is_all_unknown():
    record = evaluate_clip(clips_artifact(1)["candidates"][0], None, TaggingConfig())
    assert record["shot_type"] == "unknown"
    assert record["scene_type"] == "unknown"
    assert record["reframe_needed"] is False
    assert record["topics"]  # text signals still work


# --- summary --------------------------------------------------------------------------


def test_summarize_visual_picks_the_dominant_value():
    records = [
        {"scene_type": "talking_head"},
        {"scene_type": "talking_head"},
        {"scene_type": "performance"},
    ]
    assert summarize_visual(records)["dominant_scene_type"] == "talking_head"


def test_summarize_visual_never_lets_unknown_win():
    records = [{"scene_type": "unknown"}] * 8 + [{"scene_type": "demo"}] * 2
    assert summarize_visual(records)["dominant_scene_type"] == "demo"


def test_summarize_visual_reports_unknown_when_nothing_is_known():
    assert summarize_visual([{"scene_type": "unknown"}])["dominant_scene_type"] == "unknown"


def test_summarize_visual_counts_reframes_and_collects_flags():
    summary = summarize_visual(
        [
            {"reframe_needed": True, "quality_flags": ["underexposed"]},
            {"reframe_needed": True, "quality_flags": ["underexposed", "letterboxed"]},
            {"reframe_needed": False, "quality_flags": []},
        ]
    )
    assert summary["clips_needing_reframe"] == 2
    assert summary["visual_flags"] == ["letterboxed", "underexposed"]
    assert summary["clips_analyzed"] == 3


def test_summarize_visual_handles_no_clips():
    summary = summarize_visual([])
    assert summary["clips_analyzed"] == 0
    assert summary["dominant_scene_type"] == "unknown"


# --- the artifact ---------------------------------------------------------------------


def test_tag_project_writes_v2_with_clips(tmp_path):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "transcript.json", transcript())
    atomic_write_json(project / "clips.json", clips_artifact(2))
    atomic_write_json(project / "perception.json", perception_artifact(["clip-001", "clip-002"]))

    artifact = read_json(tag_project(project, VideoReviewConfig()))
    assert artifact["schema_version"] == "video_review_os.tags.v2"
    assert len(artifact["clips"]) == 2
    assert artifact["tags"]["visual"]["dominant_scene_type"] == "talking_head"
    assert artifact["tags"]["visual"]["clips_needing_reframe"] == 2


def test_v2_keeps_every_v1_source_field(tmp_path):
    """v1 readers (dashboard, intent scoring) must not notice the bump."""
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "transcript.json", transcript())

    tags = read_json(tag_project(project, VideoReviewConfig()))["tags"]
    for field in (
        "clip_id",
        "source",
        "event_type",
        "performer",
        "track",
        "venue",
        "energy",
        "has_vocal",
        "vocal_performer",
        "orientation",
        "usable_vertical",
        "duration",
        "bucket",
        "quality_flags",
        "tagged_at",
    ):
        assert field in tags, field


def test_tag_project_works_without_clips_or_perception(tmp_path):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "transcript.json", transcript())

    artifact = read_json(tag_project(project, VideoReviewConfig()))
    assert artifact["clips"] == []
    assert artifact["tags"]["visual"]["clips_analyzed"] == 0


def test_reframe_need_is_surfaced_as_a_source_flag(tmp_path):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(project / "source.json", source())
    atomic_write_json(project / "transcript.json", transcript())
    atomic_write_json(project / "clips.json", clips_artifact(1))
    atomic_write_json(project / "perception.json", perception_artifact(["clip-001"]))

    tags = read_json(tag_project(project, VideoReviewConfig()))["tags"]
    assert "clips_need_reframe" in tags["quality_flags"]
