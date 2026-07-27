from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import VideoReviewConfig
from .ingest import ingest_video
from .utils import atomic_write_json, read_json, sha256_text, utc_now_iso

REVIEW_CONTEXT_FILE = "review_context.json"
EPISODE_QA_FILE = "episode_qa.json"
CASE_ENGINE_PACKET_FILE = "case_engine_review_packet.json"
SOP_VERSION = "case_engine.podcast_full_episode_qa.v1"

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

CHECKS: tuple[dict[str, Any], ...] = (
    {
        "id": "source_identity",
        "label": "Correct client, episode, and final export",
        "mode": "machine",
        "acceptance": "The reviewed file hash is bound to the Case Engine task and episode.",
    },
    {
        "id": "export_spec",
        "label": "Export resolution and format",
        "mode": "machine",
        "acceptance": "MP4 export is 1080p or better and matches the required aspect ratio.",
    },
    {
        "id": "audio_integrity",
        "label": "Audio integrity",
        "mode": "assisted",
        "acceptance": "No clipping, hiss, room echo, clicks, or distracting ambient noise.",
    },
    {
        "id": "speaker_leveling",
        "label": "Speaker leveling and mastering",
        "mode": "assisted",
        "acceptance": "Hosts remain consistently intelligible without scene-to-scene level jumps.",
    },
    {
        "id": "av_sync",
        "label": "Audio and video sync",
        "mode": "assisted",
        "acceptance": "Every speaker remains lip-synced; lag is repaired or covered by a justified cutaway.",
    },
    {
        "id": "color_lighting",
        "label": "Color, exposure, and lighting consistency",
        "mode": "assisted",
        "acceptance": "Natural skin tones and consistent exposure/white balance across speakers and scenes.",
    },
    {
        "id": "skin_retouch",
        "label": "Skin retouch",
        "mode": "human",
        "acceptance": "Distracting shine is reduced without making skin look artificial.",
    },
    {
        "id": "framing_composition",
        "label": "Framing, crop, and composition",
        "mode": "assisted",
        "acceptance": "Speaker framing is balanced, stable, and free of distracting zoom/crop changes.",
    },
    {
        "id": "natural_eye_contact",
        "label": "Natural eye contact and AI aesthetics",
        "mode": "human",
        "acceptance": "AI eye-contact artifacts are absent; expressions and gaze remain authentic.",
    },
    {
        "id": "multicam_cadence",
        "label": "Multicam cuts and reaction shots",
        "mode": "human",
        "acceptance": "Cuts follow conversational cadence and reaction shots are intentional, not arbitrary.",
    },
    {
        "id": "brand_treatment",
        "label": "Brand palette and graphic treatment",
        "mode": "human",
        "acceptance": "Backgrounds, borders, lower thirds, and logos fit the client palette without visual clash.",
    },
    {
        "id": "dialogue_edits",
        "label": "Dialogue edits and regenerated words",
        "mode": "human",
        "acceptance": "Incorrect words, false starts, fillers, pauses, and regenerated speech are natural and accurate.",
    },
    {
        "id": "chapters_markers",
        "label": "Chapter markers",
        "mode": "human",
        "acceptance": "Required chapter markers exist, are ordered, and land on the correct topic changes.",
    },
)


def ingest_case_engine_review(
    video_path: Path,
    config: VideoReviewConfig,
    *,
    task_id: str,
    plan_id: str,
    client_id: str,
    client_name: str,
    episode_number: int,
    episode_title: str,
    slack_thread_url: str,
    descript_url: str,
    drive_url: str,
    editor: str,
    reviewer: str,
) -> Path:
    """Ingest a final episode and bind it to its native Case Engine authority."""
    for field_name, value in (
        ("task_id", task_id),
        ("plan_id", plan_id),
        ("client_id", client_id),
    ):
        _require_uuid(field_name, value)
    if episode_number < 1:
        raise ValueError("episode_number must be greater than zero")
    for field_name, value in (
        ("client_name", client_name),
        ("episode_title", episode_title),
        ("editor", editor),
        ("reviewer", reviewer),
    ):
        if not value.strip():
            raise ValueError(f"{field_name} is required")
    _require_url("slack_thread_url", slack_thread_url, {"slack.com"})
    _require_url("descript_url", descript_url, {"descript.com"})
    _require_url("drive_url", drive_url, {"google.com"})

    project_dir = ingest_video(video_path, config)
    source = read_json(project_dir / "source.json")
    context = {
        "schema_version": "video_review_os.case_engine_review_context.v1",
        "created_at": utc_now_iso(),
        "sop_version": SOP_VERSION,
        "authority": {
            "system": "case_engine",
            "campaign_task_id": task_id,
            "campaign_plan_id": plan_id,
            "client_id": client_id,
        },
        "episode": {
            "client_name": client_name.strip(),
            "number": episode_number,
            "title": episode_title.strip(),
        },
        "sources": {
            "slack_thread_url": slack_thread_url,
            "descript_url": descript_url,
            "drive_url": drive_url,
            "video_sha256": source["source"]["sha256"],
            "video_filename": source["source"]["filename"],
        },
        "people": {
            "editor": editor.strip(),
            "reviewer": reviewer.strip(),
        },
        "policy": {
            "review_only": True,
            "auto_publish_enabled": False,
            "case_engine_task_auto_close_enabled": False,
        },
    }
    context_path = project_dir / REVIEW_CONTEXT_FILE
    qa_path = project_dir / EPISODE_QA_FILE
    if context_path.exists():
        existing = read_json(context_path)
        existing_binding = (
            existing.get("authority", {}).get("campaign_task_id"),
            existing.get("sources", {}).get("video_sha256"),
        )
        requested_binding = (task_id, source["source"]["sha256"])
        if existing_binding != requested_binding:
            raise ValueError("this source project is already bound to a different Case Engine review")
    else:
        atomic_write_json(context_path, context)
    if not qa_path.exists():
        initialize_episode_qa(project_dir)
    return project_dir


def initialize_episode_qa(project_dir: Path) -> Path:
    context = _load_context(project_dir)
    source = read_json(project_dir / "source.json")
    if context["sources"]["video_sha256"] != source["source"]["sha256"]:
        raise ValueError("review context does not match the current source video hash")
    artifact = {
        "schema_version": "video_review_os.episode_qa.v1",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "sop_version": SOP_VERSION,
        "campaign_task_id": context["authority"]["campaign_task_id"],
        "source_sha256": source["source"]["sha256"],
        "decision": "pending",
        "checks": [
            {
                **check,
                "status": "pending",
                "reviewer": None,
                "reviewed_at": None,
                "evidence": [],
                "notes": "",
            }
            for check in CHECKS
        ],
    }
    out = project_dir / EPISODE_QA_FILE
    atomic_write_json(out, artifact)
    return out


def record_episode_check(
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
    cleaned_evidence = [item.strip() for item in evidence if item.strip()]
    if not cleaned_evidence:
        raise ValueError("pass/fail checks require at least one evidence reference")

    qa = _load_qa(project_dir)
    check = next((item for item in qa["checks"] if item["id"] == check_id), None)
    if check is None:
        raise ValueError(f"unknown episode QA check: {check_id}")
    check.update(
        {
            "status": status,
            "reviewer": reviewer.strip(),
            "reviewed_at": utc_now_iso(),
            "evidence": cleaned_evidence,
            "notes": notes.strip(),
        }
    )
    qa["decision"] = "changes_required" if any(item["status"] == "fail" for item in qa["checks"]) else "pending"
    qa["updated_at"] = utc_now_iso()
    atomic_write_json(project_dir / EPISODE_QA_FILE, qa)
    return project_dir / EPISODE_QA_FILE


def finalize_episode_qa(project_dir: Path, reviewer: str) -> Path:
    if not reviewer.strip():
        raise ValueError("reviewer is required")
    context = _load_context(project_dir)
    source = read_json(project_dir / "source.json")
    qa = _load_qa(project_dir)
    _assert_bound(context, source, qa)

    expected_ids = {item["id"] for item in CHECKS}
    actual_ids = {item.get("id") for item in qa.get("checks", [])}
    if actual_ids != expected_ids or len(qa.get("checks", [])) != len(CHECKS):
        raise ValueError("episode QA checklist does not match the required SOP version")
    incomplete = [item["id"] for item in qa["checks"] if item["status"] == "pending"]
    failed = [item["id"] for item in qa["checks"] if item["status"] == "fail"]
    evidence_missing = [
        item["id"] for item in qa["checks"] if item["status"] == "pass" and not item.get("evidence")
    ]
    if incomplete or failed or evidence_missing:
        details = []
        if incomplete:
            details.append(f"pending={','.join(incomplete)}")
        if failed:
            details.append(f"failed={','.join(failed)}")
        if evidence_missing:
            details.append(f"evidence_missing={','.join(evidence_missing)}")
        raise ValueError("episode QA cannot be approved: " + "; ".join(details))

    finalized_at = utc_now_iso()
    qa["decision"] = "approved"
    qa["approved_by"] = reviewer.strip()
    qa["approved_at"] = finalized_at
    qa["updated_at"] = finalized_at
    atomic_write_json(project_dir / EPISODE_QA_FILE, qa)

    packet_body = {
        "schema_version": "video_review_os.case_engine_review_packet.v1",
        "created_at": finalized_at,
        "authority": context["authority"],
        "episode": context["episode"],
        "sources": context["sources"],
        "sop_version": SOP_VERSION,
        "decision": "approved",
        "approved_by": reviewer.strip(),
        "checks": [
            {
                "id": item["id"],
                "status": item["status"],
                "reviewer": item["reviewer"],
                "reviewed_at": item["reviewed_at"],
                "evidence": item["evidence"],
                "notes": item["notes"],
            }
            for item in qa["checks"]
        ],
        "policy": {
            "task_status_changed": False,
            "publish_allowed": False,
            "requires_case_engine_readback": True,
        },
    }
    packet_body["packet_sha256"] = sha256_text(_canonical_packet_text(packet_body))
    out = project_dir / CASE_ENGINE_PACKET_FILE
    atomic_write_json(out, packet_body)
    return out


def _load_context(project_dir: Path) -> dict[str, Any]:
    path = project_dir / REVIEW_CONTEXT_FILE
    if not path.exists():
        raise ValueError(f"missing {REVIEW_CONTEXT_FILE}; use ingest-review for Case Engine work")
    return read_json(path)


def _load_qa(project_dir: Path) -> dict[str, Any]:
    path = project_dir / EPISODE_QA_FILE
    if not path.exists():
        raise ValueError(f"missing {EPISODE_QA_FILE}; initialize the episode QA checklist first")
    return read_json(path)


def _assert_bound(context: dict[str, Any], source: dict[str, Any], qa: dict[str, Any]) -> None:
    source_hash = source["source"]["sha256"]
    if context["sources"]["video_sha256"] != source_hash or qa["source_sha256"] != source_hash:
        raise ValueError("source video changed after review intake; re-ingest and review the new export")
    task_id = context["authority"]["campaign_task_id"]
    if qa["campaign_task_id"] != task_id:
        raise ValueError("episode QA task binding does not match review context")


def _require_uuid(field_name: str, value: str) -> None:
    if not UUID_RE.fullmatch(value.strip()):
        raise ValueError(f"{field_name} must be a UUID")


def _require_url(field_name: str, value: str, allowed_suffixes: set[str]) -> None:
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host == suffix or host.endswith(f".{suffix}") for suffix in allowed_suffixes):
        expected = ", ".join(sorted(allowed_suffixes))
        raise ValueError(f"{field_name} must be an HTTPS URL on {expected}")


def _canonical_packet_text(packet: dict[str, Any]) -> str:
    import json

    return json.dumps(packet, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
