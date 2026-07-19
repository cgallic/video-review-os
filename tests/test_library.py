import pytest

from video_review_os.cli import main
from video_review_os.config import PathsConfig, VideoReviewConfig
from video_review_os.diarization import assign_speaker_role
from video_review_os.library import (
    build_library_index,
    format_ref,
    library_search,
    parse_ref,
    write_library_index,
)
from video_review_os.utils import atomic_write_json, read_json

SHA_A = "a" * 64
SHA_B = "b" * 64


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9, speaker_id=None):
    words = []
    cursor = start
    for token in text.split():
        words.append(
            {
                "word": token,
                "start": round(cursor, 3),
                "end": round(cursor + duration, 3),
                "confidence": confidence,
                "speaker_id": speaker_id,
            }
        )
        cursor += duration + gap
    return words


def make_project(projects_dir, project_id, words=None, sha=SHA_A, duration=30.0, write_transcript=True):
    project = projects_dir / project_id
    project.mkdir(parents=True)
    atomic_write_json(
        project / "source.json",
        {
            "project_id": project_id,
            "source": {"filename": f"{project_id}.mp4", "sha256": sha, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": duration},
        },
    )
    if write_transcript:
        atomic_write_json(
            project / "transcript.json",
            {
                "schema_version": "video_review_os.transcript.v1",
                "project_id": project_id,
                "source_sha256": sha,
                "provider": "test",
                "status": "ok",
                "segments": [],
                "words": words or [],
                "errors": [],
                "metadata": {},
            },
        )
    return project


def config_for(tmp_path):
    return VideoReviewConfig(
        paths=PathsConfig(
            watch_dir=tmp_path / "raw",
            projects_dir=tmp_path / "projects",
            dashboard_dir=tmp_path / "dashboard",
            library_dir=tmp_path / "library",
        )
    )


def test_search_across_multiple_projects_returns_qualified_refs(tmp_path):
    config = config_for(tmp_path)
    make_project(
        config.paths.projects_dir,
        "kai-demo-001",
        words=words_from("the best part is it books the call for me"),
        sha=SHA_A,
    )
    make_project(
        config.paths.projects_dir,
        "podcast-episode-07",
        words=words_from("we talk about the call center metrics today", start=800.0),
        sha=SHA_B,
    )

    results = library_search(config, "the call")
    refs = [r["ref"] for r in results]
    assert refs == sorted(refs)  # deterministic project_id, start order
    assert any(ref.startswith("kai-demo-001::") for ref in refs)
    assert any(ref.startswith("podcast-episode-07::") for ref in refs)
    for result in results:
        parsed = parse_ref(result["ref"])
        assert parsed["project_id"] == result["project_id"]
        assert parsed["start"] == pytest.approx(result["start"])


def test_no_match_returns_empty_list_not_an_error(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-a", words=words_from("hello world"))
    assert library_search(config, "purple zebra") == []


def test_empty_query_raises(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-a", words=words_from("hello world"))
    with pytest.raises(ValueError):
        library_search(config, "...")


def test_project_filter_restricts_to_one_project(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-a", words=words_from("pricing was easy"), sha=SHA_A)
    make_project(config.paths.projects_dir, "proj-b", words=words_from("pricing was hard"), sha=SHA_B)
    results = library_search(config, "pricing", project="proj-a")
    assert len(results) == 1
    assert results[0]["project_id"] == "proj-a"


def test_min_score_filters_low_confidence_matches(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-a", words=words_from("pricing was easy", confidence=0.9))
    make_project(config.paths.projects_dir, "proj-b", words=words_from("pricing was hard", confidence=0.3), sha=SHA_B)
    results = library_search(config, "pricing", min_score=70)
    assert [r["project_id"] for r in results] == ["proj-a"]


def test_speaker_and_speaker_role_filters(tmp_path):
    config = config_for(tmp_path)
    make_project(
        config.paths.projects_dir,
        "proj-a",
        words=words_from("pricing objection here", speaker_id="speaker_2"),
    )
    project_b = make_project(
        config.paths.projects_dir,
        "proj-b",
        words=words_from("pricing objection there", speaker_id="speaker_9"),
        sha=SHA_B,
    )
    assign_speaker_role(project_b, "speaker_9", "customer")

    by_id = library_search(config, "pricing objection", speaker="speaker_9")
    assert [r["project_id"] for r in by_id] == ["proj-b"]

    by_role = library_search(config, "pricing objection", speaker_role="customer")
    assert [r["project_id"] for r in by_role] == ["proj-b"]
    assert by_role[0]["speaker_role"] == "customer"


def test_missing_and_stale_transcript_artifacts_are_skipped_not_fatal(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-good", words=words_from("pricing was easy"))
    # no transcript.json at all
    make_project(config.paths.projects_dir, "proj-no-transcript", write_transcript=False)
    # transcript.json's source_sha256 no longer matches source.json (stale re-ingest)
    stale = make_project(config.paths.projects_dir, "proj-stale", words=words_from("pricing was easy"), sha=SHA_A)
    transcript = read_json(stale / "transcript.json")
    transcript["source_sha256"] = "c" * 64
    atomic_write_json(stale / "transcript.json", transcript)

    results = library_search(config, "pricing")
    assert [r["project_id"] for r in results] == ["proj-good"]

    index = build_library_index(config)
    assert [entry["project_id"] for entry in index["projects"]] == ["proj-good"]
    skipped_paths = {item.get("project_path") for item in index["skipped"]}
    assert str(config.paths.projects_dir / "proj-no-transcript") in skipped_paths
    assert str(config.paths.projects_dir / "proj-stale") in skipped_paths


def test_write_library_index_artifact(tmp_path):
    config = config_for(tmp_path)
    make_project(config.paths.projects_dir, "proj-a", words=words_from("hello world"))
    out = write_library_index(config)
    assert out == config.paths.library_dir / "index.json"
    doc = read_json(out)
    assert doc["schema_version"] == "video_review_os.library_index.v1"
    assert doc["projects"][0]["project_id"] == "proj-a"
    assert doc["projects"][0]["word_count"] == 2


def test_ref_format_and_parse_round_trip():
    ref = format_ref("kai-demo-001", 124.2, 131.8)
    assert ref == "kai-demo-001::124.2-131.8"
    assert parse_ref(ref) == {"project_id": "kai-demo-001", "start": 124.2, "end": 131.8}
    with pytest.raises(ValueError):
        parse_ref("not-a-ref")


def test_cli_library_speech_search_and_index(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[paths]",
                f'watch_dir = "{tmp_path / "raw"}"',
                f'projects_dir = "{tmp_path / "projects"}"',
                f'dashboard_dir = "{tmp_path / "dashboard"}"',
                f'library_dir = "{tmp_path / "library"}"',
            ]
        ),
        encoding="utf-8",
    )
    make_project(tmp_path / "projects", "proj-a", words=words_from("the best part is here"))

    assert main(["--config", str(config_path), "library", "speech-search", "best part"]) == 0
    out = capsys.readouterr().out
    assert "proj-a::" in out
    assert "1 match(es)" in out

    assert main(["--config", str(config_path), "library", "index"]) == 0
    out2 = capsys.readouterr().out.strip()
    assert out2 == str(tmp_path / "library" / "index.json")

    # no subcommand -> clean usage error, not an argparse crash
    assert main(["--config", str(config_path), "library"]) == 1
