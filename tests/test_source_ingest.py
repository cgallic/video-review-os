from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from video_review_os.source_ingest import (
    detect_provider,
    download_media,
    google_drive_download_url,
    parse_descript_url,
    publish_descript_project,
)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def test_detect_provider_is_general():
    assert detect_provider("video.mp4") == "local"
    assert detect_provider("https://cdn.example.com/final.mp4") == "http"
    assert detect_provider("https://drive.google.com/file/d/file123/view") == "google-drive"
    assert (
        detect_provider("https://web.descript.com/6153d519-ce89-4a34-b8f7-55d51c33f262/608ed")
        == "descript"
    )


def test_parse_descript_project_and_composition():
    assert parse_descript_url(
        "https://web.descript.com/6153d519-ce89-4a34-b8f7-55d51c33f262/608ed?editorVariant=default"
    ) == ("6153d519-ce89-4a34-b8f7-55d51c33f262", "608ed")


def test_google_drive_share_link_becomes_download_url():
    result = google_drive_download_url("https://drive.google.com/file/d/abc-123/view?usp=drive_link")
    assert result.startswith("https://drive.usercontent.google.com/download?")
    assert "id=abc-123" in result


def test_download_media_writes_atomically(tmp_path):
    out = download_media(
        "https://cdn.example.com/final.mp4",
        tmp_path,
        "final.mp4",
        urlopen=lambda *_args, **_kwargs: Response(b"video-bytes"),
    )
    assert out.read_bytes() == b"video-bytes"
    assert not (tmp_path / "final.mp4.part").exists()


def test_descript_publish_polls_and_returns_signed_download(monkeypatch):
    calls = []
    responses = [
        {"job_id": "job-1", "project_id": "6153d519-ce89-4a34-b8f7-55d51c33f262"},
        {"job_id": "job-1", "job_state": "running"},
        {
            "job_id": "job-1",
            "job_state": "stopped",
            "result": {
                "status": "success",
                "download_url": "https://storage.example.com/final.mp4?signed=1",
                "download_url_expires_at": "2026-07-28T00:00:00Z",
                "share_url": "https://share.descript.com/view/example",
            },
        },
    ]

    def fake_open(request, **_kwargs):
        calls.append(request)
        return Response(json.dumps(responses.pop(0)).encode())

    monkeypatch.setattr("video_review_os.source_ingest.time.sleep", lambda _seconds: None)
    result = publish_descript_project(
        "https://web.descript.com/6153d519-ce89-4a34-b8f7-55d51c33f262/608ed",
        "secret-token",
        poll_interval=0.05,
        urlopen=fake_open,
    )
    assert result["job_id"] == "job-1"
    assert result["composition_id"] == "608ed"
    assert result["download_url"].endswith("signed=1")
    publish_payload = json.loads(calls[0].data.decode())
    assert publish_payload == {
        "project_id": "6153d519-ce89-4a34-b8f7-55d51c33f262",
        "composition_id": "608ed",
        "media_type": "Video",
        "resolution": "1080p",
    }
    assert calls[0].headers["Authorization"] == "Bearer secret-token"


def test_descript_requires_project_url():
    with pytest.raises(ValueError, match="web.descript.com"):
        parse_descript_url("https://share.descript.com/view/example")
