import json
from pathlib import Path

import pytest

from video_review_os.case_engine_review import (
    CASE_ENGINE_PACKET_FILE,
    CHECKS,
    EPISODE_QA_FILE,
    finalize_episode_qa,
    initialize_episode_qa,
    record_episode_check,
)
from video_review_os.cli import main


TASK_ID = "eadb9cd2-ebe5-461c-a486-d9d913471d1c"
PLAN_ID = "34efee5e-2c47-4cc5-858b-d6203b212fe9"
CLIENT_ID = "5c2518bf-3edb-4ad2-9ad3-9ed53e7f0211"


def _project(tmp_path: Path) -> Path:
    (tmp_path / "source.json").write_text(
        json.dumps(
            {
                "project_id": "lem-ep-5",
                "source": {"sha256": "source-hash", "filename": "lem-ep-5.mp4"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "review_context.json").write_text(
        json.dumps(
            {
                "authority": {
                    "system": "case_engine",
                    "campaign_task_id": TASK_ID,
                    "campaign_plan_id": PLAN_ID,
                    "client_id": CLIENT_ID,
                },
                "episode": {"client_name": "Lem Garcia Law", "number": 5, "title": "Episode 5"},
                "sources": {
                    "video_sha256": "source-hash",
                    "video_filename": "lem-ep-5.mp4",
                    "slack_thread_url": "https://case-engine.slack.com/archives/C0A/p1",
                    "descript_url": "https://web.descript.com/project/scene",
                    "drive_url": "https://drive.google.com/file/d/example/view",
                },
            }
        ),
        encoding="utf-8",
    )
    initialize_episode_qa(tmp_path)
    return tmp_path


def test_initialize_uses_real_full_episode_checks(tmp_path):
    project = _project(tmp_path)
    qa = json.loads((project / EPISODE_QA_FILE).read_text(encoding="utf-8"))
    ids = {item["id"] for item in qa["checks"]}
    assert {
        "speaker_leveling",
        "av_sync",
        "color_lighting",
        "skin_retouch",
        "natural_eye_contact",
        "multicam_cadence",
        "chapters_markers",
    }.issubset(ids)
    assert qa["campaign_task_id"] == TASK_ID
    assert qa["source_sha256"] == "source-hash"


def test_pass_or_fail_requires_evidence(tmp_path):
    project = _project(tmp_path)
    with pytest.raises(ValueError, match="evidence"):
        record_episode_check(project, "audio_integrity", "pass", "Kaitlyn", [])


def test_finalize_blocks_pending_or_failed_checks(tmp_path):
    project = _project(tmp_path)
    with pytest.raises(ValueError, match="pending="):
        finalize_episode_qa(project, "Kaitlyn")
    record_episode_check(project, CHECKS[0]["id"], "fail", "Kaitlyn", ["timestamp:00:10"])
    with pytest.raises(ValueError, match="failed=source_identity"):
        finalize_episode_qa(project, "Kaitlyn")


def test_finalize_writes_task_and_hash_bound_packet_without_closing_task(tmp_path):
    project = _project(tmp_path)
    for check in CHECKS:
        record_episode_check(
            project,
            check["id"],
            "pass",
            "Kaitlyn",
            [f"review://lem-ep-5/{check['id']}"],
        )
    out = finalize_episode_qa(project, "Kaitlyn")
    packet = json.loads(out.read_text(encoding="utf-8"))
    assert out.name == CASE_ENGINE_PACKET_FILE
    assert packet["authority"]["campaign_task_id"] == TASK_ID
    assert packet["sources"]["video_sha256"] == "source-hash"
    assert packet["decision"] == "approved"
    assert packet["policy"]["task_status_changed"] is False
    assert packet["policy"]["requires_case_engine_readback"] is True
    assert len(packet["packet_sha256"]) == 64


def test_finalize_rejects_changed_source_hash(tmp_path):
    project = _project(tmp_path)
    for check in CHECKS:
        record_episode_check(project, check["id"], "pass", "Kaitlyn", ["review://evidence"])
    source = json.loads((project / "source.json").read_text(encoding="utf-8"))
    source["source"]["sha256"] = "new-export-hash"
    (project / "source.json").write_text(json.dumps(source), encoding="utf-8")
    with pytest.raises(ValueError, match="source video changed"):
        finalize_episode_qa(project, "Kaitlyn")


def test_finalize_rejects_missing_required_check(tmp_path):
    project = _project(tmp_path)
    qa = json.loads((project / EPISODE_QA_FILE).read_text(encoding="utf-8"))
    qa["checks"] = qa["checks"][:-1]
    (project / EPISODE_QA_FILE).write_text(json.dumps(qa), encoding="utf-8")
    with pytest.raises(ValueError, match="required SOP version"):
        finalize_episode_qa(project, "Kaitlyn")


def test_cli_records_check_and_blocks_early_finalize(tmp_path, capsys):
    project = _project(tmp_path)
    assert (
        main(
            [
                "episode-qa-check",
                str(project),
                "speaker_leveling",
                "pass",
                "--reviewer",
                "Kaitlyn",
                "--evidence",
                "timestamp:00:00-31:42",
            ]
        )
        == 0
    )
    assert EPISODE_QA_FILE in capsys.readouterr().out
    assert main(["finalize-episode-qa", str(project), "--reviewer", "Kaitlyn"]) == 1
    assert "pending=" in capsys.readouterr().err
