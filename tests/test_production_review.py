import json

import pytest

from video_review_os.production_review import (
    PODCAST_FULL_EPISODE_PROFILE,
    finalize_review,
    apply_machine_results,
    initialize_review,
    parse_external_refs,
    record_review_check,
)
from video_review_os.utils import atomic_write_json


def _project(tmp_path):
    atomic_write_json(
        tmp_path / "source.json",
        {
            "project_id": "podcast-final-abc",
            "source": {"sha256": "exact-export-hash", "filename": "final.mp4"},
        },
    )
    initialize_review(
        tmp_path,
        external_refs={"work_item": "external-123", "editable_source": "https://editor.example/project"},
        editor="Editor",
        reviewer="Reviewer",
    )
    return tmp_path


def test_default_profile_covers_full_episode_failures(tmp_path):
    project = _project(tmp_path)
    review = json.loads((project / "production_review.json").read_text())
    ids = {item["id"] for item in review["checks"]}
    assert {"speaker_leveling", "av_sync", "skin_retouch", "natural_eye_contact", "multicam_cadence"} <= ids
    assert review["external_refs"]["work_item"] == "external-123"


def test_check_requires_evidence(tmp_path):
    project = _project(tmp_path)
    with pytest.raises(ValueError, match="evidence"):
        record_review_check(project, "audio_integrity", "pass", "Reviewer", [])


def test_finalize_requires_every_check_to_pass(tmp_path):
    project = _project(tmp_path)
    with pytest.raises(ValueError, match="pending="):
        finalize_review(project, "Reviewer")
    for check_id, _label, _mode in PODCAST_FULL_EPISODE_PROFILE["checks"]:
        record_review_check(project, check_id, "pass", "Reviewer", [f"evidence://{check_id}"])
    packet_path = finalize_review(project, "Reviewer")
    packet = json.loads(packet_path.read_text())
    assert packet["decision"] == "approved"
    assert packet["source_sha256"] == "exact-export-hash"
    assert packet["policy"]["external_state_changed"] is False
    assert len(packet["packet_sha256"]) == 64


def test_source_change_invalidates_review(tmp_path):
    project = _project(tmp_path)
    source = json.loads((project / "source.json").read_text())
    source["source"]["sha256"] = "changed"
    atomic_write_json(project / "source.json", source)
    with pytest.raises(ValueError, match="source changed"):
        finalize_review(project, "Reviewer")


def test_external_refs_are_generic_key_value_pairs():
    assert parse_external_refs(["work_item=123", "source=https://example.test"]) == {
        "work_item": "123",
        "source": "https://example.test",
    }
    with pytest.raises(ValueError, match="KEY=VALUE"):
        parse_external_refs(["broken"])


def test_machine_results_only_update_machine_checks(tmp_path):
    project = _project(tmp_path)
    apply_machine_results(
        project,
        {
            "export_spec": {"status": "pass", "evidence": ["analysis#export"]},
            "audio_integrity": {"status": "pass", "evidence": ["analysis#audio"]},
        },
    )
    review = json.loads((project / "production_review.json").read_text())
    by_id = {item["id"]: item for item in review["checks"]}
    assert by_id["export_spec"]["status"] == "pass"
    assert by_id["export_spec"]["reviewer"] == "video-review-os"
    assert by_id["audio_integrity"]["status"] == "pending"
