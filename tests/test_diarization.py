import pytest

from video_review_os.cli import main
from video_review_os.config import DiarizationConfig, VideoReviewConfig
from video_review_os.diarization import (
    assign_speaker_role,
    diarize_project,
    load_speaker_roles,
    speaker_role_map,
)
from video_review_os.speech import create_speech_candidate, search_transcript
from video_review_os.utils import atomic_write_json, read_json

SHA = "b" * 64


def make_project(tmp_path, words=None, duration=30.0, name="proj-bbbbbbbbbbbb"):
    project = tmp_path / name
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": name,
            "source": {"filename": "clip.mp4", "sha256": SHA, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": duration},
        },
    )
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": name,
            "source_sha256": SHA,
            "provider": "test",
            "status": "ok",
            "segments": [],
            "words": words or [],
            "errors": [],
            "metadata": {},
        },
    )
    return project


def words_with_speakers(spec, start=0.0, duration=0.4, gap=0.1):
    """spec: list of (word, speaker_id_or_None)."""
    words = []
    cursor = start
    for word, speaker_id in spec:
        words.append(
            {
                "word": word,
                "start": round(cursor, 3),
                "end": round(cursor + duration, 3),
                "confidence": 0.9,
                "speaker_id": speaker_id,
            }
        )
        cursor += duration + gap
    return words


def test_default_provider_is_none_and_transcript_stays_valid(tmp_path):
    words = [{"word": "hello", "start": 0.0, "end": 0.4, "confidence": 0.9}]
    project = make_project(tmp_path, words=words)
    out = diarize_project(project, VideoReviewConfig())
    transcript = read_json(out)
    assert transcript["words"][0]["speaker_id"] is None
    assert transcript["diarization"]["provider"] == "none"
    assert transcript["diarization"]["status"] == "skipped"
    assert transcript["diarization"]["speakers"] == []

    matches = search_transcript(project, "hello")
    assert matches[0]["speaker_id"] is None
    assert matches[0]["speaker_role"] is None


def test_transcript_never_diarized_remains_valid(tmp_path):
    # words that never went through diarize_project at all (no "speaker_id" key present)
    words = [{"word": "hello", "start": 0.0, "end": 0.4, "confidence": 0.9}]
    project = make_project(tmp_path, words=words)
    matches = search_transcript(project, "hello")
    assert matches[0]["speaker_id"] is None
    assert matches[0]["speaker_role"] is None


def test_speaker_filtered_search_and_candidate_provenance(tmp_path):
    words = words_with_speakers(
        [
            ("we", "speaker_1"),
            ("think", "speaker_1"),
            ("pricing", "speaker_1"),
            ("is", "speaker_1"),
            ("fair", "speaker_1"),
            ("i", "speaker_2"),
            ("was", "speaker_2"),
            ("worried", "speaker_2"),
            ("about", "speaker_2"),
            ("pricing", "speaker_2"),
        ]
    )
    project = make_project(tmp_path, words=words)
    assign_speaker_role(project, "speaker_1", "founder")
    assign_speaker_role(project, "speaker_2", "customer")

    all_matches = search_transcript(project, "pricing")
    assert len(all_matches) == 2

    founder_only = search_transcript(project, "pricing", speaker_role="founder")
    assert len(founder_only) == 1
    assert founder_only[0]["speaker_id"] == "speaker_1"
    assert founder_only[0]["speaker_role"] == "founder"

    by_id = search_transcript(project, "pricing", speaker="speaker_2")
    assert len(by_id) == 1
    assert by_id[0]["speaker_role"] == "customer"

    candidate = create_speech_candidate(project, VideoReviewConfig(), "pricing", speaker_role="customer")
    assert candidate["provenance"]["speaker_id"] == "speaker_2"
    assert candidate["provenance"]["speaker_role"] == "customer"

    # the recorded hits reflect the filtered search, not the full unfiltered set
    hits = read_json(project / "speech_hits.json")
    assert len(hits["matches"]) == 1
    assert hits["speaker_role_filter"] == "customer"


def test_speaker_filter_with_no_matches_raises_and_records_empty_hits(tmp_path):
    words = words_with_speakers([("hello", "speaker_1"), ("world", "speaker_1")])
    project = make_project(tmp_path, words=words)
    with pytest.raises(ValueError):
        create_speech_candidate(project, VideoReviewConfig(), "hello", speaker="speaker_9")
    hits = read_json(project / "speech_hits.json")
    assert hits["matches"] == []


def test_selection_candidate_carries_speaker_from_word_range(tmp_path):
    from video_review_os.speech import create_selection_candidate

    words = words_with_speakers([("today", "speaker_1"), ("we", "speaker_1"), ("ship", "speaker_1")])
    project = make_project(tmp_path, words=words)
    assign_speaker_role(project, "speaker_1", "founder")
    candidate = create_selection_candidate(project, VideoReviewConfig(), 0, 2)
    assert candidate["provenance"]["speaker_id"] == "speaker_1"
    assert candidate["provenance"]["speaker_role"] == "founder"


def test_manual_role_assignment_persists_and_is_correctable(tmp_path):
    project = make_project(tmp_path, words=[])
    assign_speaker_role(project, "speaker_1", "customer", label="Jordan")
    doc = load_speaker_roles(project)
    assert doc["roles"]["speaker_1"]["role"] == "customer"
    assert doc["roles"]["speaker_1"]["label"] == "Jordan"
    assert doc["roles"]["speaker_1"]["source"] == "manual"

    # correcting the role overwrites in place, no re-diarization needed
    assign_speaker_role(project, "speaker_1", "founder")
    assert speaker_role_map(project) == {"speaker_1": "founder"}

    with pytest.raises(ValueError):
        assign_speaker_role(project, "", "founder")
    with pytest.raises(ValueError):
        assign_speaker_role(project, "speaker_1", "")


def test_generic_http_provider_missing_endpoint_falls_back_to_none(tmp_path):
    words = [{"word": "hello", "start": 0.0, "end": 0.4, "confidence": 0.9}]
    project = make_project(tmp_path, words=words)
    config = VideoReviewConfig(diarization=DiarizationConfig(provider="generic-http"))
    out = diarize_project(project, config)
    transcript = read_json(out)
    assert transcript["diarization"]["provider"] == "none"
    assert transcript["diarization"]["status"] == "skipped"
    assert "errors" in transcript["diarization"]


def test_generic_http_provider_success_and_malformed_response_fallback(tmp_path, monkeypatch):
    requests = pytest.importorskip("requests")

    words = [
        {"word": "hello", "start": 0.0, "end": 0.4, "confidence": 0.9},
        {"word": "world", "start": 0.5, "end": 0.9, "confidence": 0.9},
    ]
    project = make_project(tmp_path, words=words)
    monkeypatch.setenv("VIDEO_REVIEW_DIARIZE_ENDPOINT", "https://example.invalid/diarize")
    config = VideoReviewConfig(diarization=DiarizationConfig(provider="generic-http"))

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    monkeypatch.setattr(
        requests, "post", lambda *a, **k: FakeResponse({"speaker_ids": ["speaker_1", "speaker_2"]})
    )
    transcript = read_json(diarize_project(project, config))
    assert transcript["diarization"]["provider"] == "generic-http"
    assert transcript["diarization"]["status"] == "ok"
    assert [w["speaker_id"] for w in transcript["words"]] == ["speaker_1", "speaker_2"]
    assert transcript["diarization"]["speakers"] == ["speaker_1", "speaker_2"]

    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse({"speaker_ids": ["only_one"]}))
    transcript2 = read_json(diarize_project(project, config))
    assert transcript2["diarization"]["provider"] == "none"
    assert transcript2["diarization"]["status"] == "fallback"
    assert "errors" in transcript2["diarization"]


def test_cli_diarize_default_provider_is_a_safe_noop(tmp_path):
    words = [{"word": "hello", "start": 0.0, "end": 0.4, "confidence": 0.9}]
    project = make_project(tmp_path, words=words)
    assert main(["diarize", str(project)]) == 0
    transcript = read_json(project / "transcript.json")
    assert transcript["diarization"]["provider"] == "none"
    assert transcript["words"][0]["speaker_id"] is None


def test_cli_speakers_and_assign_speaker(tmp_path, capsys):
    words = words_with_speakers([("hello", "speaker_1"), ("world", "speaker_2")])
    project = make_project(tmp_path, words=words)
    transcript = read_json(project / "transcript.json")
    transcript["diarization"] = {"provider": "generic-http", "status": "ok", "speakers": ["speaker_1", "speaker_2"]}
    atomic_write_json(project / "transcript.json", transcript)

    assert main(["speakers", str(project)]) == 0
    out = capsys.readouterr().out
    assert "speaker_1" in out and "(unassigned)" in out

    assert main(["assign-speaker", str(project), "speaker_1", "founder", "--label", "Jordan"]) == 0
    capsys.readouterr()

    assert main(["speakers", str(project)]) == 0
    out2 = capsys.readouterr().out
    assert "speaker_1  role=founder" in out2

    # invalid input errors cleanly instead of raising
    assert main(["assign-speaker", str(project), "", "founder"]) == 1


def test_cli_speech_search_and_clip_speaker_flags(tmp_path, capsys):
    words = words_with_speakers(
        [
            ("we", "speaker_1"),
            ("love", "speaker_1"),
            ("pricing", "speaker_1"),
            ("i", "speaker_2"),
            ("hate", "speaker_2"),
            ("pricing", "speaker_2"),
        ]
    )
    project = make_project(tmp_path, words=words)
    assign_speaker_role(project, "speaker_2", "customer")

    assert main(["speech-search", str(project), "pricing", "--speaker-role", "customer"]) == 0
    out = capsys.readouterr().out
    assert "1 match(es)" in out
    assert "role=customer" in out

    assert main(["speech-clip", str(project), "pricing", "--speaker", "speaker_1"]) == 0
    clips = read_json(project / "clips.json")
    assert clips["candidates"][-1]["provenance"]["speaker_id"] == "speaker_1"
