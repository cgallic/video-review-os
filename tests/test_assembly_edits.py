"""Human-in-the-loop assembly edit ops: stable segment uids + assembly_edits.json.

Invariants under test:

* segment_uid is stable across re-assembly (content hash, never an array index).
* Every applied edit changes ``assembly_signature`` vs the unedited assembly, so a
  stale approval can never carry forward onto an edited cut.
* Stale uids land in ``unmatched_edits`` with a reason; they are never guessed.
* An assembly always keeps >= 1 source segment; edits can never resurrect a reject.
"""

from __future__ import annotations

import json
from pathlib import Path

from video_review_os.approval import approve_assembly, assembly_approval_status, load_approvals
from video_review_os.assembly import build_assemblies
from video_review_os.cli import main as cli_main
from video_review_os.config import VideoReviewConfig
from video_review_os.edits import (
    EDITS_SCHEMA_VERSION,
    add_assembly_edit,
    clear_assembly_edits,
    load_assembly_edits,
)

MEDIA_DURATION = 40.0


def _cfg() -> VideoReviewConfig:
    return VideoReviewConfig()


def _candidate(clip_id, decision, start, end, ops=None):
    return {
        "clip_id": clip_id,
        "decision": decision,
        "source_sha256": "src",
        "start": start,
        "end": end,
        "text": clip_id,
        "text_sha256": f"t-{clip_id}",
        "quality_gate": {"decision": decision, "repair_ops": ops or []},
    }


def _write_project(project_dir: Path, *, ordering=None, bridge_text="Bridge card", title_text="Title card"):
    (project_dir / "source.json").write_text(
        json.dumps(
            {
                "project_id": "sample",
                "source": {
                    "sha256": "src",
                    "filename": "sample.mp4",
                    "active_path": str(project_dir / "sample.mp4"),
                },
                "media": {"ok": True, "duration_seconds": MEDIA_DURATION},
            }
        ),
        encoding="utf-8",
    )
    candidates = [
        _candidate("clip-001", "keep", 0.0, 10.0),
        _candidate("clip-002", "trim", 15.0, 25.0),
        _candidate("clip-003", "reject", 30.0, 35.0),
    ]
    (project_dir / "clips.json").write_text(
        json.dumps({"project_id": "sample", "source_sha256": "src", "candidates": candidates}),
        encoding="utf-8",
    )
    (project_dir / "storyboard.json").write_text(
        json.dumps(
            {
                "schema_version": "video_review_os.storyboard.v1",
                "provider": "fallback",
                "assemblies": [
                    {
                        "assembly_id": "asm-001",
                        "ordering": ordering or ["clip-001", "clip-002", "clip-003"],
                        "bridge_cards": [{"after_clip_id": "clip-001", "text": bridge_text, "kind": "bridge"}],
                        "title_card": {"text": title_text},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def _assemble(project_dir: Path) -> dict:
    out = build_assemblies(project_dir, _cfg())
    return json.loads(out.read_text(encoding="utf-8"))


def _asm(artifact: dict, assembly_id: str = "asm-001") -> dict:
    return next(a for a in artifact["assemblies"] if a["assembly_id"] == assembly_id)


def _seg_by_clip(assembly: dict, clip_id: str) -> dict:
    return next(s for s in assembly["segments"] if s.get("from_clip_id") == clip_id)


def _card_seg(assembly: dict, card_kind: str) -> dict:
    return next(s for s in assembly["segments"] if s.get("kind") == "card" and s.get("card_kind") == card_kind)


def test_schema_bumped_and_every_segment_has_a_uid(tmp_path):
    _write_project(tmp_path)
    artifact = _assemble(tmp_path)
    assert artifact["schema_version"] == "video_review_os.assemblies.v2"
    assembly = _asm(artifact)
    uids = [seg["segment_uid"] for seg in assembly["segments"]]
    assert all(uids)
    assert len(set(uids)) == len(uids)


def test_segment_uids_are_stable_across_reassembly(tmp_path):
    _write_project(tmp_path)
    first = _asm(_assemble(tmp_path))
    second = _asm(_assemble(tmp_path))
    assert [s["segment_uid"] for s in first["segments"]] == [s["segment_uid"] for s in second["segments"]]


def test_identical_repeated_cards_get_stable_ordinal_suffixes(tmp_path):
    # Title and bridge with the same text and different kinds differ; force a true
    # collision with two identical bridge cards.
    _write_project(tmp_path)
    storyboard = json.loads((tmp_path / "storyboard.json").read_text(encoding="utf-8"))
    storyboard["assemblies"][0]["bridge_cards"] = [
        {"after_clip_id": "clip-001", "text": "Same", "kind": "bridge"},
        {"after_clip_id": "clip-002", "text": "Same", "kind": "bridge"},
    ]
    (tmp_path / "storyboard.json").write_text(json.dumps(storyboard), encoding="utf-8")
    assembly = _asm(_assemble(tmp_path))
    card_uids = [s["segment_uid"] for s in assembly["segments"] if s.get("card_kind") == "bridge"]
    assert len(card_uids) == 2
    assert card_uids[1] == f"{card_uids[0]}-1"
    again = _asm(_assemble(tmp_path))
    assert [s["segment_uid"] for s in again["segments"] if s.get("card_kind") == "bridge"] == card_uids


def test_nudge_in_moves_segment_start_and_keeps_uid(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-001")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "nudge_in", delta=2.0)
    edited = _asm(_assemble(tmp_path))
    edited_seg = _seg_by_clip(edited, "clip-001")
    assert edited_seg["start"] == 2.0
    assert edited_seg["end"] == 10.0
    # The nudged segment keeps its pre-edit uid across re-assembly.
    assert edited_seg["segment_uid"] == seg["segment_uid"]
    assert any(e["op"] == "nudge_in" and e["clamped"] is False for e in edited["applied_edits"])
    assert edited["assembly_signature"] != base["assembly_signature"]


def test_nudge_in_that_would_invert_the_range_is_clamped_not_dropped(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-001")  # 0.0 .. 10.0
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "nudge_in", delta=999.0)
    edited = _asm(_assemble(tmp_path))
    edited_seg = _seg_by_clip(edited, "clip-001")
    assert edited_seg["start"] < edited_seg["end"]
    assert edited_seg["end"] == 10.0
    applied = next(e for e in edited["applied_edits"] if e["op"] == "nudge_in")
    assert applied["clamped"] is True


def test_nudge_out_extends_and_clamps_to_media_duration(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-002")  # 15.0 .. 25.0, media is 40s
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "nudge_out", delta=999.0)
    edited = _asm(_assemble(tmp_path))
    edited_seg = _seg_by_clip(edited, "clip-002")
    assert edited_seg["end"] == MEDIA_DURATION
    applied = next(e for e in edited["applied_edits"] if e["op"] == "nudge_out")
    assert applied["clamped"] is True
    assert edited["assembly_signature"] != base["assembly_signature"]


def test_nudge_out_negative_never_inverts(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-002")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "nudge_out", delta=-999.0)
    edited_seg = _seg_by_clip(_asm(_assemble(tmp_path)), "clip-002")
    assert edited_seg["start"] < edited_seg["end"]
    assert edited_seg["start"] == 15.0


def test_nudge_in_never_goes_below_zero(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-001")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "nudge_in", delta=-999.0)
    edited_seg = _seg_by_clip(_asm(_assemble(tmp_path)), "clip-001")
    assert edited_seg["start"] == 0.0


def test_drop_removes_segment_and_changes_signature(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-002")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "drop")
    edited = _asm(_assemble(tmp_path))
    assert not any(s.get("from_clip_id") == "clip-002" for s in edited["segments"])
    assert any(e["op"] == "drop" for e in edited["applied_edits"])
    assert edited["unmatched_edits"] == []
    assert edited["assembly_signature"] != base["assembly_signature"]


def test_drop_refuses_to_remove_the_last_source_segment(tmp_path):
    _write_project(tmp_path, ordering=["clip-001"])
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-001")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "drop")
    edited = _asm(_assemble(tmp_path))
    # The segment is still there; the refused drop is recorded, never silently eaten.
    assert any(s.get("from_clip_id") == "clip-001" for s in edited["segments"])
    refused = next(e for e in edited["unmatched_edits"] if e["op"] == "drop")
    assert "last source segment" in refused["reason"]
    assert edited["applied_edits"] == []
    # A refused edit changes nothing that renders, so approval stays valid.
    assert edited["assembly_signature"] == base["assembly_signature"]


def test_move_reorders_segments(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-002")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "move", to_position=0)
    edited = _asm(_assemble(tmp_path))
    assert edited["segments"][0]["from_clip_id"] == "clip-002"
    assert edited["assembly_signature"] != base["assembly_signature"]


def test_set_card_text_updates_text_and_regenerates_svg(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    card = _card_seg(base, "bridge")
    add_assembly_edit(tmp_path, "asm-001", card["segment_uid"], "set_card_text", text="Two weeks later")
    edited = _asm(_assemble(tmp_path))
    edited_card = _card_seg(edited, "bridge")
    assert edited_card["text"] == "Two weeks later"
    svg = Path(edited_card["svg_path"]).read_text(encoding="utf-8")
    assert "Two weeks later" in svg
    assert "Bridge card" not in svg
    assert edited["assembly_signature"] != base["assembly_signature"]


def test_set_card_text_on_source_segment_is_unmatched(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    seg = _seg_by_clip(base, "clip-001")
    add_assembly_edit(tmp_path, "asm-001", seg["segment_uid"], "set_card_text", text="nope")
    edited = _asm(_assemble(tmp_path))
    assert any(e["op"] == "set_card_text" for e in edited["unmatched_edits"])
    assert edited["assembly_signature"] == base["assembly_signature"]


def test_stale_uid_is_recorded_in_unmatched_edits_never_guessed(tmp_path):
    _write_project(tmp_path)
    _assemble(tmp_path)
    add_assembly_edit(tmp_path, "asm-001", "deadbeef0000", "drop")
    edited = _asm(_assemble(tmp_path))
    stale = next(e for e in edited["unmatched_edits"] if e["segment_uid"] == "deadbeef0000")
    assert "not found" in stale["reason"]
    assert len(edited["segments"]) == len(_asm(_assemble(tmp_path))["segments"])


def test_edit_for_unknown_assembly_id_is_recorded_at_artifact_level(tmp_path):
    _write_project(tmp_path)
    add_assembly_edit(tmp_path, "asm-999", "deadbeef0000", "drop")
    artifact = _assemble(tmp_path)
    orphan = next(e for e in artifact["unmatched_edits"] if e["assembly_id"] == "asm-999")
    assert "assembly_id not found" in orphan["reason"]


def test_edits_never_resurrect_a_reject_clip(tmp_path):
    _write_project(tmp_path)  # ordering includes reject clip-003 (30.0..35.0)
    base = _asm(_assemble(tmp_path))
    assert "clip-003" in base["dropped_reject_clip_ids"]
    # Address the reject clip's would-be segment by its content uid: it must land
    # in unmatched_edits, and the reject footage must never appear.
    from video_review_os.assembly import segment_uid_basis
    from video_review_os.utils import sha256_text

    reject_uid = sha256_text(
        segment_uid_basis({"kind": "source", "source_sha256": "src", "start": 30.0, "end": 35.0})
    )[:12]
    add_assembly_edit(tmp_path, "asm-001", reject_uid, "nudge_out", delta=1.0)
    add_assembly_edit(tmp_path, "asm-001", reject_uid, "move", to_position=0)
    edited = _asm(_assemble(tmp_path))
    assert not any(s.get("from_clip_id") == "clip-003" for s in edited["segments"])
    assert len(edited["unmatched_edits"]) == 2
    assert edited["assembly_signature"] == base["assembly_signature"]


def test_every_edit_op_changes_signature_and_invalidates_approval(tmp_path):
    edits_by_target = [
        ("nudge_in", "clip-001", {"delta": 1.0}),
        ("nudge_out", "clip-001", {"delta": -1.0}),
        ("drop", "clip-002", {}),
        ("move", "clip-002", {"to_position": 0}),
        ("set_card_text", "bridge-card", {"text": "New text"}),
    ]
    for op, target, params in edits_by_target:
        project_dir = tmp_path / op
        project_dir.mkdir()
        _write_project(project_dir)
        base = _asm(_assemble(project_dir))
        approve_assembly(project_dir, "asm-001")
        approvals = load_approvals(project_dir)
        assert assembly_approval_status(base, approvals) == "approved"

        if target == "bridge-card":
            uid = _card_seg(base, "bridge")["segment_uid"]
        else:
            uid = _seg_by_clip(base, target)["segment_uid"]
        add_assembly_edit(project_dir, "asm-001", uid, op, **params)
        edited = _asm(_assemble(project_dir))
        assert edited["assembly_signature"] != base["assembly_signature"], op
        # The stale approval keys on the old signature; the edited cut is unreviewed.
        assert assembly_approval_status(edited, load_approvals(project_dir)) == "unreviewed", op


def test_edits_survive_regeneration_because_sidecar_is_separate(tmp_path):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    uid = _seg_by_clip(base, "clip-001")["segment_uid"]
    add_assembly_edit(tmp_path, "asm-001", uid, "nudge_in", delta=1.5)
    for _ in range(3):  # regenerating assemblies.json never loses or re-applies-double the edit
        edited = _asm(_assemble(tmp_path))
        assert _seg_by_clip(edited, "clip-001")["start"] == 1.5
    sidecar = load_assembly_edits(tmp_path)
    assert sidecar["schema_version"] == EDITS_SCHEMA_VERSION
    assert len(sidecar["edits"]) == 1


def test_clear_assembly_edits_only_clears_that_assembly(tmp_path):
    _write_project(tmp_path)
    add_assembly_edit(tmp_path, "asm-001", "aaaaaaaaaaaa", "drop")
    add_assembly_edit(tmp_path, "asm-002", "bbbbbbbbbbbb", "drop")
    clear_assembly_edits(tmp_path, "asm-001")
    remaining = load_assembly_edits(tmp_path)["edits"]
    assert [e["assembly_id"] for e in remaining] == ["asm-002"]


def test_cli_edit_assembly_writes_sidecar_and_only_sidecar(tmp_path, capsys):
    _write_project(tmp_path)
    base = _asm(_assemble(tmp_path))
    uid = _seg_by_clip(base, "clip-001")["segment_uid"]
    card_uid = _card_seg(base, "bridge")["segment_uid"]
    assemblies_before = (tmp_path / "assemblies.json").read_text(encoding="utf-8")

    rc = cli_main(
        [
            "edit-assembly",
            str(tmp_path),
            "asm-001",
            "--nudge-in",
            f"{uid}:0.5",
            "--card-text",
            f"{card_uid}:Fixed: the colon survives",
            "--note",
            "tighten the open",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "assembly_edits.json" in out
    assert "Re-run `assemble`" in out
    # The command only writes the sidecar; assemblies.json is untouched until re-assembly.
    assert (tmp_path / "assemblies.json").read_text(encoding="utf-8") == assemblies_before
    edits = load_assembly_edits(tmp_path)["edits"]
    assert [e["op"] for e in edits] == ["nudge_in", "set_card_text"]
    assert edits[1]["text"] == "Fixed: the colon survives"
    assert edits[0]["note"] == "tighten the open"

    edited = _asm(_assemble(tmp_path))
    assert _seg_by_clip(edited, "clip-001")["start"] == 0.5
    assert _card_seg(edited, "bridge")["text"] == "Fixed: the colon survives"


def test_cli_edit_assembly_clear_and_list(tmp_path, capsys):
    _write_project(tmp_path)
    add_assembly_edit(tmp_path, "asm-001", "aaaaaaaaaaaa", "drop")
    rc = cli_main(["edit-assembly", str(tmp_path), "asm-001", "--list"])
    assert rc == 0
    assert '"drop"' in capsys.readouterr().out
    rc = cli_main(["edit-assembly", str(tmp_path), "asm-001", "--clear"])
    assert rc == 0
    assert load_assembly_edits(tmp_path)["edits"] == []
