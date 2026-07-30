from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import VideoReviewConfig
from .utils import atomic_write_json, is_video_file, read_json, utc_now_iso

log = logging.getLogger("video_review_os.watcher")

STATE_FILE = "watcher_state.json"


@dataclass
class VideoEntry:
    path: str
    status: str  # queued | processing | done | error
    project_id: str | None = None
    queued_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    error: str = ""


@dataclass
class WatcherState:
    schema_version: str = "video_review_os.watcher_state.v1"
    started_at: str = ""
    last_scan_at: str = ""
    videos: dict[str, VideoEntry] = field(default_factory=dict)


def load_state(projects_dir: Path) -> WatcherState:
    path = projects_dir / STATE_FILE
    if not path.exists():
        return WatcherState(started_at=utc_now_iso())
    try:
        raw: dict[str, Any] = read_json(path)
        videos = {
            k: VideoEntry(**v) for k, v in raw.get("videos", {}).items()
        }
        return WatcherState(
            schema_version=raw.get("schema_version", "video_review_os.watcher_state.v1"),
            started_at=raw.get("started_at", utc_now_iso()),
            last_scan_at=raw.get("last_scan_at", ""),
            videos=videos,
        )
    except Exception as exc:
        log.warning("Could not load watcher state (%s); starting fresh.", exc)
        return WatcherState(started_at=utc_now_iso())


def save_state(state: WatcherState, projects_dir: Path) -> None:
    data = {
        "schema_version": state.schema_version,
        "started_at": state.started_at,
        "last_scan_at": state.last_scan_at,
        "videos": {k: asdict(v) for k, v in state.videos.items()},
    }
    atomic_write_json(projects_dir / STATE_FILE, data)


def scan_new_videos(watch_dir: Path, known_paths: set[str]) -> list[Path]:
    """Return video files in watch_dir (recursing into sub-folders) not in known_paths."""
    if not watch_dir.exists():
        return []
    videos = []
    for path in sorted(watch_dir.rglob("*")):
        if is_video_file(path):
            key = str(path.resolve())
            if key not in known_paths:
                videos.append(path)
    return videos


def _process_one(
    video_path: Path,
    config: VideoReviewConfig,
    *,
    render: bool = False,
    burn_captions: bool = False,
    scenes: bool = True,
    visuals: bool = True,
    assemble: bool = True,
    post_queue: bool = False,
    perception: bool = True,
) -> Path:
    """Run the full pipeline for a single video. Returns project dir."""
    # Import here to keep the watcher module lightweight at import time.
    from .assembly import build_assemblies
    from .captions import build_assembly_captions, write_project_captions
    from .clip_select import select_project_clips
    from .copy import draft_project_copy
    from .dashboard import build_dashboard
    from .ingest import ingest_video
    from .perception import perceive_project
    from .posting import create_assembly_post_queue
    from .render import render_assemblies
    from .scenes import extract_project_scenes
    from .silence import detect_silence
    from .storyboard import propose_storyboard
    from .tagging import tag_project
    from .transcribe import transcribe_project
    from .visuals import make_project_visuals

    project = ingest_video(video_path, config)
    transcribe_project(project, config)
    select_project_clips(project, config)
    # Scenes before perception (a vision provider reads those stills), and both before
    # tagging so tags.json carries the visual attributes in one pass.
    if scenes:
        extract_project_scenes(project, config)
    if perception:
        perceive_project(project, config)
    tag_project(project, config)
    draft_project_copy(project, config)
    write_project_captions(project, config)
    if visuals:
        make_project_visuals(project, config)
    if assemble:
        detect_silence(project, config)
        propose_storyboard(project, config)
        build_assemblies(project, config)
        build_assembly_captions(project, config)
        if render:
            render_assemblies(project, config, burn_captions=burn_captions)
    if post_queue:
        create_assembly_post_queue(project)
    return project


def watch_loop(
    config: VideoReviewConfig,
    interval: int = 30,
    *,
    render: bool = False,
    burn_captions: bool = False,
    scenes: bool = True,
    visuals: bool = True,
    assemble: bool = True,
    post_queue: bool = False,
    perception: bool = True,
    _stop_event: threading.Event | None = None,
) -> None:
    """
    Poll watch_dir for new video files and folders.
    Process each new video once; rebuild the dashboard after every batch.
    Writes watcher_state.json so the dashboard can show queue status.
    """
    from .dashboard import build_dashboard

    projects_dir = config.paths.projects_dir
    projects_dir.mkdir(parents=True, exist_ok=True)

    state = load_state(projects_dir)
    known: set[str] = set(state.videos.keys())

    log.info("Watcher started — scanning %s every %ds", config.paths.watch_dir, interval)

    while True:
        state.last_scan_at = utc_now_iso()
        new_videos = scan_new_videos(config.paths.watch_dir, known)

        if new_videos:
            log.info("Found %d new video(s). Queueing.", len(new_videos))
            for video in new_videos:
                key = str(video.resolve())
                entry = VideoEntry(path=key, status="queued", queued_at=utc_now_iso())
                state.videos[key] = entry
                known.add(key)
            save_state(state, projects_dir)

        for key, entry in list(state.videos.items()):
            if entry.status != "queued":
                continue
            log.info("Processing: %s", Path(entry.path).name)
            entry.status = "processing"
            entry.started_at = utc_now_iso()
            save_state(state, projects_dir)
            try:
                project = _process_one(
                    Path(entry.path),
                    config,
                    render=render,
                    burn_captions=burn_captions,
                    scenes=scenes,
                    visuals=visuals,
                    perception=perception,
                    assemble=assemble,
                    post_queue=post_queue,
                )
                source_data = read_json(project / "source.json")
                entry.status = "done"
                entry.project_id = source_data.get("project_id")
                entry.finished_at = utc_now_iso()
                log.info("Done: %s → %s", Path(entry.path).name, project.name)
            except Exception as exc:
                entry.status = "error"
                entry.error = str(exc)
                entry.finished_at = utc_now_iso()
                log.error("Error processing %s: %s", Path(entry.path).name, exc)
            save_state(state, projects_dir)

        try:
            build_dashboard(config)
        except Exception as exc:
            log.warning("Dashboard rebuild failed: %s", exc)

        if _stop_event is not None and _stop_event.wait(timeout=float(interval)):
            log.info("Watcher stopped.")
            break
        elif _stop_event is None:
            time.sleep(interval)
