import pytest

from video_review_os.cli import main
from video_review_os.config import PathsConfig, VideoReviewConfig
from video_review_os.dedupe import (
    best_quotes,
    dedupe_library,
    dedupe_project,
    find_duplicate_groups,
)
from video_review_os.quote import add_quote, load_quote_ledger, set_quote_status
from video_review_os.utils import atomic_write_json, read_json

SHA_A = "e" * 64
SHA_B = "f" * 64


def make_project(projects_dir, project_id, sha=SHA_A, duration=60.0):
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


def test_overlapping_range_quotes_are_grouped_and_weaker_one_superseded(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    a = add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    b = add_quote(project, start=12.0, end=19.0, text="Something totally different said here right now.")

    report = dedupe_project(project, by="range")
    assert report["superseded_count"] == 1
    kept_id = report["groups"][0]["keep"]
    superseded_id = report["groups"][0]["superseded"][0]
    assert {kept_id, superseded_id} == {a["quote_id"], b["quote_id"]}

    ledger = {q["quote_id"]: q for q in load_quote_ledger(project)["quotes"]}
    assert ledger[superseded_id]["status"] == "superseded"
    assert ledger[superseded_id]["superseded_by"] == kept_id
    assert ledger[kept_id]["status"] == "candidate"


def test_near_identical_text_quotes_are_grouped(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    add_quote(project, start=1.0, end=2.0, text="The best part is it books the call for me automatically")
    add_quote(project, start=50.0, end=52.0, text="The best part is it books the call for me, automatically!")

    report = dedupe_project(project, by="transcript")
    assert report["superseded_count"] == 1


def test_non_overlapping_different_text_quotes_are_not_grouped(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    add_quote(project, start=1.0, end=2.0, text="Completely unrelated statement about weather patterns")
    add_quote(project, start=50.0, end=52.0, text="A totally different remark regarding quarterly earnings")

    report = dedupe_project(project, by="both")
    assert report["superseded_count"] == 0
    assert report["groups"] == []


def test_approved_quote_is_never_auto_superseded(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    approved = add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    set_quote_status(project, approved["quote_id"], "approved")
    candidate = add_quote(project, start=11.0, end=19.0, text="We think pricing is fair for everyone, honestly!")

    report = dedupe_project(project, by="both")
    assert report["superseded_count"] == 1
    assert report["groups"][0]["keep"] == approved["quote_id"]
    assert report["groups"][0]["superseded"] == [candidate["quote_id"]]

    ledger = {q["quote_id"]: q for q in load_quote_ledger(project)["quotes"]}
    assert ledger[approved["quote_id"]]["status"] == "approved"


def test_two_approved_duplicates_are_left_untouched(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    a = add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    b = add_quote(project, start=11.0, end=19.0, text="We think pricing is fair for everyone, honestly!")
    set_quote_status(project, a["quote_id"], "approved")
    set_quote_status(project, b["quote_id"], "used")

    report = dedupe_project(project, by="both")
    assert report["superseded_count"] == 0
    assert report["groups"] == []
    ledger = {q["quote_id"]: q for q in load_quote_ledger(project)["quotes"]}
    assert ledger[a["quote_id"]]["status"] == "approved"
    assert ledger[b["quote_id"]]["status"] == "used"


def test_rejected_and_already_superseded_quotes_are_excluded_from_new_groups(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    a = add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    b = add_quote(project, start=11.0, end=19.0, text="We think pricing is fair for everyone, honestly!")
    set_quote_status(project, a["quote_id"], "rejected")

    report = dedupe_project(project, by="both")
    # 'a' is rejected, so it is never considered -> nothing to compare 'b' against
    assert report["superseded_count"] == 0


def test_dry_run_reports_without_mutating(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    a = add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    b = add_quote(project, start=11.0, end=19.0, text="We think pricing is fair for everyone, honestly!")

    report = dedupe_project(project, by="both", apply=False)
    assert report["superseded_count"] == 1
    ledger = {q["quote_id"]: q for q in load_quote_ledger(project)["quotes"]}
    assert ledger[a["quote_id"]]["status"] == "candidate"
    assert ledger[b["quote_id"]]["status"] == "candidate"


def test_dedupe_prefers_higher_profile_score_when_available(tmp_path):
    project = make_project(tmp_path / "projects", "proj-a")
    atomic_write_json(
        project / "clips.json",
        {
            "candidates": [
                {
                    "clip_id": "clip-weak",
                    "start": 1.0,
                    "end": 2.0,
                    "text": "we think pricing is fair for everyone honestly",
                    "decision": "keep",
                    "profile_scores": {"tiktok": {"score": 20.0}},
                },
                {
                    "clip_id": "clip-strong",
                    "start": 50.0,
                    "end": 51.0,
                    "text": "unused text for the strong candidate",
                    "decision": "keep",
                    "profile_scores": {"tiktok": {"score": 90.0}},
                },
            ]
        },
    )
    weak = add_quote(project, from_candidate="clip-weak", tags=[])

    # manually add a near-duplicate (by text) quote tied to the stronger-scored candidate,
    # using only public read/write helpers rather than reaching into quote.py internals
    ledger_path = project / "quote_ledger.json"
    ledger = read_json(ledger_path)
    strong = dict(weak)
    strong["quote_id"] = "quote_manual_strong"
    strong["quote_key"] = "different-key-so-add-quote-dedupe-does-not-merge-them"
    strong["clip_candidate_id"] = "clip-strong"
    strong["text"] = weak["text"] + "!"
    ledger["quotes"].append(strong)
    atomic_write_json(ledger_path, ledger)

    report = dedupe_project(project, by="transcript")
    assert report["groups"][0]["keep"] == "quote_manual_strong"
    assert report["groups"][0]["superseded"] == [weak["quote_id"]]


def test_find_duplicate_groups_by_dimension_isolation():
    quotes = [
        {
            "quote_id": "q1",
            "status": "candidate",
            "source_sha256": SHA_A,
            "start": 0.0,
            "end": 10.0,
            "text": "alpha bravo charlie",
        },
        {
            "quote_id": "q2",
            "status": "candidate",
            "source_sha256": SHA_A,
            "start": 5.0,
            "end": 15.0,
            "text": "delta echo foxtrot",
        },
    ]
    # overlapping range, unrelated text: only "range"/"both" should group them
    assert find_duplicate_groups(quotes, by="range")
    assert not find_duplicate_groups(quotes, by="transcript")


def test_library_dedupe_supersedes_across_projects(tmp_path):
    config = config_for(tmp_path)
    project_a = make_project(config.paths.projects_dir, "proj-a", sha=SHA_A)
    project_b = make_project(config.paths.projects_dir, "proj-b", sha=SHA_B)
    a = add_quote(project_a, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    b = add_quote(project_b, start=10.0, end=20.0, text="We think pricing is fair for everyone, honestly!")

    report = dedupe_library(config, by="transcript")
    assert report["superseded_count"] == 1
    kept_ref = report["groups"][0]["keep"]
    superseded_ref = report["groups"][0]["superseded"][0]
    assert kept_ref in {f"proj-a::{a['quote_id']}", f"proj-b::{b['quote_id']}"}
    assert superseded_ref != kept_ref

    superseded_project_id, superseded_quote_id = superseded_ref.split("::")
    superseded_project = project_a if superseded_project_id == "proj-a" else project_b
    ledger = {q["quote_id"]: q for q in load_quote_ledger(superseded_project)["quotes"]}
    assert ledger[superseded_quote_id]["status"] == "superseded"
    assert ledger[superseded_quote_id]["superseded_by"] == kept_ref


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9):
    words = []
    cursor = start
    for token in text.split():
        words.append({"word": token, "start": round(cursor, 3), "end": round(cursor + duration, 3), "confidence": confidence})
        cursor += duration + gap
    return words


def make_transcribed_project(projects_dir, project_id, text, sha, start=0.0, confidence=0.9):
    project = make_project(projects_dir, project_id, sha=sha)
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": project_id,
            "source_sha256": sha,
            "provider": "test",
            "status": "ok",
            "segments": [],
            "words": words_from(text, start=start, confidence=confidence),
            "errors": [],
            "metadata": {},
        },
    )
    return project


def test_best_quotes_ranks_dedupes_and_limits(tmp_path):
    config = config_for(tmp_path)
    make_transcribed_project(
        config.paths.projects_dir,
        "proj-a",
        "we were worried about missed calls costing us customers every week",
        sha=SHA_A,
        confidence=0.95,
    )
    make_transcribed_project(
        config.paths.projects_dir,
        "proj-b",
        "missed calls were worried about costing us customers every single week",
        sha=SHA_B,
        confidence=0.4,
    )
    make_transcribed_project(
        config.paths.projects_dir,
        "proj-c",
        "missed",
        sha="0" * 64,
        confidence=0.99,
    )

    results = best_quotes(config, "missed calls", limit=5)
    assert len(results) <= 5
    # near-duplicate low-confidence hit from proj-b is folded into the proj-a group
    project_ids = [r["project_id"] for r in results]
    assert project_ids.count("proj-a") + project_ids.count("proj-b") == 1
    # a substantial, higher-confidence phrase should outrank a bare one-word hit
    assert results[0]["project_id"] != "proj-c" or len(results) == 1


def test_best_quotes_empty_query_raises(tmp_path):
    config = config_for(tmp_path)
    with pytest.raises(ValueError):
        best_quotes(config, "...")


def test_best_quotes_no_projects_returns_empty(tmp_path):
    config = config_for(tmp_path)
    assert best_quotes(config, "anything") == []


def test_cli_dedupe_and_library_best_quote(tmp_path, capsys):
    project = make_project(tmp_path / "projects", "proj-a")
    add_quote(project, start=10.0, end=20.0, text="We think pricing is fair for everyone honestly.")
    add_quote(project, start=11.0, end=19.0, text="We think pricing is fair for everyone, honestly!")

    assert main(["dedupe", str(project), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "keep=" in out
    assert "(dry run, not applied)" in out

    assert main(["dedupe", str(project)]) == 0
    out2 = capsys.readouterr().out
    assert "1 quote(s) marked superseded" in out2

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[paths]",
                f'projects_dir = "{tmp_path / "projects"}"',
                f'library_dir = "{tmp_path / "library"}"',
            ]
        ),
        encoding="utf-8",
    )
    assert main(["--config", str(config_path), "library", "dedupe", "--dry-run"]) == 0
    out3 = capsys.readouterr().out
    assert "quote(s) marked superseded" in out3
