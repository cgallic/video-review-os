import pytest

from video_review_os.approval import approve_assembly, approve_clip
from video_review_os.assembly import build_assemblies
from video_review_os.cli import main
from video_review_os.clip_select import select_project_clips
from video_review_os.config import VideoReviewConfig
from video_review_os.export import export_assemblies
from video_review_os.lineage import build_graph, check_staleness, describe_ref, list_refs
from video_review_os.posting import create_assembly_post_queue
from video_review_os.quote import add_quote
from video_review_os.storyboard import propose_storyboard
from video_review_os.utils import atomic_write_json, read_json

SHA = "9" * 64
TEXT = (
    "today we are going to talk about the best part of the whole show which is honestly "
    "the moment everyone remembers most because it changed how we think about the work"
)


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9):
    words = []
    cursor = start
    for token in text.split():
        words.append(
            {"word": token, "start": round(cursor, 3), "end": round(cursor + duration, 3), "confidence": confidence}
        )
        cursor += duration + gap
    return words


def make_project(tmp_path, project_id="proj-lineage001"):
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
            "words": words_from(TEXT),
            "errors": [],
            "metadata": {},
        },
    )
    return project


def build_full_chain(tmp_path, project_id="proj-lineage001"):
    """A project carried all the way through: source -> transcript -> candidate ->
    quote / storyboard -> assembly -> (hand-written) render -> export -> post_queue
    -> approval. Rendering itself needs ffmpeg, so the render record is hand-written
    with the real assembly_signature rather than actually invoked."""
    project = make_project(tmp_path, project_id)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    candidates = read_json(project / "clips.json")["candidates"]
    keepable = next(c for c in candidates if c["decision"] != "reject")
    quote = add_quote(project, from_candidate=keepable["clip_id"], tags=["hook"])
    propose_storyboard(project, config)
    build_assemblies(project, config)
    assembly = read_json(project / "assemblies.json")["assemblies"][0]
    approve_assembly(project, assembly["assembly_id"], "tester", "")
    atomic_write_json(
        project / "assembly_renders.json",
        {
            "schema_version": "video_review_os.assembly_renders.v1",
            "renders": [
                {
                    "assembly_id": assembly["assembly_id"],
                    "status": "rendered",
                    "assembly_signature": assembly["assembly_signature"],
                    "output_path": str(project / "renders" / "assemblies" / f"{assembly['assembly_id']}.mp4"),
                }
            ],
        },
    )
    export_assemblies(project, config, ["otio"])
    create_assembly_post_queue(project, platform="generic")
    return project, config, keepable, quote, assembly


def test_build_graph_covers_the_full_chain(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)
    nodes = build_graph(project)

    source_ref = f"source:{SHA}"
    transcript_ref = "transcript:proj-lineage001"
    candidate_ref = f"candidate:{candidate['clip_id']}"
    quote_ref = f"quote:{quote['quote_id']}"
    storyboard_ref = f"storyboard:{assembly['assembly_id']}"
    assembly_ref = f"assembly:{assembly['assembly_id']}"
    render_ref = f"render:{assembly['assembly_id']}"
    export_ref = f"export:{assembly['assembly_id']}:otio"
    post_queue_ref = f"post_queue:{assembly['assembly_id']}"
    approval_ref = f"approval:assembly:{assembly['assembly_id']}"

    for ref in (
        source_ref,
        transcript_ref,
        candidate_ref,
        quote_ref,
        storyboard_ref,
        assembly_ref,
        render_ref,
        export_ref,
        post_queue_ref,
        approval_ref,
    ):
        assert ref in nodes, ref

    assert set(nodes[candidate_ref]["parents"]) == {source_ref, transcript_ref}
    assert quote_ref in [c for c in nodes if nodes[c]["kind"] == "quote"]
    assert candidate_ref in nodes[quote_ref]["parents"]
    assert candidate_ref in nodes[assembly_ref]["parents"]
    assert storyboard_ref in nodes[assembly_ref]["parents"]
    assert nodes[render_ref]["parents"] == [assembly_ref]
    assert nodes[export_ref]["parents"] == [assembly_ref]
    assert nodes[post_queue_ref]["parents"] == [render_ref]
    assert nodes[approval_ref]["parents"] == [assembly_ref]


def test_describe_ref_ancestors_and_children(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)
    candidate_ref = f"candidate:{candidate['clip_id']}"
    result = describe_ref(project, candidate_ref)

    source_ref = f"source:{SHA}"
    transcript_ref = "transcript:proj-lineage001"
    assert source_ref in result["ancestors"]
    assert transcript_ref in result["ancestors"]
    assert result["node"]["kind"] == "candidate_clip"

    assert f"quote:{quote['quote_id']}" in result["children"]
    assert f"assembly:{assembly['assembly_id']}" in result["children"]


def test_describe_unknown_ref_raises(tmp_path):
    project = make_project(tmp_path)
    with pytest.raises(ValueError):
        describe_ref(project, "candidate:does-not-exist")


def test_partial_project_only_has_available_nodes(tmp_path):
    project = tmp_path / "proj-partial"
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {"project_id": "proj-partial", "source": {"filename": "x.mp4", "sha256": SHA, "active_path": "x.mp4"}, "media": {}},
    )
    nodes = build_graph(project)
    assert list(nodes.keys()) == [f"source:{SHA}"]


def test_list_refs_is_sorted(tmp_path):
    project, *_ = build_full_chain(tmp_path)
    refs = list_refs(project)
    assert refs == sorted(refs)
    assert len(refs) == len(set(refs))


def test_check_staleness_clean_project_has_no_findings(tmp_path):
    project, *_ = build_full_chain(tmp_path)
    assert check_staleness(project) == []


def test_check_staleness_flags_candidate_range_drift_after_approval(tmp_path):
    project = make_project(tmp_path)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]
    approve_clip(project, clip_id, "tester")

    # simulate re-running select-clips with a shifted range for the same clip_id
    clips_doc = read_json(project / "clips.json")
    clips_doc["candidates"][0]["start"] += 1.0
    clips_doc["candidates"][0]["end"] += 1.0
    atomic_write_json(project / "clips.json", clips_doc)

    findings = check_staleness(project)
    assert any(f["ref"] == f"approval:clip:{clip_id}" and "key mismatch" in f["reason"] for f in findings)


def test_check_staleness_flags_missing_candidate(tmp_path):
    project = make_project(tmp_path)
    config = VideoReviewConfig()
    select_project_clips(project, config)
    clip_id = read_json(project / "clips.json")["candidates"][0]["clip_id"]
    approve_clip(project, clip_id, "tester")

    clips_doc = read_json(project / "clips.json")
    clips_doc["candidates"] = []
    atomic_write_json(project / "clips.json", clips_doc)

    findings = check_staleness(project)
    assert {"ref": f"approval:clip:{clip_id}", "reason": "candidate no longer exists"} in findings


def test_check_staleness_flags_assembly_signature_mismatch(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)

    assemblies_doc = read_json(project / "assemblies.json")
    assemblies_doc["assemblies"][0]["assembly_signature"] = "sig-that-no-longer-matches"
    atomic_write_json(project / "assemblies.json", assemblies_doc)

    findings = check_staleness(project)
    ref = f"approval:assembly:{assembly['assembly_id']}"
    assert any(f["ref"] == ref and "signature mismatch" in f["reason"] for f in findings)


def test_check_staleness_flags_quote_range_drift(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)

    clips_doc = read_json(project / "clips.json")
    for item in clips_doc["candidates"]:
        if item["clip_id"] == candidate["clip_id"]:
            item["start"] += 2.0
            item["end"] += 2.0
    atomic_write_json(project / "clips.json", clips_doc)

    findings = check_staleness(project)
    ref = f"quote:{quote['quote_id']}"
    assert any(f["ref"] == ref and "range changed" in f["reason"] for f in findings)


def test_check_staleness_ignores_rejected_and_superseded_quotes(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)
    from video_review_os.quote import set_quote_status

    set_quote_status(project, quote["quote_id"], "rejected")
    clips_doc = read_json(project / "clips.json")
    for item in clips_doc["candidates"]:
        item["start"] += 5.0
        item["end"] += 5.0
    atomic_write_json(project / "clips.json", clips_doc)

    findings = check_staleness(project)
    assert not any(f["ref"] == f"quote:{quote['quote_id']}" for f in findings)


def test_check_staleness_flags_source_change_for_quotes(tmp_path):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)
    source_doc = read_json(project / "source.json")
    source_doc["source"]["sha256"] = "0" * 64
    atomic_write_json(project / "source.json", source_doc)

    findings = check_staleness(project)
    assert any(f["ref"] == f"quote:{quote['quote_id']}" and "source video changed" in f["reason"] for f in findings)


def test_cli_lineage_list_describe_and_stale(tmp_path, capsys):
    project, config, candidate, quote, assembly = build_full_chain(tmp_path)
    candidate_ref = f"candidate:{candidate['clip_id']}"

    assert main(["lineage", str(project)]) == 0
    out = capsys.readouterr().out
    assert candidate_ref in out
    assert f"quote:{quote['quote_id']}" in out

    assert main(["lineage", str(project), candidate_ref]) == 0
    out2 = capsys.readouterr().out
    assert "ancestors:" in out2
    assert "children:" in out2
    assert f"source:{SHA}" in out2

    assert main(["lineage", str(project), "candidate:not-a-real-clip"]) == 1

    assert main(["lineage", str(project), "--stale"]) == 0
    out3 = capsys.readouterr().out
    assert "0 stale finding(s)" in out3
