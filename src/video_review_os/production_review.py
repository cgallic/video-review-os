from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .utils import atomic_write_json, read_json, sha256_text, utc_now_iso

REVIEW_FILE = "production_review.json"
PACKET_FILE = "production_review_packet.json"

PODCAST_FULL_EPISODE_PROFILE: dict[str, Any] = {
    "schema_version": "video_review_os.review_profile.v1",
    "profile_id": "podcast_full_episode.v1",
    "label": "Podcast full episode",
    "checks": [
        ["source_identity", "Correct source and final export", "machine"],
        ["export_spec", "Export resolution, format, and aspect ratio", "machine"],
        ["audio_integrity", "Noise, echo, hiss, clicks, and clipping", "assisted"],
        ["speaker_leveling", "Speaker leveling and mastering", "assisted"],
        ["av_sync", "Audio and video synchronization", "assisted"],
        ["color_lighting", "Color, exposure, and lighting consistency", "assisted"],
        ["skin_retouch", "Natural skin retouch and distracting shine", "human"],
        ["framing_composition", "Framing, crop, zoom, and composition", "assisted"],
        ["natural_eye_contact", "Natural gaze without eye-contact artifacts", "human"],
        ["multicam_cadence", "Multicam cuts and reaction-shot cadence", "human"],
        ["brand_treatment", "Brand palette and graphic treatment", "human"],
        ["dialogue_edits", "Dialogue, pauses, fillers, and regenerated words", "human"],
        ["chapters_markers", "Chapter markers and topic-change timing", "human"],
    ],
}


def initialize_review(
    project_dir: Path,
    *,
    profile_path: Path | None = None,
    external_refs: dict[str, str] | None = None,
    editor: str | None = None,
    reviewer: str | None = None,
) -> Path:
    source = read_json(project_dir / "source.json")
    profile = load_profile(profile_path)
    checks = [
        {
            "id": item[0],
            "label": item[1],
            "mode": item[2],
            "status": "pending",
            "reviewer": None,
            "reviewed_at": None,
            "evidence": [],
            "notes": "",
        }
        for item in profile["checks"]
    ]
    artifact = {
        "schema_version": "video_review_os.production_review.v1",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "profile": {
            "id": profile["profile_id"],
            "label": profile["label"],
            "sha256": sha256_text(_canonical(profile)),
        },
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "external_refs": dict(sorted((external_refs or {}).items())),
        "people": {"editor": editor, "reviewer": reviewer},
        "decision": "pending",
        "checks": checks,
        "policy": {"review_only": True, "auto_publish_enabled": False},
    }
    out = project_dir / REVIEW_FILE
    atomic_write_json(out, artifact)
    return out


def record_review_check(
    project_dir: Path,
    check_id: str,
    status: str,
    reviewer: str,
    evidence: list[str],
    notes: str = "",
) -> Path:
    if status not in {"pass", "fail"}:
        raise ValueError("status must be pass or fail")
    if not reviewer.strip():
        raise ValueError("reviewer is required")
    clean_evidence = [item.strip() for item in evidence if item.strip()]
    if not clean_evidence:
        raise ValueError("at least one evidence reference is required")
    review = read_json(project_dir / REVIEW_FILE)
    check = next((item for item in review["checks"] if item["id"] == check_id), None)
    if check is None:
        raise ValueError(f"unknown review check: {check_id}")
    check.update(
        {
            "status": status,
            "reviewer": reviewer.strip(),
            "reviewed_at": utc_now_iso(),
            "evidence": clean_evidence,
            "notes": notes.strip(),
        }
    )
    review["updated_at"] = utc_now_iso()
    review["decision"] = "changes_required" if any(item["status"] == "fail" for item in review["checks"]) else "pending"
    atomic_write_json(project_dir / REVIEW_FILE, review)
    return project_dir / REVIEW_FILE


def apply_machine_results(project_dir: Path, results: dict[str, dict[str, Any]]) -> Path | None:
    """Apply analyzer results only to checks explicitly declared as machine checks."""
    path = project_dir / REVIEW_FILE
    if not path.exists():
        return None
    review = read_json(path)
    changed = False
    for check in review.get("checks", []):
        result = results.get(check.get("id"))
        if check.get("mode") != "machine" or not result:
            continue
        status = result.get("status")
        evidence = [str(item) for item in result.get("evidence", []) if str(item).strip()]
        if status not in {"pass", "fail"} or not evidence:
            continue
        check.update(
            {
                "status": status,
                "reviewer": "video-review-os",
                "reviewed_at": utc_now_iso(),
                "evidence": evidence,
                "notes": str(result.get("notes") or ""),
            }
        )
        changed = True
    if changed:
        review["updated_at"] = utc_now_iso()
        review["decision"] = (
            "changes_required" if any(item["status"] == "fail" for item in review["checks"]) else "pending"
        )
        atomic_write_json(path, review)
    return path


def finalize_review(project_dir: Path, reviewer: str, *, profile_path: Path | None = None) -> Path:
    if not reviewer.strip():
        raise ValueError("reviewer is required")
    source = read_json(project_dir / "source.json")
    review = read_json(project_dir / REVIEW_FILE)
    profile = load_profile(profile_path)
    expected_profile_hash = sha256_text(_canonical(profile))
    if review["profile"]["sha256"] != expected_profile_hash:
        raise ValueError("review profile changed; initialize and run the review again")
    if review["source_sha256"] != source["source"]["sha256"]:
        raise ValueError("source changed; initialize and run the review again")
    expected_ids = [item[0] for item in profile["checks"]]
    actual_ids = [item.get("id") for item in review.get("checks", [])]
    if actual_ids != expected_ids:
        raise ValueError("review checklist does not match the selected profile")
    pending = [item["id"] for item in review["checks"] if item["status"] == "pending"]
    failed = [item["id"] for item in review["checks"] if item["status"] == "fail"]
    if pending or failed:
        details = []
        if pending:
            details.append("pending=" + ",".join(pending))
        if failed:
            details.append("failed=" + ",".join(failed))
        raise ValueError("review cannot be approved: " + "; ".join(details))

    approved_at = utc_now_iso()
    review["decision"] = "approved"
    review["approved_by"] = reviewer.strip()
    review["approved_at"] = approved_at
    review["updated_at"] = approved_at
    atomic_write_json(project_dir / REVIEW_FILE, review)
    packet = {
        "schema_version": "video_review_os.production_review_packet.v1",
        "created_at": approved_at,
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "profile": review["profile"],
        "external_refs": review["external_refs"],
        "decision": "approved",
        "approved_by": reviewer.strip(),
        "checks": review["checks"],
        "policy": {"publish_allowed": False, "external_state_changed": False},
    }
    packet["packet_sha256"] = sha256_text(_canonical(packet))
    out = project_dir / PACKET_FILE
    atomic_write_json(out, packet)
    return out


def load_profile(profile_path: Path | None) -> dict[str, Any]:
    profile = read_json(profile_path) if profile_path else PODCAST_FULL_EPISODE_PROFILE
    if profile.get("schema_version") != "video_review_os.review_profile.v1":
        raise ValueError("unsupported review profile schema")
    if not profile.get("profile_id") or not profile.get("label"):
        raise ValueError("review profile requires profile_id and label")
    checks = profile.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("review profile requires checks")
    seen: set[str] = set()
    for item in checks:
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError("each review check must be [id, label, mode]")
        if item[0] in seen or item[2] not in {"machine", "assisted", "human"}:
            raise ValueError("review check ids must be unique and modes must be machine, assisted, or human")
        seen.add(item[0])
    return profile


def parse_external_refs(values: list[str]) -> dict[str, str]:
    refs: dict[str, str] = {}
    for value in values:
        key, separator, ref = value.partition("=")
        if not separator or not key.strip() or not ref.strip():
            raise ValueError(f"external ref must be KEY=VALUE: {value}")
        refs[key.strip()] = ref.strip()
    return refs


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
