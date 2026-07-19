import pytest

from video_review_os.cli import main
from video_review_os.clip_select import select_project_clips
from video_review_os.config import VideoReviewConfig
from video_review_os.intent import (
    PROFILES,
    classify_intent,
    filter_candidates,
    score_candidate,
    score_project,
)
from video_review_os.utils import atomic_write_json, read_json

SHA = "d" * 64


def candidate(text, flags=None, metrics=None):
    return {
        "clip_id": "clip-001",
        "text": text,
        "quality_gate": {
            "flags": [{"id": flag_id} for flag_id in (flags or [])],
            "metrics": metrics or {"max_word_gap_seconds": 0.2},
        },
    }


def test_classify_intent_empty_text_is_filler():
    result = classify_intent(candidate(""))
    assert result["intent"] == "filler"
    assert result["intent_confidence"] == 0.0


def test_classify_intent_short_text_is_filler():
    result = classify_intent(candidate("okay yeah sure"))
    assert result["intent"] == "filler"
    assert 0 < result["intent_confidence"] < 1


def test_classify_intent_matches_objection_and_testimonial():
    objection = classify_intent(candidate("But honestly I was worried it would be too expensive for us"))
    assert objection["intent"] == "objection"
    assert "worried" in objection["intent_reason"] or "concern" in objection["intent_reason"]

    testimonial = classify_intent(candidate("Honestly this has been the best decision, I love it and recommend it"))
    assert testimonial["intent"] == "testimonial"
    assert testimonial["intent_confidence"] > 0.45


def test_classify_intent_matches_cta_and_pricing():
    cta = classify_intent(candidate("If you want in, book a call and get started today, link in bio"))
    assert cta["intent"] == "cta"

    pricing = classify_intent(candidate("Our pricing plan is ten dollars per month, well within budget"))
    assert pricing["intent"] == "pricing"


def test_classify_intent_no_keyword_defaults_to_hook_with_low_confidence():
    result = classify_intent(candidate("The weather today in the valley was mild and pleasant for a walk outside"))
    assert result["intent"] == "hook"
    assert result["intent_confidence"] == 0.2


def test_score_candidate_unknown_profile_raises():
    with pytest.raises(ValueError):
        score_candidate(candidate("hello"), "not-a-real-profile")


def test_score_candidate_profile_weights_change_the_result():
    # strong proof language but a rough, mid-thought-sounding opening
    proofy = candidate(
        "So the results increased revenue and reduced cost by 40% for our customers, honestly incredible.",
        flags=["starts_mid_thought"],
    )
    testimonial_score = score_candidate(proofy, "testimonial")["score"]
    tiktok_score = score_candidate(proofy, "tiktok")["score"]
    assert testimonial_score > tiktok_score


def test_score_candidate_visual_quality_uses_tags_when_present():
    plain = candidate("hello there")
    default = score_candidate(plain, "tiktok")
    assert default["components"]["visual_quality"] == 0.6

    vertical = score_candidate(plain, "tiktok", tags={"usable_vertical": True, "quality_flags": []})
    assert vertical["components"]["visual_quality"] == 0.85

    horizontal = score_candidate(plain, "tiktok", tags={"usable_vertical": False, "quality_flags": ["horizontal_needs_reframe"]})
    assert horizontal["components"]["visual_quality"] == 0.45


def test_all_profiles_are_scoreable():
    sample = candidate("Here's why most teams miss calls: they never book the call in the first place.")
    for profile in PROFILES:
        result = score_candidate(sample, profile)
        assert 0.0 <= result["score"] <= 100.0
        assert result["profile"] == profile


def make_project(tmp_path):
    project = tmp_path / "proj-ddddddddddd1"
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": "proj-ddddddddddd1",
            "source": {"filename": "clip.mp4", "sha256": SHA, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": 60.0},
        },
    )
    words = []
    cursor = 0.0
    text = (
        "honestly this has been the best decision we love it and recommend it to every founder we know "
        "since we started using it results increased and cost went down"
    )
    for token in text.split():
        words.append({"word": token, "start": round(cursor, 3), "end": round(cursor + 0.3, 3), "confidence": 0.9})
        cursor += 0.4
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": "proj-ddddddddddd1",
            "source_sha256": SHA,
            "provider": "test",
            "status": "ok",
            "segments": [],
            "words": words,
            "errors": [],
            "metadata": {},
        },
    )
    return project


def test_score_project_is_additive_and_preserves_quality_gate(tmp_path):
    project = make_project(tmp_path)
    select_project_clips(project, VideoReviewConfig())
    before = read_json(project / "clips.json")["candidates"]
    assert before, "fixture should produce at least one candidate"
    gate_before = [c["quality_gate"] for c in before]
    decisions_before = [c["decision"] for c in before]

    score_project(project, "tiktok")
    after_tiktok = read_json(project / "clips.json")["candidates"]
    assert [c["quality_gate"] for c in after_tiktok] == gate_before
    assert [c["decision"] for c in after_tiktok] == decisions_before
    assert all("tiktok" in c["profile_scores"] for c in after_tiktok)
    assert all(c["intent"] for c in after_tiktok)

    score_project(project, "testimonial")
    after_both = read_json(project / "clips.json")["candidates"]
    assert all({"tiktok", "testimonial"} <= set(c["profile_scores"].keys()) for c in after_both)
    # tiktok's previously computed score for this candidate is untouched by scoring testimonial
    assert after_both[0]["profile_scores"]["tiktok"] == after_tiktok[0]["profile_scores"]["tiktok"]


def test_filter_candidates_by_intent_and_min_score(tmp_path):
    project = make_project(tmp_path)
    select_project_clips(project, VideoReviewConfig())
    score_project(project, "testimonial")
    doc = read_json(project / "clips.json")

    all_candidates = filter_candidates(doc)
    assert len(all_candidates) == len(doc["candidates"])

    testimonial_only = filter_candidates(doc, intent="testimonial")
    assert all(c["intent"] == "testimonial" for c in testimonial_only)

    high_scorers = filter_candidates(doc, profile="testimonial", min_score=0.0)
    assert len(high_scorers) == len(doc["candidates"])
    impossible = filter_candidates(doc, profile="testimonial", min_score=1000.0)
    assert impossible == []


def test_cli_score_command(tmp_path, capsys):
    project = make_project(tmp_path)
    select_project_clips(project, VideoReviewConfig())

    assert main(["score", str(project), "--profile", "tiktok"]) == 0
    out = capsys.readouterr().out
    assert "tiktok=" in out
    assert "candidate(s)" in out

    clips = read_json(project / "clips.json")
    assert "tiktok" in clips["candidates"][0]["profile_scores"]

    # unknown project errors cleanly (score_project reads clips.json via read_json)
    missing = tmp_path / "does-not-exist"
    missing.mkdir()
    atomic_write_json(
        missing / "source.json",
        {"project_id": "missing", "source": {"filename": "x.mp4", "sha256": SHA, "active_path": "x.mp4"}, "media": {}},
    )
    assert main(["score", str(missing), "--profile", "tiktok"]) == 1
