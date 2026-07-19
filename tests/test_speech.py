import pytest

from video_review_os.cli import main
from video_review_os.clip_select import select_project_clips
from video_review_os.config import VideoReviewConfig
from video_review_os.render import is_renderable
from video_review_os.speech import (
    create_selection_candidate,
    create_speech_candidate,
    search_transcript,
    write_speech_hits,
)
from video_review_os.utils import atomic_write_json, read_json

SHA = "a" * 64


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9):
    words = []
    cursor = start
    for token in text.split():
        words.append(
            {
                "word": token,
                "start": round(cursor, 3),
                "end": round(cursor + duration, 3),
                "confidence": confidence,
            }
        )
        cursor += duration + gap
    return words


def make_project(tmp_path, words=None, segments=None, duration=30.0):
    project = tmp_path / "proj-aaaaaaaaaaaa"
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": "proj-aaaaaaaaaaaa",
            "source": {"filename": "clip.mp4", "sha256": SHA, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": duration},
        },
    )
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": "proj-aaaaaaaaaaaa",
            "source_sha256": SHA,
            "provider": "test",
            "status": "ok",
            "segments": segments or [],
            "words": words or [],
            "errors": [],
            "metadata": {},
        },
    )
    return project


def test_exact_phrase_match_with_word_timestamps(tmp_path):
    words = words_from("welcome to the show today we talk about the best part of the show")
    project = make_project(tmp_path, words=words)
    matches = search_transcript(project, "the best part")
    assert len(matches) == 1
    match = matches[0]
    assert match["matched_words"] == [8, 9, 10]
    assert match["text"] == "the best part"
    assert match["start"] == words[8]["start"]
    assert match["end"] == words[10]["end"]
    assert match["speaker_id"] is None
    assert match["confidence"] == 0.9
    assert "we talk about the best part of the" in match["context"]


def test_match_is_case_and_punctuation_insensitive(tmp_path):
    words = words_from("Okay... the BEST, part! is here")
    project = make_project(tmp_path, words=words)
    matches = search_transcript(project, 'The "best" PART?')
    assert len(matches) == 1
    assert matches[0]["matched_words"] == [1, 2, 3]
    assert matches[0]["text"] == "the BEST, part!"


def test_multiple_matches_are_returned_in_order(tmp_path):
    words = words_from("the show starts now and later the show ends")
    project = make_project(tmp_path, words=words)
    matches = search_transcript(project, "the show")
    assert [match["matched_words"] for match in matches] == [[0, 1], [6, 7]]


def test_no_match_writes_empty_hits_artifact_and_speech_clip_errors(tmp_path):
    project = make_project(tmp_path, words=words_from("nothing relevant here"))
    matches = search_transcript(project, "purple zebra")
    assert matches == []
    hits_path = write_speech_hits(project, "purple zebra", matches)
    hits = read_json(hits_path)
    assert hits["schema_version"] == "video_review_os.speech_hits.v1"
    assert hits["query"] == "purple zebra"
    assert hits["matches"] == []
    assert hits["project_id"] == "proj-aaaaaaaaaaaa"
    assert hits["source_sha256"] == SHA

    with pytest.raises(ValueError):
        create_speech_candidate(project, VideoReviewConfig(), "purple zebra")
    # the failed attempt still recorded the (empty) search
    assert read_json(project / "speech_hits.json")["matches"] == []
    # clips.json is untouched by the failure
    assert not (project / "clips.json").exists()
    # and the CLI errors cleanly instead of raising
    assert main(["speech-clip", str(project), "purple zebra"]) == 1


def test_speech_hits_artifact_has_stable_ids(tmp_path):
    project = make_project(tmp_path, words=words_from("the show starts now and later the show ends"))
    hits_path = write_speech_hits(project, "the show", search_transcript(project, "the show"))
    hits = read_json(hits_path)
    assert [match["hit_id"] for match in hits["matches"]] == ["speech-hit-001", "speech-hit-002"]


def test_margin_expansion_and_clamping_at_zero_and_duration(tmp_path):
    # phrase starts at t=0.0 and the transcript ends at 9.9 of a 10s file
    words = words_from("hello there this is the very end of it all now done bye friend goodbye everyone", duration=0.5, gap=0.125)
    project = make_project(tmp_path, words=words, duration=10.0)
    config = VideoReviewConfig()

    clamped_start = create_speech_candidate(project, config, "hello there", margin_before=5.0, margin_after=0.5)
    assert clamped_start["start"] == 0.0
    assert clamped_start["end"] == pytest.approx(words[1]["end"] + 0.5)

    clamped_end = create_speech_candidate(project, config, "goodbye everyone", margin_before=0.5, margin_after=5.0)
    assert clamped_end["end"] == 10.0
    assert clamped_end["start"] == pytest.approx(words[-2]["start"] - 0.5)


def test_created_candidate_has_provenance_and_went_through_the_gate(tmp_path):
    words = words_from("today we talk about the best part of the whole show for everyone watching at home")
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig()
    candidate = create_speech_candidate(project, config, "the best part", margin_before=0.4, margin_after=0.4)

    assert candidate["clip_id"] == "speech-001"
    provenance = candidate["provenance"]
    assert provenance["kind"] == "speech"
    assert provenance["query"] == "the best part"
    assert provenance["hit_id"] == "speech-hit-001"
    assert provenance["matched_words"] == [4, 5, 6]
    assert provenance["margin_before"] == 0.4
    assert provenance["margin_after"] == 0.4

    # same gate as automatic candidates
    assert candidate["quality_gate"]["schema_version"] == "video_review_os.quality_gate.v2"
    assert candidate["decision"] == candidate["quality_gate"]["decision"]

    clips = read_json(project / "clips.json")
    assert clips["schema_version"] == "video_review_os.clips.v2"
    assert clips["candidates"][-1]["clip_id"] == "speech-001"
    assert clips["selection_policy"]["reject_never_renders"] is True
    assert clips["selection_policy"]["auto_publish_enabled"] is False


def test_candidate_appends_to_automatic_selection(tmp_path):
    words = words_from("today we talk about the best part of the whole show for everyone watching at home")
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    assert read_json(project / "clips.json")["schema_version"] == "video_review_os.clips.v2"

    create_speech_candidate(project, config, "the best part")
    clips = read_json(project / "clips.json")
    clip_ids = [candidate["clip_id"] for candidate in clips["candidates"]]
    assert clip_ids[0] == "clip-001"
    assert clip_ids[-1] == "speech-001"


def test_reject_speech_candidate_is_excluded_by_render_selection(tmp_path):
    # slate language is a fatal gate flag -> reject, and reject never renders
    words = words_from("okay cut take one rolling again")
    project = make_project(tmp_path, words=words)
    candidate = create_speech_candidate(project, VideoReviewConfig(), "cut take one")
    assert candidate["decision"] == "reject"
    assert not is_renderable(candidate)
    assert not is_renderable(candidate, include_decisions=["keep", "trim", "review", "reject"])


def test_creating_the_same_clip_twice_numbers_speech_002(tmp_path):
    words = words_from("today we talk about the best part of the whole show")
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig()
    first = create_speech_candidate(project, config, "the best part")
    second = create_speech_candidate(project, config, "the best part")
    assert first["clip_id"] == "speech-001"
    assert second["clip_id"] == "speech-002"
    clip_ids = [candidate["clip_id"] for candidate in read_json(project / "clips.json")["candidates"]]
    assert clip_ids == ["speech-001", "speech-002"]


def test_hit_index_selects_a_later_match_and_out_of_range_errors(tmp_path):
    words = words_from("the show starts now and later the show ends")
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig()
    candidate = create_speech_candidate(project, config, "the show", hit_index=1)
    assert candidate["provenance"]["hit_id"] == "speech-hit-002"
    assert candidate["provenance"]["matched_words"] == [6, 7]
    with pytest.raises(ValueError):
        create_speech_candidate(project, config, "the show", hit_index=5)


def test_segment_text_fallback_when_words_are_absent(tmp_path):
    segments = [
        {"id": 0, "start": 0.0, "end": 2.5, "text": "Intro chatter."},
        {"id": 1, "start": 3.0, "end": 8.0, "text": "We talk about the Best part, today."},
    ]
    project = make_project(tmp_path, words=[], segments=segments)
    matches = search_transcript(project, "best part")
    assert len(matches) == 1
    match = matches[0]
    assert match["start"] == 3.0
    assert match["end"] == 8.0
    assert match["matched_words"] == []
    assert match["text"] == "We talk about the Best part, today."
    assert match["speaker_id"] is None
    assert match["confidence"] is None


def test_empty_query_raises(tmp_path):
    project = make_project(tmp_path, words=words_from("some words"))
    with pytest.raises(ValueError):
        search_transcript(project, "...")


def test_selection_candidate_from_word_range(tmp_path):
    words = words_from("today we talk about the best part of the whole show")
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig()
    candidate = create_selection_candidate(project, config, 4, 6, margin_before=0.4, margin_after=0.4)

    assert candidate["clip_id"] == "speech-001"
    assert candidate["start"] == pytest.approx(max(0.0, words[4]["start"] - 0.4))
    assert candidate["end"] == pytest.approx(words[6]["end"] + 0.4)
    provenance = candidate["provenance"]
    assert provenance["kind"] == "speech"
    assert provenance["origin"] == "transcript_selection"
    assert provenance["query"] == "the best part"
    assert provenance["matched_words"] == [4, 5, 6]
    # same gate as automatic candidates
    assert candidate["quality_gate"]["schema_version"] == "video_review_os.quality_gate.v2"
    assert candidate["decision"] == candidate["quality_gate"]["decision"]
    assert read_json(project / "clips.json")["candidates"][-1]["clip_id"] == "speech-001"


def test_selection_candidate_normalizes_swapped_indices(tmp_path):
    words = words_from("today we talk about the best part of the whole show")
    project = make_project(tmp_path, words=words)
    candidate = create_selection_candidate(project, VideoReviewConfig(), 6, 4)
    assert candidate["provenance"]["matched_words"] == [4, 5, 6]


def test_selection_candidate_search_provenance_is_labeled(tmp_path):
    words = words_from("today we talk about the best part of the whole show")
    project = make_project(tmp_path, words=words)
    candidate = create_speech_candidate(project, VideoReviewConfig(), "the best part")
    assert candidate["provenance"]["origin"] == "search"


def test_selection_candidate_out_of_range_and_no_words_raise(tmp_path):
    words = words_from("only three words")
    project = make_project(tmp_path, words=words)
    with pytest.raises(ValueError):
        create_selection_candidate(project, VideoReviewConfig(), 10, 12)

    (tmp_path / "sub").mkdir()
    no_words = make_project(tmp_path / "sub", words=[], segments=[{"start": 0, "end": 2, "text": "hi"}])
    with pytest.raises(ValueError):
        create_selection_candidate(no_words, VideoReviewConfig(), 0, 1)


def test_cli_speech_clip_words_flag(tmp_path, capsys):
    words = words_from("today we talk about the best part of the whole show")
    project = make_project(tmp_path, words=words)
    assert main(["speech-clip", str(project), "--words", "4:6"]) == 0
    out = capsys.readouterr().out
    assert "speech-001" in out
    clips = read_json(project / "clips.json")
    assert clips["candidates"][-1]["provenance"]["origin"] == "transcript_selection"

    # exactly one of query / --words is required
    assert main(["speech-clip", str(project)]) == 1
    assert main(["speech-clip", str(project), "the best part", "--words", "4:6"]) == 1
    # malformed range errors cleanly
    assert main(["speech-clip", str(project), "--words", "46"]) == 1
