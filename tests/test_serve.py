"""Served dashboard editor API (Phase 4: the dashboard IS the editor).

Invariants under test:

* Every API endpoint wraps an existing sidecar writer — approvals, edit ops,
  speech candidates — so signatures, reject rules, and review-only policy hold.
* Media is served only from inside the projects directory (traversal rejected).
* Every successful mutation rebuilds the static dashboard.
* The API is additive: the static dashboard build works unchanged without it.
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from video_review_os.assembly import build_assemblies
from video_review_os.config import VideoReviewConfig
from video_review_os.dashboard import build_dashboard
from video_review_os.serve import _make_handler
from video_review_os.utils import atomic_write_json, read_json

SHA = "a" * 64
PROJECT_ID = "sample-aaaaaaaaaaaa"


def _words_from(text: str, start: float = 0.0, duration: float = 0.4, gap: float = 0.1):
    words = []
    cursor = start
    for token in text.split():
        words.append({"word": token, "start": round(cursor, 3), "end": round(cursor + duration, 3), "confidence": 0.9})
        cursor += duration + gap
    return words


@pytest.fixture()
def config(tmp_path: Path) -> VideoReviewConfig:
    cfg = VideoReviewConfig()
    return replace(
        cfg,
        paths=replace(
            cfg.paths,
            watch_dir=tmp_path / "raw",
            projects_dir=tmp_path / "projects",
            dashboard_dir=tmp_path / "dashboard",
        ),
    )


@pytest.fixture()
def project(config: VideoReviewConfig) -> Path:
    project_dir = config.paths.projects_dir / PROJECT_ID
    project_dir.mkdir(parents=True)
    atomic_write_json(
        project_dir / "source.json",
        {
            "project_id": PROJECT_ID,
            "source": {"filename": "sample.mp4", "sha256": SHA, "active_path": str(project_dir / "sample.mp4")},
            "media": {"ok": True, "duration_seconds": 40.0},
        },
    )
    atomic_write_json(
        project_dir / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": PROJECT_ID,
            "source_sha256": SHA,
            "segments": [{"start": 0.0, "end": 8.0, "text": "today we talk about the best part of the whole show"}],
            "words": _words_from("today we talk about the best part of the whole show"),
        },
    )
    atomic_write_json(
        project_dir / "clips.json",
        {
            "schema_version": "video_review_os.clips.v2",
            "project_id": PROJECT_ID,
            "source_sha256": SHA,
            "candidates": [
                {
                    "clip_id": "clip-001",
                    "project_id": PROJECT_ID,
                    "source_sha256": SHA,
                    "start": 0.0,
                    "end": 8.0,
                    "text": "today we talk about the best part of the whole show",
                    "text_sha256": "t-clip-001",
                    "decision": "keep",
                    "quality_gate": {"decision": "keep", "score": 80, "flags": [], "repair_ops": []},
                },
                {
                    "clip_id": "clip-002",
                    "project_id": PROJECT_ID,
                    "source_sha256": SHA,
                    "start": 10.0,
                    "end": 14.0,
                    "text": "second moment",
                    "text_sha256": "t-clip-002",
                    "decision": "keep",
                    "quality_gate": {"decision": "keep", "score": 70, "flags": [], "repair_ops": []},
                },
            ],
        },
    )
    atomic_write_json(
        project_dir / "storyboard.json",
        {
            "schema_version": "video_review_os.storyboard.v1",
            "provider": "test",
            "assemblies": [
                {
                    "assembly_id": "asm-001",
                    "ordering": ["clip-001", "clip-002"],
                    "bridge_cards": [],
                    "title_card": {"text": "Best part", "duration": 2.0},
                }
            ],
        },
    )
    build_assemblies(project_dir, config)
    return project_dir


@pytest.fixture()
def server(config: VideoReviewConfig, project: Path):
    build_dashboard(config)
    handler = _make_handler(config, config.paths.dashboard_dir)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base
    httpd.shutdown()
    thread.join(timeout=5)


def _get(base: str, path: str, headers: dict | None = None):
    request = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def _post(base: str, path: str, payload=None, raw: bytes | None = None):
    body = raw if raw is not None else json.dumps(payload or {}).encode()
    request = urllib.request.Request(
        base + path, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def _dashboard_project(config: VideoReviewConfig):
    data = read_json(config.paths.dashboard_dir / "dashboard.json")
    return data["projects"][0]


# ---------------------------------------------------------------- health + static


def test_health_reports_editor(server):
    status, _, body = _get(server, "/api/health")
    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True and payload["editor"] is True


def test_static_dashboard_is_served(server):
    status, headers, body = _get(server, "/")
    assert status == 200
    assert b"Video Review OS" in body
    # The dashboard rebuilds sub-second on mutations; caching it would let a
    # revalidating reload 304 into stale state. Media stays cacheable.
    assert headers["Cache-Control"] == "no-store"


def test_dashboard_reload_never_304s_after_mutation(server, config, project):
    import email.utils

    status, headers, _ = _get(server, "/")
    assert status == 200
    # Simulate the browser revalidating with the Last-Modified it saw, after a
    # same-second mutation rebuilt the dashboard.
    _post(server, "/api/approve-clip", {"project": PROJECT_ID, "clip_id": "clip-001"})
    conditional = {"If-Modified-Since": email.utils.formatdate(usegmt=True)}
    status, headers, body = _get(server, "/", headers=conditional)
    assert status == 200
    assert b"Video Review OS" in body


def test_unknown_api_endpoint_404s(server):
    status, payload = _post(server, "/api/definitely-not-a-thing", {})
    assert status == 404
    assert payload["ok"] is False


# ---------------------------------------------------------------- media serving


def test_media_serves_project_files_with_ranges(server, project):
    blob = bytes(range(256))
    target = project / "renders" / "assemblies"
    target.mkdir(parents=True)
    (target / "asm-001.mp4").write_bytes(blob)

    status, headers, body = _get(server, f"/media/{PROJECT_ID}/renders/assemblies/asm-001.mp4")
    assert status == 200
    assert body == blob
    assert headers["Accept-Ranges"] == "bytes"

    status, headers, body = _get(
        server, f"/media/{PROJECT_ID}/renders/assemblies/asm-001.mp4", headers={"Range": "bytes=10-19"}
    )
    assert status == 206
    assert body == blob[10:20]
    assert headers["Content-Range"] == f"bytes 10-19/{len(blob)}"

    # suffix range: the last 16 bytes
    status, _, body = _get(
        server, f"/media/{PROJECT_ID}/renders/assemblies/asm-001.mp4", headers={"Range": "bytes=-16"}
    )
    assert status == 206
    assert body == blob[-16:]


def test_media_path_traversal_is_rejected(server, config, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve me")
    for probe in (
        "/media/../secret.txt",
        "/media/%2e%2e/secret.txt",
        f"/media/{PROJECT_ID}/../../secret.txt",
        f"/media/{PROJECT_ID}/%2e%2e/%2e%2e/secret.txt",
    ):
        status, _, body = _get(server, probe)
        assert status == 404, probe
        assert b"do not serve me" not in body


def test_media_missing_file_404s(server):
    status, _, _ = _get(server, f"/media/{PROJECT_ID}/renders/nope.mp4")
    assert status == 404


# ---------------------------------------------------------------- approvals


def test_approve_clip_writes_approval_and_rebuilds_dashboard(server, config, project):
    status, payload = _post(server, "/api/approve-clip", {"project": PROJECT_ID, "clip_id": "clip-001"})
    assert status == 200 and payload["ok"] is True

    approvals = read_json(project / "approvals.json")
    assert approvals["approvals"][0]["clip_id"] == "clip-001"
    assert approvals["approvals"][0]["status"] == "approved"
    assert approvals["approvals"][0]["publish_allowed"] is False
    assert approvals["approvals"][0]["reviewer"] == "dashboard"

    summary = _dashboard_project(config)
    by_id = {c["clip_id"]: c for c in summary["candidates"]}
    assert by_id["clip-001"]["approval_status"] == "approved"


def test_approve_assembly_signature_bound(server, config, project):
    status, payload = _post(server, "/api/approve-assembly", {"project": PROJECT_ID, "assembly_id": "asm-001"})
    assert status == 200 and payload["ok"] is True
    assembly = read_json(project / "assemblies.json")["assemblies"][0]
    approval = read_json(project / "approvals.json")["approvals"][0]
    assert approval["approval_key"] == assembly["assembly_signature"]
    assert _dashboard_project(config)["assemblies"][0]["approval_status"] == "approved"


def test_approve_unknown_clip_400s(server):
    status, payload = _post(server, "/api/approve-clip", {"project": PROJECT_ID, "clip_id": "clip-999"})
    assert status == 400
    assert "clip-999" in payload["error"]


# ---------------------------------------------------------------- production review


def test_production_review_check_api_writes_evidence(server, config, project):
    from video_review_os.production_review import initialize_review

    initialize_review(project, reviewer="Reviewer")
    status, payload = _post(
        server,
        "/api/review-check",
        {
            "project": PROJECT_ID,
            "check_id": "audio_integrity",
            "status": "pass",
            "reviewer": "Reviewer",
            "evidence": ["timestamp:00:00-00:40"],
        },
    )
    assert status == 200 and payload["ok"] is True
    review = read_json(project / "production_review.json")
    check = next(item for item in review["checks"] if item["id"] == "audio_integrity")
    assert check["status"] == "pass"
    assert check["evidence"] == ["timestamp:00:00-00:40"]
    assert _dashboard_project(config)["production_review"]["decision"] == "pending"


def test_production_review_finalize_api_blocks_pending_checks(server, project):
    from video_review_os.production_review import initialize_review

    initialize_review(project, reviewer="Reviewer")
    status, payload = _post(
        server,
        "/api/review-finalize",
        {"project": PROJECT_ID, "reviewer": "Reviewer"},
    )
    assert status == 400
    assert "pending=" in payload["error"]


# ---------------------------------------------------------------- speech clip creation


def test_speech_clip_from_word_selection(server, config, project):
    status, payload = _post(
        server,
        "/api/speech-clip",
        {"project": PROJECT_ID, "start_word": 4, "end_word": 6, "margin_before": 0.4, "margin_after": 0.4},
    )
    assert status == 200
    assert payload["clip_id"] == "speech-001"

    candidate = read_json(project / "clips.json")["candidates"][-1]
    assert candidate["provenance"]["origin"] == "transcript_selection"
    assert candidate["provenance"]["matched_words"] == [4, 5, 6]
    assert candidate["quality_gate"]["decision"] == candidate["decision"]
    # visible on the rebuilt dashboard, labeled with speech provenance
    summary = _dashboard_project(config)
    assert any(c["clip_id"] == "speech-001" for c in summary["candidates"])


def test_speech_clip_from_query(server, project):
    status, payload = _post(server, "/api/speech-clip", {"project": PROJECT_ID, "query": "the best part"})
    assert status == 200
    candidate = read_json(project / "clips.json")["candidates"][-1]
    assert candidate["provenance"]["origin"] == "search"
    assert candidate["provenance"]["query"] == "the best part"


def test_speech_clip_requires_query_or_range(server):
    status, payload = _post(server, "/api/speech-clip", {"project": PROJECT_ID})
    assert status == 400
    assert "query" in payload["error"]


# ---------------------------------------------------------------- edit ops loop


def test_edit_reassemble_loop_applies_and_invalidates(server, config, project):
    assemblies = read_json(project / "assemblies.json")
    assembly = assemblies["assemblies"][0]
    signature_before = assembly["assembly_signature"]
    source_uid = next(s["segment_uid"] for s in assembly["segments"] if s["kind"] == "source")

    # approve first, then edit: the approval must not survive the re-cut
    _post(server, "/api/approve-assembly", {"project": PROJECT_ID, "assembly_id": "asm-001"})

    status, payload = _post(
        server,
        "/api/edit",
        {"project": PROJECT_ID, "assembly_id": "asm-001", "segment_uid": source_uid, "op": "nudge_in", "delta": 0.5},
    )
    assert status == 200
    edits = read_json(project / "assembly_edits.json")["edits"]
    assert edits[0]["op"] == "nudge_in" and edits[0]["segment_uid"] == source_uid

    # pending edit is visible on the dashboard before re-assembly
    summary = _dashboard_project(config)
    assert len(summary["assemblies"][0]["pending_edits"]) == 1

    status, payload = _post(server, "/api/reassemble", {"project": PROJECT_ID})
    assert status == 200
    reassembled = read_json(project / "assemblies.json")["assemblies"][0]
    assert reassembled["applied_edits"][0]["segment_uid"] == source_uid
    edited = next(s for s in reassembled["segments"] if s["segment_uid"] == source_uid)
    assert edited["start"] == 0.5
    assert reassembled["assembly_signature"] != signature_before
    # the stale approval no longer matches the new signature, and the edit is no
    # longer "pending" (it stays in the sidecar, but is reflected in the assembly)
    summary = _dashboard_project(config)["assemblies"][0]
    assert summary["approval_status"] == "unreviewed"
    assert summary["pending_edits"] == []
    assert summary["applied_edits"][0]["segment_uid"] == source_uid


def test_invalid_edit_op_400s_and_writes_nothing(server, project):
    status, payload = _post(
        server,
        "/api/edit",
        {"project": PROJECT_ID, "assembly_id": "asm-001", "segment_uid": "abc", "op": "explode"},
    )
    assert status == 400
    assert not (project / "assembly_edits.json").exists()


def test_clear_edits(server, project):
    assembly = read_json(project / "assemblies.json")["assemblies"][0]
    uid = assembly["segments"][0]["segment_uid"]
    _post(server, "/api/edit", {"project": PROJECT_ID, "assembly_id": "asm-001", "segment_uid": uid, "op": "drop"})
    assert read_json(project / "assembly_edits.json")["edits"]
    status, _ = _post(server, "/api/clear-edits", {"project": PROJECT_ID, "assembly_id": "asm-001"})
    assert status == 200
    assert read_json(project / "assembly_edits.json")["edits"] == []


# ---------------------------------------------------------------- render


def test_render_dry_run_writes_manifest(server, project):
    status, payload = _post(server, "/api/render", {"project": PROJECT_ID, "dry_run": True})
    assert status == 200
    renders = read_json(project / "assembly_renders.json")["renders"]
    assert renders and renders[0]["status"] == "dry-run"


# ---------------------------------------------------------------- project addressing


def test_unknown_project_404s(server):
    status, payload = _post(server, "/api/approve-clip", {"project": "nope", "clip_id": "clip-001"})
    assert status == 404


def test_project_name_with_path_separators_is_rejected(server, config, tmp_path):
    # a sibling directory outside projects_dir must not be addressable
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "source.json").write_text("{}")
    for name in ("../outside", "a/b", "..", "."):
        status, payload = _post(server, "/api/approve-clip", {"project": name, "clip_id": "clip-001"})
        assert status in (400, 404), name
        assert payload["ok"] is False


def test_bad_json_body_400s(server):
    status, payload = _post(server, "/api/approve-clip", raw=b"{not json")
    assert status == 400
    assert "JSON" in payload["error"]


def test_missing_fields_400(server):
    status, payload = _post(server, "/api/approve-clip", {"project": PROJECT_ID})
    assert status == 400
    assert "clip_id" in payload["error"]
