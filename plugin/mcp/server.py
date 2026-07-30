#!/usr/bin/env python3
"""Model Context Protocol server for Video Review OS.

Speaks MCP over stdio using nothing but the standard library, so it runs anywhere
Python 3.11 does — Claude Code, Codex CLI, Gemini CLI, Cursor, or your own client.
Every tool is a thin wrapper over the same ``video_review_os`` API the CLI uses; there
is no second implementation to drift.

What is deliberately absent: anything that publishes. The pipeline ends at approved
local renders and manual queue files (invariant #10), and an agent driving this server
gets exactly the same ceiling a human at the CLI has.

Run it directly (``python plugin/mcp/server.py``) or let a harness spawn it — see
``plugin/README.md`` for per-harness config.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable

# Allow running from a checkout without installing the package.
_REPO_SRC = Path(__file__).resolve().parents[2] / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

try:
    from video_review_os import providers
    from video_review_os.assembly import build_assemblies
    from video_review_os.captions import build_assembly_captions, write_project_captions
    from video_review_os.clip_select import select_project_clips
    from video_review_os.config import VideoReviewConfig
    from video_review_os.dashboard import build_dashboard
    from video_review_os.ingest import discover_videos, ingest_video
    from video_review_os.library import library_search
    from video_review_os.perception import perceive_project
    from video_review_os.render import render_assemblies
    from video_review_os.scenes import extract_project_scenes
    from video_review_os.silence import detect_silence
    from video_review_os.storyboard import propose_storyboard
    from video_review_os.tagging import tag_project
    from video_review_os.transcribe import transcribe_project
    from video_review_os.utils import read_json
except ImportError as error:  # pragma: no cover - surfaced to the client, not crashed on
    print(f"video-review-os is not importable: {error}", file=sys.stderr)
    raise SystemExit(1) from error

SERVER_NAME = "video-review-os"
SERVER_VERSION = "0.5.0"
PROTOCOL_VERSION = "2025-06-18"

#: Config path, overridable per harness without editing this file.
CONFIG_ENV = "VIDEO_REVIEW_CONFIG"
WORKSPACE_ENV = "VIDEO_REVIEW_WORKSPACE"


def _config() -> VideoReviewConfig:
    raw = os.getenv(CONFIG_ENV, "").strip()
    config = VideoReviewConfig.from_file(Path(raw) if raw else None)
    providers.bootstrap(config)
    return config


def _workspace() -> Path:
    return Path(os.getenv(WORKSPACE_ENV, "")).expanduser() if os.getenv(WORKSPACE_ENV) else Path.cwd()


def _project(value: str, config: VideoReviewConfig) -> Path:
    """Resolve a project by path or by id under the configured projects dir."""
    path = Path(value).expanduser()
    if path.exists():
        return path.resolve()
    candidate = config.paths.projects_dir / value
    if candidate.exists():
        return candidate.resolve()
    raise FileNotFoundError(f"Project not found: {value}")


# --------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------


def tool_list_providers(_args: dict[str, Any]) -> Any:
    """Every capability and the implementations currently selectable for it."""
    config = _config()
    catalogue = providers.catalogue()
    catalogue["selected"] = {
        "transcription": config.transcription.provider,
        "diarization": config.diarization.provider,
        "copy": config.copy.provider,
        "tagging": config.tagging.provider,
        "storyboard": config.storyboard.provider,
        "perception": config.perception.provider,
    }
    return catalogue


def tool_scan(_args: dict[str, Any]) -> Any:
    config = _config()
    videos = discover_videos(config.paths.watch_dir)
    return {"watch_dir": str(config.paths.watch_dir), "videos": [str(video) for video in videos]}


def tool_ingest(args: dict[str, Any]) -> Any:
    config = _config()
    project = ingest_video(Path(str(args["path"])).expanduser(), config)
    return {"project_dir": str(project), "project_id": project.name}


def tool_review(args: dict[str, Any]) -> Any:
    """Take one video from raw file to reviewable artifacts.

    Mirrors ``run-once`` for a single source so an agent can drive the pipeline
    incrementally and read each artifact as it lands.
    """
    config = _config()
    project = ingest_video(Path(str(args["path"])).expanduser(), config)
    steps: list[str] = []
    transcribe_project(project, config)
    steps.append("transcribe")
    select_project_clips(project, config)
    steps.append("select-clips")
    if args.get("scenes", True):
        extract_project_scenes(project, config)
        steps.append("scenes")
    if args.get("perception", True):
        perceive_project(project, config)
        steps.append("perceive")
    tag_project(project, config)
    steps.append("tag")
    write_project_captions(project, config)
    steps.append("captions")
    if args.get("assemble", True):
        detect_silence(project, config)
        propose_storyboard(project, config)
        build_assemblies(project, config)
        build_assembly_captions(project, config)
        steps.extend(["silence", "storyboard", "assemble", "assembly-captions"])
    return {"project_dir": str(project), "steps": steps}


def tool_perceive(args: dict[str, Any]) -> Any:
    config = _config()
    project = _project(str(args["project"]), config)
    path = perceive_project(project, config, dry_run=bool(args.get("dry_run", False)))
    artifact = read_json(path)
    return {
        "artifact": str(path),
        "provider": artifact.get("provider"),
        "status": artifact.get("status"),
        "target_aspect": artifact.get("target_aspect"),
        "clips": [
            {
                "clip_id": clip.get("clip_id"),
                "status": clip.get("status"),
                "visual": clip.get("visual"),
                "reframe": clip.get("reframe"),
                "quality_flags": clip.get("quality_flags"),
            }
            for clip in artifact.get("clips", [])
        ],
    }


def tool_tag(args: dict[str, Any]) -> Any:
    config = _config()
    project = _project(str(args["project"]), config)
    return read_json(tag_project(project, config))


def tool_read_artifact(args: dict[str, Any]) -> Any:
    """Read any artifact JSON from a project by name (``tags``, ``clips``, ...)."""
    config = _config()
    project = _project(str(args["project"]), config)
    name = str(args["artifact"]).strip()
    if not name.endswith(".json"):
        name += ".json"
    path = project / name
    # Stay inside the project: an artifact name is a name, not a path traversal.
    if path.name != name or not path.exists():
        raise FileNotFoundError(f"No such artifact in {project.name}: {name}")
    return read_json(path)


def tool_render(args: dict[str, Any]) -> Any:
    config = _config()
    project = _project(str(args["project"]), config)
    path = render_assemblies(
        project,
        config,
        dry_run=bool(args.get("dry_run", False)),
        burn_captions=bool(args.get("burn_captions", False)),
    )
    return read_json(path)


def tool_library_search(args: dict[str, Any]) -> Any:
    config = _config()
    return {
        "query": args["query"],
        "results": library_search(
            config,
            str(args["query"]),
            project=args.get("project"),
            min_score=args.get("min_score"),
            speaker=args.get("speaker"),
            speaker_role=args.get("speaker_role"),
        ),
    }


def tool_dashboard(_args: dict[str, Any]) -> Any:
    config = _config()
    json_path, html_path = build_dashboard(config)
    return {"dashboard_json": str(json_path), "dashboard_html": str(html_path)}


_PROJECT_ARG = {"type": "string", "description": "Project id or path"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "vros_providers",
        "description": (
            "List every pluggable capability (transcription, diarization, copy, tagging, "
            "storyboard, perception) and which provider is active. Start here to see what "
            "this installation can do."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_list_providers,
    },
    {
        "name": "vros_scan",
        "description": "List video files waiting in the configured watch folder.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_scan,
    },
    {
        "name": "vros_ingest",
        "description": "Create a project folder for one source video (ffprobe facts + content hash).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Path to the source video"}},
            "required": ["path"],
        },
        "handler": tool_ingest,
    },
    {
        "name": "vros_review",
        "description": (
            "Run the review pipeline for one video: transcribe, select clips, extract scene "
            "frames, perceive visuals, tag, caption, and assemble edit drafts. Nothing is "
            "published and nothing is rendered — this produces artifacts to review."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the source video"},
                "scenes": {"type": "boolean", "default": True},
                "perception": {"type": "boolean", "default": True},
                "assemble": {"type": "boolean", "default": True},
            },
            "required": ["path"],
        },
        "handler": tool_review,
    },
    {
        "name": "vros_perceive",
        "description": (
            "Analyze a project's clips visually: shot/scene attributes, motion, exposure, "
            "on-screen text, and a subject-aware reframe window for vertical output. Uses "
            "whichever perception provider is configured."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"project": _PROJECT_ARG, "dry_run": {"type": "boolean", "default": False}},
            "required": ["project"],
        },
        "handler": tool_perceive,
    },
    {
        "name": "vros_tag",
        "description": "Write the tag record for a project (source bucket plus per-clip topics and visual attributes).",
        "inputSchema": {"type": "object", "properties": {"project": _PROJECT_ARG}, "required": ["project"]},
        "handler": tool_tag,
    },
    {
        "name": "vros_read_artifact",
        "description": (
            "Read one artifact from a project as JSON. Names: source, transcript, clips, tags, "
            "perception, scenes, captions, silence, storyboard, assemblies, assembly_renders."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"project": _PROJECT_ARG, "artifact": {"type": "string"}},
            "required": ["project", "artifact"],
        },
        "handler": tool_read_artifact,
    },
    {
        "name": "vros_render",
        "description": (
            "Render approved assembly drafts to local MP4s in a single ffmpeg pass. Use "
            "dry_run to inspect the plan without encoding. Never uploads anything."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": _PROJECT_ARG,
                "dry_run": {"type": "boolean", "default": False},
                "burn_captions": {"type": "boolean", "default": False},
            },
            "required": ["project"],
        },
        "handler": tool_render,
    },
    {
        "name": "vros_library_search",
        "description": "Search spoken words across every project in the shared library.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "project": {"type": "string"},
                "min_score": {"type": "number"},
                "speaker": {"type": "string"},
                "speaker_role": {"type": "string"},
            },
            "required": ["query"],
        },
        "handler": tool_library_search,
    },
    {
        "name": "vros_dashboard",
        "description": "Rebuild the static review dashboard (JSON + HTML) and return its paths.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_dashboard,
    },
]

_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {tool["name"]: tool["handler"] for tool in TOOLS}


def _public_tools() -> list[dict[str, Any]]:
    return [{key: value for key, value in tool.items() if key != "handler"} for tool in TOOLS]


# --------------------------------------------------------------------------------------
# JSON-RPC / MCP plumbing
# --------------------------------------------------------------------------------------


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC message. Returns a response, or ``None`` for notifications."""
    method = message.get("method")
    message_id = message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        return _result(
            message_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
    if method in {"notifications/initialized", "initialized", "notifications/cancelled"}:
        return None
    if method == "ping":
        return _result(message_id, {})
    if method == "tools/list":
        return _result(message_id, {"tools": _public_tools()})
    if method == "tools/call":
        name = str(params.get("name", ""))
        handler = _HANDLERS.get(name)
        if handler is None:
            return _error(message_id, -32602, f"Unknown tool: {name}")
        cwd = Path.cwd()
        try:
            # Every stage resolves paths relative to the workspace, so a harness that
            # spawns us from elsewhere still finds the right projects/ and raw/ dirs.
            os.chdir(_workspace())
            payload = handler(params.get("arguments") or {})
        except Exception as error:  # noqa: BLE001 - a tool failure is a result, not a crash.
            return _result(
                message_id,
                {
                    "content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}],
                    "isError": True,
                },

            )
        finally:
            os.chdir(cwd)
        text = json.dumps(payload, indent=2, sort_keys=True, default=str)
        return _result(message_id, {"content": [{"type": "text", "text": text}], "isError": False})

    if message_id is None:
        return None  # unknown notification: ignore rather than answer
    return _error(message_id, -32601, f"Method not found: {method}")


def _result(message_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def serve(stdin: Any = None, stdout: Any = None) -> int:
    """Read line-delimited JSON-RPC from stdin, write responses to stdout."""
    source = stdin if stdin is not None else sys.stdin
    sink = stdout if stdout is not None else sys.stdout
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _write(sink, _error(None, -32700, "Parse error"))
            continue
        try:
            response = handle_message(message)
        except Exception:  # noqa: BLE001 - never let one bad message kill the server.
            traceback.print_exc(file=sys.stderr)
            response = _error(message.get("id"), -32603, "Internal error")
        if response is not None:
            _write(sink, response)
    return 0


def _write(sink: Any, payload: dict[str, Any]) -> None:
    sink.write(json.dumps(payload, default=str) + "\n")
    sink.flush()


if __name__ == "__main__":
    raise SystemExit(serve())
