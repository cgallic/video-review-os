from __future__ import annotations

import http.server
import logging
import os
import threading
from pathlib import Path

from .config import VideoReviewConfig

log = logging.getLogger("video_review_os.serve")


class _DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        log.debug(format, *args)


def serve_dashboard(
    config: VideoReviewConfig,
    host: str = "0.0.0.0",
    port: int = 8080,
    interval: int = 30,
    *,
    render: bool = False,
    burn_captions: bool = False,
    scenes: bool = True,
    visuals: bool = True,
    assemble: bool = True,
    post_queue: bool = False,
) -> None:
    """
    Start the file-drop watcher (background thread) and serve the dashboard
    over HTTP.  Open http://localhost:<port>/ in a browser to see live status.
    """
    from .watcher import watch_loop

    dashboard_dir = config.paths.dashboard_dir
    dashboard_dir.mkdir(parents=True, exist_ok=True)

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
                assemble=assemble,
                post_queue=post_queue,
                _stop_event=stop_event,
            )
        except Exception as exc:
            log.error("Watcher thread crashed: %s", exc)

    watcher = threading.Thread(target=_watcher_thread, name="vros-watcher", daemon=True)
    watcher.start()

    handler = _make_handler(dashboard_dir)
    server = http.server.HTTPServer((host, port), handler)
    log.info("Dashboard server at http://%s:%d/  (Ctrl-C to stop)", host if host != "0.0.0.0" else "localhost", port)
    print(f"Dashboard: http://localhost:{port}/")
    print(f"Watching:  {config.paths.watch_dir.resolve()}")
    print(f"Drop video files or folders into the watch folder to begin processing.")
    print("Press Ctrl-C to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.shutdown()
        watcher.join(timeout=5)


def _make_handler(directory: Path) -> type[http.server.SimpleHTTPRequestHandler]:
    """Return an HTTPServer handler class bound to the given directory."""
    class Handler(_DashboardHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(directory), **kwargs)  # type: ignore[arg-type]

    return Handler
