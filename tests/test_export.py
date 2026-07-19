import json

import pytest

from video_review_os.config import VideoReviewConfig
from video_review_os.export import (
    export_assemblies,
    export_assembly_edl,
    export_assembly_otio,
    seconds_to_timecode,
    source_fps,
)

FPS_23976 = 24000 / 1001


def _cfg():
    return VideoReviewConfig()


def _source(tmp_path, r_frame_rate="30/1"):
    return {
        "project_id": "sample",
        "source": {
            "sha256": "src-sha",
            "filename": "raw.mp4",
            "active_path": str(tmp_path / "raw.mp4"),
        },
        "media": {
            "ok": True,
            "duration_seconds": 120.0,
            "video": {"codec": "h264", "width": 1080, "height": 1920, "r_frame_rate": r_frame_rate},
            "audio": {"codec": "aac", "sample_rate": 48000, "channels": 2},
        },
    }


def _assembly(assembly_id="asm-001", signature="sig-001", decisions=("keep",), renderable=True):
    return {
        "assembly_id": assembly_id,
        "kind": "multi",
        "renderable": renderable,
        "member_decisions": list(decisions),
        "segments": [
            {"kind": "source", "source_sha256": "src-sha", "start": 1.0, "end": 5.5, "from_clip_id": "clip-001"},
            {"kind": "card", "card_kind": "bridge", "text": "Meanwhile...", "duration": 1.6, "svg_path": "cards/x.svg"},
            {"kind": "source", "source_sha256": "src-sha", "start": 10.0, "end": 14.0, "from_clip_id": "clip-002"},
        ],
        "total_duration": 10.1,
        "assembly_signature": signature,
    }


def _write_project(tmp_path, assemblies, r_frame_rate="30/1"):
    (tmp_path / "source.json").write_text(json.dumps(_source(tmp_path, r_frame_rate)), encoding="utf-8")
    (tmp_path / "assemblies.json").write_text(json.dumps({"assemblies": assemblies}), encoding="utf-8")


def _tc_to_frames(tc, nominal_fps):
    hh, mm, ss, ff = (int(part) for part in tc.split(":"))
    return ((hh * 3600 + mm * 60 + ss) * nominal_fps) + ff


# ---------------------------------------------------------------------------
# Timecode math
# ---------------------------------------------------------------------------


def test_timecode_zero():
    assert seconds_to_timecode(0.0, 30.0) == "00:00:00:00"


def test_timecode_sub_frame_rounding():
    # 0.034s at 30fps is 1.02 frames -> rounds to frame 1; 0.016s is 0.48 -> frame 0.
    assert seconds_to_timecode(0.034, 30.0) == "00:00:00:01"
    assert seconds_to_timecode(0.016, 30.0) == "00:00:00:00"


def test_timecode_over_one_hour_no_drift():
    # 3661.5s * 30 = 109845 frames exactly: 1h 1m 1s + 15 frames.
    assert seconds_to_timecode(3661.5, 30.0) == "01:01:01:15"
    # 10 hours at 30fps stays exact under integer frame math.
    assert seconds_to_timecode(36000.0, 30.0) == "10:00:00:00"


def test_timecode_fractional_fps_counts_true_frames_at_nominal_rate():
    # Rounding choice (documented): frames are counted at the TRUE rate
    # (round(seconds * fps)) and formatted non-drop against the nominal integer
    # rate (round(fps) = 24). One hour of real time at 23.976fps is
    # round(86313.686) = 86314 frames = 24 * 3596 + 10 -> the NDF timecode runs
    # ahead of wall clock, which is standard NDF behavior at fractional rates.
    assert seconds_to_timecode(3600.0, FPS_23976) == "00:59:56:10"
    assert seconds_to_timecode(0.0, FPS_23976) == "00:00:00:00"
    # One true frame at 23.976 is 1/23.976s -> frame 1 at nominal 24.
    assert seconds_to_timecode(1.0 / FPS_23976, FPS_23976) == "00:00:00:01"


def test_source_fps_parses_rational_and_falls_back():
    assert source_fps(_source_with_rate("30000/1001")) == pytest.approx(29.97, abs=0.01)
    assert source_fps(_source_with_rate("25/1")) == 25.0
    assert source_fps(_source_with_rate(None)) == 30.0
    assert source_fps(_source_with_rate("0/0")) == 30.0
    assert source_fps({}) == 30.0


def _source_with_rate(rate):
    return {"media": {"video": {"r_frame_rate": rate}}}


# ---------------------------------------------------------------------------
# EDL structure
# ---------------------------------------------------------------------------


def test_edl_structure_events_and_contiguous_record(tmp_path):
    _write_project(tmp_path, [_assembly()])
    source = json.loads((tmp_path / "source.json").read_text(encoding="utf-8"))
    out = export_assembly_edl(tmp_path, _assembly(), source, _cfg())
    assert out == tmp_path / "exports" / "asm-001.edl"
    lines = out.read_text(encoding="utf-8").splitlines()

    assert lines[0] == "TITLE: sample asm-001"
    assert lines[1] == "FCM: NON-DROP FRAME"

    events = [line for line in lines if line[:3].isdigit()]
    assert [line[:3] for line in events] == ["001", "002", "003"]
    # Reels: source segments are AX, the card is BL (black).
    assert events[0].split()[1] == "AX"
    assert events[1].split()[1] == "BL"
    assert events[2].split()[1] == "AX"
    # Every event is a video cut.
    for line in events:
        fields = line.split()
        assert fields[2] == "V"
        assert fields[3] == "C"

    # Source timecodes at 30fps: 1.0-5.5s and 10.0-14.0s.
    assert events[0].split()[4:6] == ["00:00:01:00", "00:00:05:15"]
    assert events[2].split()[4:6] == ["00:00:10:00", "00:00:14:00"]

    # Record track is contiguous: each event's rec_in equals the prior rec_out.
    rec_pairs = [(line.split()[6], line.split()[7]) for line in events]
    assert rec_pairs[0][0] == "00:00:00:00"
    for (prev_in, prev_out), (cur_in, cur_out) in zip(rec_pairs, rec_pairs[1:]):
        assert prev_out == cur_in
        assert _tc_to_frames(cur_out, 30) > _tc_to_frames(cur_in, 30)

    # Comments carry provenance.
    assert lines.count("* FROM CLIP NAME: raw.mp4") == 2
    assert "* CARD: Meanwhile..." in lines


def test_edl_is_deterministic(tmp_path):
    _write_project(tmp_path, [_assembly()])
    source = json.loads((tmp_path / "source.json").read_text(encoding="utf-8"))
    first = export_assembly_edl(tmp_path, _assembly(), source, _cfg()).read_bytes()
    second = export_assembly_edl(tmp_path, _assembly(), source, _cfg()).read_bytes()
    assert first == second


# ---------------------------------------------------------------------------
# OTIO document
# ---------------------------------------------------------------------------


def test_otio_document_schema_and_durations(tmp_path):
    _write_project(tmp_path, [_assembly()])
    source = json.loads((tmp_path / "source.json").read_text(encoding="utf-8"))
    assembly = _assembly()
    out = export_assembly_otio(tmp_path, assembly, source, _cfg())
    assert out == tmp_path / "exports" / "asm-001.otio"
    doc = json.loads(out.read_text(encoding="utf-8"))

    assert doc["OTIO_SCHEMA"] == "Timeline.1"
    assert doc["tracks"]["OTIO_SCHEMA"] == "Stack.1"
    tracks = doc["tracks"]["children"]
    assert len(tracks) == 1
    track = tracks[0]
    assert track["OTIO_SCHEMA"] == "Track.1"
    assert track["kind"] == "Video"

    children = track["children"]
    assert len(children) == len(assembly["segments"])

    clip1, gap, clip2 = children
    assert clip1["OTIO_SCHEMA"] == "Clip.1"
    assert gap["OTIO_SCHEMA"] == "Gap.1"
    assert clip2["OTIO_SCHEMA"] == "Clip.1"

    # Clip 1: 1.0-5.5s at 30fps -> start 30, duration 135 frames.
    src_range = clip1["source_range"]
    assert src_range["OTIO_SCHEMA"] == "TimeRange.1"
    assert src_range["start_time"] == {"OTIO_SCHEMA": "RationalTime.1", "rate": 30.0, "value": 30}
    assert src_range["duration"] == {"OTIO_SCHEMA": "RationalTime.1", "rate": 30.0, "value": 135}
    # Clip 2: 10.0-14.0s -> 120 frames.
    assert clip2["source_range"]["duration"]["value"] == 120

    ref = clip1["media_reference"]
    assert ref["OTIO_SCHEMA"] == "ExternalReference.1"
    assert ref["target_url"] == (tmp_path / "raw.mp4").as_posix()

    # Card gap: 1.6s at 30fps -> 48 frames, marker carries the card text.
    assert gap["source_range"]["duration"]["value"] == 48
    marker = gap["markers"][0]
    assert marker["OTIO_SCHEMA"] == "Marker.2"
    assert marker["name"] == "Meanwhile..."
    assert marker["metadata"]["video_review_os"]["svg_path"] == "cards/x.svg"

    # Provenance metadata under the video_review_os key.
    assert doc["metadata"]["video_review_os"]["assembly_signature"] == "sig-001"
    assert clip1["metadata"]["video_review_os"]["source_sha256"] == "src-sha"


def test_otio_is_deterministic(tmp_path):
    _write_project(tmp_path, [_assembly()])
    source = json.loads((tmp_path / "source.json").read_text(encoding="utf-8"))
    first = export_assembly_otio(tmp_path, _assembly(), source, _cfg()).read_bytes()
    second = export_assembly_otio(tmp_path, _assembly(), source, _cfg()).read_bytes()
    assert first == second
    assert b"created_at" not in first  # no wall-clock values inside the export body


# ---------------------------------------------------------------------------
# Batch export, skips, manifest
# ---------------------------------------------------------------------------


def test_reject_assembly_is_never_exported(tmp_path):
    reject = _assembly(assembly_id="asm-002", signature="sig-002", decisions=("keep", "reject"))
    _write_project(tmp_path, [_assembly(), reject])

    manifest_path = export_assemblies(tmp_path, _cfg(), ["otio", "edl"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert manifest["schema_version"] == "video_review_os.exports.v1"
    assert manifest["reject_never_exported"] is True
    exported_ids = {entry["assembly_id"] for entry in manifest["exports"]}
    assert exported_ids == {"asm-001"}
    assert manifest["skipped"] == [
        {"assembly_id": "asm-002", "reason": "Assembly has a reject member; reject is never exported."}
    ]
    assert not (tmp_path / "exports" / "asm-002.otio").exists()
    assert not (tmp_path / "exports" / "asm-002.edl").exists()

    # Defense in depth: the per-assembly writers refuse a reject assembly outright.
    source = json.loads((tmp_path / "source.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        export_assembly_otio(tmp_path, reject, source, _cfg())
    with pytest.raises(ValueError):
        export_assembly_edl(tmp_path, reject, source, _cfg())


def test_non_renderable_flag_is_skipped_with_reason(tmp_path):
    flagged = _assembly(assembly_id="asm-003", signature="sig-003", renderable=False)
    _write_project(tmp_path, [flagged])
    manifest = json.loads(export_assemblies(tmp_path, _cfg(), ["edl"]).read_text(encoding="utf-8"))
    assert manifest["exports"] == []
    assert manifest["skipped"][0]["reason"] == "Assembly is not marked renderable."


def test_manifest_signatures_match_and_flag_staleness(tmp_path):
    _write_project(tmp_path, [_assembly(), _assembly(assembly_id="asm-002", signature="sig-002")])

    manifest = json.loads(export_assemblies(tmp_path, _cfg(), ["otio", "edl"]).read_text(encoding="utf-8"))
    by_key = {(entry["assembly_id"], entry["format"]): entry for entry in manifest["exports"]}
    assert set(by_key) == {("asm-001", "otio"), ("asm-001", "edl"), ("asm-002", "otio"), ("asm-002", "edl")}
    assert by_key[("asm-001", "otio")]["assembly_signature"] == "sig-001"
    assert all(entry["stale"] is False for entry in manifest["exports"])

    # Re-cut asm-001 (its signature changes), then rebuild exports for asm-002 only:
    # the carried-forward asm-001 entries must be flagged stale.
    _write_project(
        tmp_path,
        [_assembly(signature="sig-001-recut"), _assembly(assembly_id="asm-002", signature="sig-002")],
    )
    manifest = json.loads(
        export_assemblies(tmp_path, _cfg(), ["otio", "edl"], assembly_id="asm-002").read_text(encoding="utf-8")
    )
    by_key = {(entry["assembly_id"], entry["format"]): entry for entry in manifest["exports"]}
    assert by_key[("asm-001", "otio")]["stale"] is True
    assert by_key[("asm-001", "edl")]["stale"] is True
    assert by_key[("asm-002", "otio")]["stale"] is False

    # Re-exporting asm-001 refreshes its signature and clears the flag.
    manifest = json.loads(
        export_assemblies(tmp_path, _cfg(), ["otio"], assembly_id="asm-001").read_text(encoding="utf-8")
    )
    by_key = {(entry["assembly_id"], entry["format"]): entry for entry in manifest["exports"]}
    assert by_key[("asm-001", "otio")]["assembly_signature"] == "sig-001-recut"
    assert by_key[("asm-001", "otio")]["stale"] is False
    # The EDL was not rebuilt, so it stays stale.
    assert by_key[("asm-001", "edl")]["stale"] is True


def test_export_assemblies_rejects_unknown_format_and_missing_assembly(tmp_path):
    _write_project(tmp_path, [_assembly()])
    with pytest.raises(ValueError):
        export_assemblies(tmp_path, _cfg(), ["xml"])
    with pytest.raises(ValueError):
        export_assemblies(tmp_path, _cfg(), ["otio"], assembly_id="asm-999")


def test_cli_export_commands_print_written_paths(tmp_path, capsys):
    _write_project(tmp_path, [_assembly()])
    from video_review_os.cli import main

    assert main(["export-otio", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert str(tmp_path / "exports" / "asm-001.otio") in out
    assert str(tmp_path / "exports" / "exports.json") in out

    assert main(["export-edl", str(tmp_path), "--assembly", "asm-001"]) == 0
    out = capsys.readouterr().out
    assert str(tmp_path / "exports" / "asm-001.edl") in out
