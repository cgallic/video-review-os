"""Served dashboard: the browser is the editor (Phase 4, decision D2).

``video-review-os serve`` runs three things in one process:

* the file-drop watcher (background thread) that processes new videos;
* a static file server for the dashboard HTML/JSON;
* a localhost JSON API that lets the dashboard's editor UI call the exact same
  sidecar writers the CLI uses — approvals, human edit ops, speech clip creation
  (click a transcript range), re-assemble, and re-render.

The API never adds a new mutation path: every endpoint is a thin wrapper over an
existing reviewed function (``approve_clip``, ``add_assembly_edit``,
``create_selection_candidate``, ``build_assemblies``, ``render_assemblies``, ...),
so reject rules, approval signatures, and review-only policy apply unchanged.
Project media (frames, card SVGs, rendered MP4s) is served under
``/media/<project>/...`` strictly from inside the projects directory.
"""

from __future__ import annotations

import http.server
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable

from .config import VideoReviewConfig

log = logging.getLogger("video_review_os.serve")

# JSON API bodies are tiny (ids, deltas, short text); anything bigger is a mistake.
MAX_API_BODY_BYTES = 256 * 1024
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DashboardApiHandler(http.server.SimpleHTTPRequestHandler):
    """Static dashboard + ``/media/`` + ``/api/`` on one localhost server.

    Class attributes (``config``, ``mutation_lock``, render options) are bound by
    :func:`_make_handler`; ``http.server`` instantiates a fresh handler per request.
    """

    config: VideoReviewConfig
    mutation_lock: threading.Lock
    burn_captions: bool = False

    def log_message(self, format: str, *args: object) -> None:
        log.debug(format, *args)

    def end_headers(self) -> None:
        # The dashboard rebuilds on every mutation, often within the same second —
        # finer than Last-Modified's resolution, so a revalidating reload would get a
        # false 304 and show stale state. Never cache anything except project media.
        if not self.path.startswith("/media/"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    # ------------------------------------------------------------------ routing

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/health":
            self._send_json(200, {"ok": True, "serve": True, "editor": True})
            return
        if path.startswith("/media/"):
            self._serve_media(path)
            return
        # Belt and braces with the no-store header: never answer 304 for dashboard
        # files — Last-Modified's 1s resolution can't see sub-second rebuilds.
        del self.headers["If-Modified-Since"]
        del self.headers["If-None-Match"]
        super().do_GET()

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        route = _API_ROUTES.get(path)
        if route is None:
            self._send_json(404, {"ok": False, "error": f"Unknown API endpoint: {path}"})
            return
        try:
            body = self._read_json_body()
            with self.mutation_lock:
                from .dashboard import build_dashboard

                try:
                    result = route(self, body)
                finally:
                    # Refresh the static dashboard even on failure: a route can fail
                    # partway (e.g. captions after a successful re-assemble), and the
                    # dashboard must reflect whatever actually reached disk.
                    build_dashboard(self.config)
            self._send_json(200, {"ok": True, **result})
        except ApiError as error:
            self._send_json(error.status, {"ok": False, "error": str(error)})
        except (ValueError, KeyError) as error:
            self._send_json(400, {"ok": False, "error": str(error)})
        except FileNotFoundError as error:
            self._send_json(404, {"ok": False, "error": str(error)})
        except Exception as error:  # pragma: no cover - defensive: never kill the server thread
            log.exception("API failure on %s", path)
            self._send_json(500, {"ok": False, "error": f"{type(error).__name__}: {error}"})

    # ------------------------------------------------------------------ helpers

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_API_BODY_BYTES:
            raise ApiError(413, "Request body too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ApiError(400, f"Invalid JSON body: {error}") from error
        if not isinstance(body, dict):
            raise ApiError(400, "JSON body must be an object")
        return body

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _project_dir(self, body: dict[str, Any]) -> Path:
        name = str(body.get("project", "")).strip()
        if not name:
            raise ApiError(400, "Missing 'project'")
        # A project is addressed by its directory name only — never by a path.
        if name != Path(name).name or name.startswith("."):
            raise ApiError(400, f"Invalid project name: {name!r}")
        project_dir = (self.config.paths.projects_dir / name).resolve()
        if not (project_dir / "source.json").exists():
            raise ApiError(404, f"Project not found: {name}")
        return project_dir

    # ------------------------------------------------------------------ media

    def _serve_media(self, path: str) -> None:
        from urllib.parse import unquote

        projects_dir = self.config.paths.projects_dir.resolve()
        rel = unquote(path[len("/media/") :])
        target = (projects_dir / rel).resolve()
        # Path traversal guard: the resolved target must stay inside projects_dir.
        if not target.is_relative_to(projects_dir) or not target.is_file():
            self.send_error(404, "Not found")
            return
        content_type = self.guess_type(str(target))
        size = target.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            matched = _RANGE_RE.match(range_header.strip())
            if matched and (matched.group(1) or matched.group(2)):
                if matched.group(1):
                    start = int(matched.group(1))
                    if matched.group(2):
                        end = min(int(matched.group(2)), size - 1)
                else:  # suffix range: last N bytes
                    start = max(0, size - int(matched.group(2)))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with target.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(1024 * 256, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover - client hung up
            pass

    # ------------------------------------------------------------------ API endpoints

    def _api_approve_clip(self, body: dict[str, Any]) -> dict[str, Any]:
        from .approval import approve_clip

        project_dir = self._project_dir(body)
        clip_id = _required_str(body, "clip_id")
        path = approve_clip(
            project_dir,
            clip_id,
            reviewer=str(body.get("reviewer") or "dashboard"),
            notes=str(body.get("notes") or ""),
        )
        return {"clip_id": clip_id, "approvals_path": str(path)}

    def _api_approve_assembly(self, body: dict[str, Any]) -> dict[str, Any]:
        from .approval import approve_assembly

        project_dir = self._project_dir(body)
        assembly_id = _required_str(body, "assembly_id")
        path = approve_assembly(
            project_dir,
            assembly_id,
            reviewer=str(body.get("reviewer") or "dashboard"),
            notes=str(body.get("notes") or ""),
        )
        return {"assembly_id": assembly_id, "approvals_path": str(path)}

    def _api_speech_clip(self, body: dict[str, Any]) -> dict[str, Any]:
        from .speech import create_selection_candidate, create_speech_candidate

        project_dir = self._project_dir(body)
        margin_before = float(body.get("margin_before", body.get("margin", 0.4)))
        margin_after = float(body.get("margin_after", body.get("margin", 0.4)))
        if body.get("start_word") is not None and body.get("end_word") is not None:
            candidate = create_selection_candidate(
                project_dir,
                self.config,
                int(body["start_word"]),
                int(body["end_word"]),
                margin_before=margin_before,
                margin_after=margin_after,
            )
        elif str(body.get("query", "")).strip():
            candidate = create_speech_candidate(
                project_dir,
                self.config,
                str(body["query"]),
                margin_before=margin_before,
                margin_after=margin_after,
                hit_index=int(body.get("hit", 0)),
            )
        else:
            raise ApiError(400, "Provide either 'query' or 'start_word' + 'end_word'")
        return {
            "clip_id": candidate["clip_id"],
            "start": candidate["start"],
            "end": candidate["end"],
            "decision": candidate["decision"],
        }

    def _api_edit(self, body: dict[str, Any]) -> dict[str, Any]:
        from .edits import add_assembly_edit

        project_dir = self._project_dir(body)
        assembly_id = _required_str(body, "assembly_id")
        op = _required_str(body, "op")
        path = add_assembly_edit(
            project_dir,
            assembly_id,
            _required_str(body, "segment_uid"),
            op,
            delta=float(body["delta"]) if body.get("delta") is not None else None,
            to_position=int(body["to_position"]) if body.get("to_position") is not None else None,
            text=str(body["text"]) if body.get("text") is not None else None,
            note=str(body.get("note") or ""),
        )
        return {"assembly_id": assembly_id, "op": op, "edits_path": str(path)}

    def _api_clear_edits(self, body: dict[str, Any]) -> dict[str, Any]:
        from .edits import clear_assembly_edits

        project_dir = self._project_dir(body)
        assembly_id = _required_str(body, "assembly_id")
        path = clear_assembly_edits(project_dir, assembly_id)
        return {"assembly_id": assembly_id, "edits_path": str(path)}

    def _api_reassemble(self, body: dict[str, Any]) -> dict[str, Any]:
        from .captions import build_assembly_captions
        from .assembly import build_assemblies

        project_dir = self._project_dir(body)
        assemblies_path = build_assemblies(project_dir, self.config)
        build_assembly_captions(project_dir, self.config)
        return {"assemblies_path": str(assemblies_path)}

    def _api_render(self, body: dict[str, Any]) -> dict[str, Any]:
        from .render import render_assemblies

        project_dir = self._project_dir(body)
        path = render_assemblies(
            project_dir,
            self.config,
            dry_run=bool(body.get("dry_run", False)),
            burn_captions=bool(body.get("burn_captions", self.burn_captions)),
        )
        return {"renders_path": str(path)}

    def _api_review_check(self, body: dict[str, Any]) -> dict[str, Any]:
        from .production_review import record_review_check

        project_dir = self._project_dir(body)
        evidence = body.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [evidence]
        if not isinstance(evidence, list):
            raise ApiError(400, "'evidence' must be a string or list")
        path = record_review_check(
            project_dir,
            _required_str(body, "check_id"),
            _required_str(body, "status"),
            reviewer=str(body.get("reviewer") or "dashboard"),
            evidence=[str(item) for item in evidence],
            notes=str(body.get("notes") or ""),
        )
        return {"review_path": str(path)}

    def _api_review_finalize(self, body: dict[str, Any]) -> dict[str, Any]:
        from .production_review import finalize_review

        project_dir = self._project_dir(body)
        path = finalize_review(
            project_dir,
            reviewer=str(body.get("reviewer") or "dashboard"),
        )
        return {"review_packet_path": str(path)}


def _required_str(body: dict[str, Any], key: str) -> str:
    value = str(body.get(key, "")).strip()
    if not value:
        raise ApiError(400, f"Missing '{key}'")
    return value


_API_ROUTES: dict[str, Callable[[DashboardApiHandler, dict[str, Any]], dict[str, Any]]] = {
    "/api/approve-clip": DashboardApiHandler._api_approve_clip,
    "/api/approve-assembly": DashboardApiHandler._api_approve_assembly,
    "/api/speech-clip": DashboardApiHandler._api_speech_clip,
    "/api/edit": DashboardApiHandler._api_edit,
    "/api/clear-edits": DashboardApiHandler._api_clear_edits,
    "/api/reassemble": DashboardApiHandler._api_reassemble,
    "/api/render": DashboardApiHandler._api_render,
    "/api/review-check": DashboardApiHandler._api_review_check,
    "/api/review-finalize": DashboardApiHandler._api_review_finalize,
}


def serve_dashboard(
    config: VideoReviewConfig,
    host: str = "127.0.0.1",
    port: int = 8080,
    interval: int = 30,
    *,
    render: bool = False,
    burn_captions: bool = False,
    scenes: bool = True,
    visuals: bool = True,
    assemble: bool = True,
    post_queue: bool = False,
    perception: bool = True,
) -> None:
    """
    Start the file-drop watcher (background thread) and serve the dashboard —
    including the interactive editor API — over HTTP.  Open
    http://localhost:<port>/ in a browser to review AND edit: approve, nudge,
    drop, reorder, create clips from the transcript, re-assemble, re-render.
    """
    from .dashboard import build_dashboard
    from .watcher import watch_loop

    dashboard_dir = config.paths.dashboard_dir
    dashboard_dir.mkdir(parents=True, exist_ok=True)
    # Build once up front so the first page load never 404s.
    build_dashboard(config)

    stop_event = threading.Event()

    def _watcher_thread() -> None:
        try:
            watch_loop(
                config,
                interval=interval,
                render=render,
                burn_captions=burn_captions,
                scenes=scenes,
                visuals=visuals,
                perception=perception,
                assemble=assemble,
                post_queue=post_queue,
                _stop_event=stop_event,
            )
        except Exception as exc:
            log.error("Watcher thread crashed: %s", exc)

    watcher = threading.Thread(target=_watcher_thread, name="vros-watcher", daemon=True)
    watcher.start()

    handler = _make_handler(config, dashboard_dir, burn_captions=burn_captions)
    server = http.server.ThreadingHTTPServer((host, port), handler)
    log.info("Dashboard server at http://%s:%d/  (Ctrl-C to stop)", host if host != "0.0.0.0" else "localhost", port)
    print(f"Dashboard: http://localhost:{port}/")
    print(f"Watching:  {config.paths.watch_dir.resolve()}")
    print(f"Drop video files or folders into the watch folder to begin processing.")
    print("Approve, edit, and create clips directly in the browser. Press Ctrl-C to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.shutdown()
        watcher.join(timeout=5)


def _make_handler(
    config: VideoReviewConfig,
    directory: Path,
    *,
    burn_captions: bool = False,
) -> type[DashboardApiHandler]:
    """Return a handler class bound to the dashboard directory + config."""
    lock = threading.Lock()

    class Handler(DashboardApiHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(directory), **kwargs)  # type: ignore[arg-type]

    Handler.config = config
    Handler.mutation_lock = lock
    Handler.burn_captions = burn_captions
    return Handler
