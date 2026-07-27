from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config import VideoReviewConfig
from .ingest import ingest_video
from .utils import atomic_write_json, ensure_dir, utc_now_iso

DESCRIPT_API_BASE = "https://descriptapi.com/v1"
PROVIDERS = ("auto", "local", "http", "google-drive", "descript")
_DESCRIPT_PROJECT_RE = re.compile(
    r"^https://web\.descript\.com/(?P<project>[0-9a-f-]{36})(?:/(?P<composition>[^/?#]+))?",
    re.IGNORECASE,
)
_DRIVE_FILE_RE = re.compile(r"/file/d/([^/]+)")


def ingest_source(
    source: str,
    config: VideoReviewConfig,
    *,
    provider: str = "auto",
    name: str | None = None,
    editable_source_url: str | None = None,
    descript_api_token: str | None = None,
    descript_resolution: str = "1080p",
    poll_interval: float = 2.0,
    timeout_seconds: float = 900.0,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> Path:
    """Normalize local, HTTP, Google Drive, and Descript sources into one project."""
    resolved_provider = detect_provider(source) if provider == "auto" else provider
    if resolved_provider not in PROVIDERS[1:]:
        raise ValueError(f"unsupported ingestion provider: {resolved_provider}")

    provenance: dict[str, Any] = {
        "schema_version": "video_review_os.ingestion.v1",
        "ingested_at": utc_now_iso(),
        "provider": resolved_provider,
        "requested_source": source,
        "editable_source_url": editable_source_url,
    }
    if resolved_provider == "local":
        local_path = Path(source).expanduser().resolve()
    elif resolved_provider == "descript":
        token = descript_api_token or os.environ.get("DESCRIPT_API_TOKEN")
        if not token:
            raise ValueError("DESCRIPT_API_TOKEN is required for Descript ingestion")
        publish = publish_descript_project(
            source,
            token,
            resolution=descript_resolution,
            poll_interval=poll_interval,
            timeout_seconds=timeout_seconds,
            urlopen=urlopen,
        )
        filename = name or f"{publish['project_id']}-{publish.get('composition_id') or 'composition'}.mp4"
        local_path = download_media(
            publish["download_url"],
            config.paths.watch_dir / "_ingested",
            filename,
            urlopen=urlopen,
        )
        provenance.update(
            {
                "editable_source_url": source,
                "remote": {
                    "project_id": publish["project_id"],
                    "composition_id": publish.get("composition_id"),
                    "job_id": publish["job_id"],
                    "share_url": publish.get("share_url"),
                    "download_url_expires_at": publish.get("download_url_expires_at"),
                    "resolution": descript_resolution,
                },
            }
        )
    else:
        download_url = google_drive_download_url(source) if resolved_provider == "google-drive" else source
        filename = name or remote_filename(source, default="ingested-video.mp4")
        local_path = download_media(
            download_url,
            config.paths.watch_dir / "_ingested",
            filename,
            urlopen=urlopen,
        )
        provenance["remote"] = {"download_url": download_url}

    project_dir = ingest_video(local_path, config)
    source_doc = json.loads((project_dir / "source.json").read_text(encoding="utf-8"))
    provenance["project_id"] = source_doc["project_id"]
    provenance["source_sha256"] = source_doc["source"]["sha256"]
    provenance["local_path"] = str(local_path)
    atomic_write_json(project_dir / "ingestion.json", provenance)
    return project_dir


def detect_provider(source: str) -> str:
    if _DESCRIPT_PROJECT_RE.match(source):
        return "descript"
    parsed = urllib.parse.urlparse(source)
    host = (parsed.hostname or "").lower()
    if host == "drive.google.com":
        return "google-drive"
    if parsed.scheme in {"http", "https"}:
        return "http"
    return "local"


def parse_descript_url(url: str) -> tuple[str, str | None]:
    match = _DESCRIPT_PROJECT_RE.match(url)
    if not match:
        raise ValueError("Descript source must be a web.descript.com project/composition URL")
    return match.group("project"), match.group("composition")


def publish_descript_project(
    project_url: str,
    token: str,
    *,
    resolution: str = "1080p",
    poll_interval: float = 2.0,
    timeout_seconds: float = 900.0,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    project_id, composition_id = parse_descript_url(project_url)
    payload: dict[str, Any] = {
        "project_id": project_id,
        "media_type": "Video",
        "resolution": resolution,
    }
    if composition_id:
        payload["composition_id"] = composition_id
    created = _descript_json(
        f"{DESCRIPT_API_BASE}/jobs/publish",
        token,
        method="POST",
        payload=payload,
        urlopen=urlopen,
    )
    job_id = created.get("job_id")
    if not job_id:
        raise RuntimeError("Descript publish did not return a job_id")

    deadline = time.monotonic() + timeout_seconds
    while True:
        job = _descript_json(f"{DESCRIPT_API_BASE}/jobs/{job_id}", token, urlopen=urlopen)
        state = str(job.get("job_state", "")).lower()
        if state == "stopped":
            result = job.get("result") or {}
            if result.get("status") != "success" or not result.get("download_url"):
                raise RuntimeError(f"Descript publish failed: {result or job}")
            return {
                "job_id": job_id,
                "project_id": project_id,
                "composition_id": composition_id,
                "download_url": result["download_url"],
                "download_url_expires_at": result.get("download_url_expires_at"),
                "share_url": result.get("share_url"),
            }
        if state in {"failed", "cancelled", "error"}:
            raise RuntimeError(f"Descript publish failed: {job}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Descript publish timed out after {timeout_seconds:g}s")
        time.sleep(max(0.05, poll_interval))


def download_media(
    url: str,
    destination_dir: Path,
    filename: str,
    *,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> Path:
    safe_name = Path(filename).name
    if not safe_name:
        raise ValueError("download filename is required")
    ensure_dir(destination_dir)
    out = destination_dir / safe_name
    tmp = out.with_suffix(out.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "VideoReviewOS/0.4"})
    try:
        with urlopen(request, timeout=120) as response, tmp.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError("download returned an empty file")
        os.replace(tmp, out)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return out


def google_drive_download_url(url: str) -> str:
    match = _DRIVE_FILE_RE.search(url)
    if not match:
        parsed = urllib.parse.urlparse(url)
        file_id = urllib.parse.parse_qs(parsed.query).get("id", [None])[0]
    else:
        file_id = match.group(1)
    if not file_id:
        raise ValueError("Google Drive URL does not contain a file id")
    return "https://drive.usercontent.google.com/download?" + urllib.parse.urlencode(
        {"id": file_id, "export": "download", "confirm": "t"}
    )


def remote_filename(url: str, *, default: str) -> str:
    name = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
    return name if Path(name).suffix else default


def _descript_json(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "VideoReviewOS/0.4",
        },
    )
    try:
        with urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Descript API returned HTTP {error.code}: {body}") from error
