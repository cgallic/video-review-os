from __future__ import annotations

import json
import threading
from pathlib import Path

from video_review_os.watcher import (
    VideoEntry,
    WatcherState,
    load_state,
    save_state,
    scan_new_videos,
)


def _write_fake_video(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 8)
    return path


# --- scan_new_videos ---


def test_scan_empty_watch_dir(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    watch_dir.mkdir()
    assert scan_new_videos(watch_dir, set()) == []


def test_scan_missing_watch_dir(tmp_path: Path) -> None:
    assert scan_new_videos(tmp_path / "nonexistent", set()) == []


def test_scan_finds_video_files(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    video = _write_fake_video(watch_dir / "clip.mp4")
    found = scan_new_videos(watch_dir, set())
    assert video in found


def test_scan_recurses_into_subfolders(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    video = _write_fake_video(watch_dir / "folder_drop" / "clip.mp4")
    found = scan_new_videos(watch_dir, set())
    assert video in found


def test_scan_skips_known_paths(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    video = _write_fake_video(watch_dir / "clip.mp4")
    found = scan_new_videos(watch_dir, {str(video.resolve())})
    assert found == []


def test_scan_ignores_non_video_files(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    (watch_dir / "readme.txt").parent.mkdir(parents=True, exist_ok=True)
    (watch_dir / "readme.txt").write_text("hello")
    assert scan_new_videos(watch_dir, set()) == []


def test_scan_returns_only_new(tmp_path: Path) -> None:
    watch_dir = tmp_path / "raw"
    old = _write_fake_video(watch_dir / "old.mp4")
    new = _write_fake_video(watch_dir / "new.mp4")
    found = scan_new_videos(watch_dir, {str(old.resolve())})
    assert new in found
    assert old not in found


# --- state persistence ---


def test_save_and_load_state_roundtrip(tmp_path: Path) -> None:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    state = WatcherState(started_at="2026-01-01T00:00:00Z", last_scan_at="2026-01-01T01:00:00Z")
    entry = VideoEntry(
        path="/raw/clip.mp4",
        status="done",
        project_id="clip-abc123",
        queued_at="2026-01-01T00:00:00Z",
        started_at="2026-01-01T00:00:05Z",
        finished_at="2026-01-01T00:01:00Z",
    )
    state.videos["/raw/clip.mp4"] = entry
    save_state(state, projects_dir)

    loaded = load_state(projects_dir)
    assert loaded.started_at == "2026-01-01T00:00:00Z"
    assert loaded.last_scan_at == "2026-01-01T01:00:00Z"
    assert "/raw/clip.mp4" in loaded.videos
    assert loaded.videos["/raw/clip.mp4"].status == "done"
    assert loaded.videos["/raw/clip.mp4"].project_id == "clip-abc123"


def test_load_state_missing_file_returns_fresh(tmp_path: Path) -> None:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    state = load_state(projects_dir)
    assert state.videos == {}
    assert state.started_at != ""


def test_load_state_corrupt_file_returns_fresh(tmp_path: Path) -> None:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "watcher_state.json").write_text("not json {{{")
    state = load_state(projects_dir)
    assert state.videos == {}


def test_state_file_is_valid_json(tmp_path: Path) -> None:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    state = WatcherState(started_at="2026-01-01T00:00:00Z")
    state.videos["/clip.mp4"] = VideoEntry(path="/clip.mp4", status="queued", queued_at="2026-01-01T00:00:00Z")
    save_state(state, projects_dir)
    raw = json.loads((projects_dir / "watcher_state.json").read_text())
    assert raw["schema_version"] == "video_review_os.watcher_state.v1"
    assert "/clip.mp4" in raw["videos"]
