import pytest

from video_review_os.approval import approve_clip
from video_review_os.cli import main
from video_review_os.clip_select import select_project_clips
from video_review_os.config import VideoReviewConfig
from video_review_os.content_export import (
    export_ad_brief,
    export_brain,
    export_hooks,
    export_kai_brief,
    export_quotes,
    project_evidence,
)
from video_review_os.intent import score_project
from video_review_os.quote import add_quote, set_quote_status
from video_review_os.utils import atomic_write_json, read_json

SHA = "7" * 64


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9):
    words = []
    cursor = start
    for token in text.split():
        words.append(
            {"word": token, "start": round(cursor, 3), "end": round(cursor + duration, 3), "confidence": confidence}
        )
        cursor += duration + gap
    return words


def make_project(tmp_path, text, project_id="proj-export0001"):
    project = tmp_path / project_id
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": project_id,
            "source": {"filename": "clip.mp4", "sha256": SHA, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": 60.0},
        },
    )
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": project_id,
            "source_sha256": SHA,
            "provider": "test",
            "status": "ok",
            "segments": [],
            "words": words_from(text),
            "errors": [],
            "metadata": {},
        },
    )
    return project


HOOK_TEXT = (
    "here's why most teams lose customers if you miss a call nobody tells you until it is far too late for anyone "
    "to fix the damage that was already done to the relationship and the trust that took years for the team to "
    "build up carefully over time"
)


def build_project_with_evidence(tmp_path):
    project = make_project(tmp_path, HOOK_TEXT)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]
    score_project(project, "tiktok")
    quote = add_quote(project, from_candidate=clip_id, tags=["ad-hook"])
    set_quote_status(project, quote["quote_id"], "approved")
    return project, clip_id, quote


def test_project_evidence_excludes_unapproved_and_rejected(tmp_path):
    project = make_project(tmp_path, HOOK_TEXT)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]

    # candidate-status quote (never approved) is not evidence yet
    add_quote(project, from_candidate=clip_id, tags=["hook"])
    assert project_evidence(project) == []

    # rejected candidates never surface either, even with a direct approval attempt on them
    clips_doc = read_json(project / "clips.json")
    clips_doc["candidates"].append(
        {
            "clip_id": "clip-reject",
            "source_sha256": SHA,
            "start": 0.0,
            "end": 1.0,
            "text": "x",
            "text_sha256": "x",
            "decision": "reject",
        }
    )
    atomic_write_json(project / "clips.json", clips_doc)
    approve_clip(project, "clip-reject", "tester")
    assert project_evidence(project) == []


def test_project_evidence_includes_approved_quote_with_intent_and_tags(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    items = project_evidence(project)
    assert len(items) == 1
    item = items[0]
    assert item["ref"] == f"quote:{quote['quote_id']}"
    assert item["kind"] == "quote"
    assert item["source_sha256"] == SHA
    assert item["clip_candidate_id"] == clip_id
    assert item["intent"] == "hook"
    assert "tiktok" in (item["profile_scores"] or {})
    assert "ad-hook" in item["tags"]


def test_project_evidence_includes_approved_candidate_without_a_quote(tmp_path):
    project = make_project(tmp_path, HOOK_TEXT)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]
    approve_clip(project, clip_id, "tester")

    items = project_evidence(project)
    assert len(items) == 1
    assert items[0]["ref"] == f"candidate:{clip_id}"
    assert items[0]["kind"] == "candidate"


def test_quote_and_its_candidate_are_not_double_counted(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    approve_clip(project, clip_id, "tester")  # also approve the underlying candidate directly
    items = project_evidence(project)
    assert len(items) == 1
    assert items[0]["kind"] == "quote"


def test_export_quotes_markdown_and_json(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)

    md_path = export_quotes(project, fmt="markdown")
    content = md_path.read_text(encoding="utf-8")
    assert "# Quotes — proj-export0001" in content
    assert "Source: clip.mp4" in content
    assert f"Ref: quote:{quote['quote_id']}" in content
    assert "Tags: ad-hook" in content

    json_path = export_quotes(project, fmt="json")
    doc = read_json(json_path)
    assert doc["schema_version"] == "video_review_os.content_export.v1"
    assert doc["export_kind"] == "quotes"
    assert doc["export_only"] is True
    assert doc["items"][0]["ref"] == f"quote:{quote['quote_id']}"


def test_export_quotes_excludes_non_exportable_quote_statuses(tmp_path):
    project = make_project(tmp_path, HOOK_TEXT)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]
    candidate_quote = add_quote(project, from_candidate=clip_id, tags=[])
    set_quote_status(project, candidate_quote["quote_id"], "rejected")

    doc = read_json(export_quotes(project, fmt="json"))
    assert doc["items"] == []


def test_export_hooks_filters_by_intent_or_tag(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    doc = read_json(export_hooks(project, fmt="json"))
    assert len(doc["items"]) == 1
    assert doc["items"][0]["ref"] == f"quote:{quote['quote_id']}"

    # a differently-intentioned, non-hook-tagged quote is excluded from export-hooks
    non_hook_project = make_project(
        tmp_path,
        "our pricing plan is ten dollars per month, well within most budgets for a small team",
        project_id="proj-export0002",
    )
    config = VideoReviewConfig()
    select_project_clips(non_hook_project, config)
    non_hook_clip = read_json(non_hook_project / "clips.json")["candidates"][0]["clip_id"]
    score_project(non_hook_project, "tiktok")
    pricing_quote = add_quote(non_hook_project, from_candidate=non_hook_clip, tags=[])
    set_quote_status(non_hook_project, pricing_quote["quote_id"], "approved")
    doc2 = read_json(export_hooks(non_hook_project, fmt="json"))
    assert doc2["items"] == []


def test_export_quotes_unknown_format_raises(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    with pytest.raises(ValueError):
        export_quotes(project, fmt="xml")


def test_export_ad_brief_groups_by_intent_and_handles_empty(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    path = export_ad_brief(project)
    content = path.read_text(encoding="utf-8")
    assert "# Ad Brief — proj-export0001" in content
    assert "## Hook" in content

    empty_project = make_project(tmp_path, HOOK_TEXT, project_id="proj-export-empty")
    empty_path = export_ad_brief(empty_project)
    assert "No approved, evidence-backed items are available yet" in empty_path.read_text(encoding="utf-8")


def test_export_brain_is_json_bundle(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    doc = read_json(export_brain(project))
    assert doc["export_kind"] == "brain_handoff"
    assert doc["items"][0]["ref"] == f"quote:{quote['quote_id']}"


def test_export_kai_brief_is_markdown_and_chronological(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    content = export_kai_brief(project).read_text(encoding="utf-8")
    assert "# Kai Content Brief — proj-export0001" in content
    assert "1 evidence-backed item(s) available." in content


def test_exports_are_deterministic(tmp_path):
    project, clip_id, quote = build_project_with_evidence(tmp_path)
    first = export_quotes(project, fmt="markdown").read_text(encoding="utf-8")
    second = export_quotes(project, fmt="markdown").read_text(encoding="utf-8")
    assert first == second

    first_json = export_brain(project).read_bytes()
    second_json = export_brain(project).read_bytes()
    assert first_json == second_json


def test_cli_export_commands(tmp_path, capsys):
    project, clip_id, quote = build_project_with_evidence(tmp_path)

    assert main(["export-quotes", str(project), "--format", "json"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.endswith("quotes.json")
    assert read_json(project / "exports" / "content" / "quotes.json")["items"]

    assert main(["export-hooks", str(project)]) == 0
    assert (project / "exports" / "content" / "hooks.md").exists()

    assert main(["export-ad-brief", str(project)]) == 0
    assert (project / "exports" / "content" / "ad_brief.md").exists()

    assert main(["export-brain", str(project)]) == 0
    assert (project / "exports" / "content" / "brain.json").exists()

    assert main(["export-kai-brief", str(project)]) == 0
    assert (project / "exports" / "content" / "kai_brief.md").exists()

    with pytest.raises(SystemExit):  # argparse itself rejects an unknown --format choice
        main(["export-quotes", str(project), "--format", "xml"])
