"""Speaker diarization (issue #14): optional, pluggable per-word speaker metadata.

Diarization assigns a ``speaker_id`` to transcript words when a provider is
configured. It never blocks transcript-only workflows: the default ``none``
provider leaves every word's ``speaker_id`` as ``None``, and transcripts that
predate this feature (or were never diarized) remain valid — every consumer
treats a missing ``speaker_id`` as an unknown speaker.

Speaker *role* (customer/founder/agent/...) is never guessed by a provider. It
lives in a separate ``speaker_roles.json`` sidecar keyed by ``speaker_id``, so
correcting a misassigned role never requires re-running diarization or
touching the transcript — mirrors ``assembly_edits.json``'s "correction
sidecar applied at read time" shape.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .config import DiarizationConfig, VideoReviewConfig
from .utils import atomic_write_json, compute_transcript_hash, read_json, utc_now_iso

SPEAKER_ROLES_SCHEMA_VERSION = "video_review_os.speaker_roles.v1"


PROVIDER_KIND = "diarization"


class DiarizationProvider(ABC):
    @abstractmethod
    def diarize(self, transcript: dict[str, Any]) -> dict[str, Any]:
        """Return ``{"provider", "status", "speaker_ids", ["errors"]}``.

        ``speaker_ids`` is aligned 1:1 with ``transcript["words"]`` (``None`` for
        any word the provider could not attribute to a speaker).
        """
        raise NotImplementedError


class NoneDiarizationProvider(DiarizationProvider):
    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason

    def diarize(self, transcript: dict[str, Any]) -> dict[str, Any]:
        words = transcript.get("words", []) or []
        result: dict[str, Any] = {"provider": "none", "status": "skipped", "speaker_ids": [None] * len(words)}
        if self.reason:
            result["errors"] = [self.reason]
        return result


class GenericHttpDiarizationProvider(DiarizationProvider):
    def __init__(self, config: DiarizationConfig) -> None:
        self.config = config

    def diarize(self, transcript: dict[str, Any]) -> dict[str, Any]:
        words = transcript.get("words", []) or []
        endpoint = os.getenv(self.config.hosted_endpoint_env, "")
        if not endpoint:
            return NoneDiarizationProvider(f"Missing hosted diarization endpoint env: {self.config.hosted_endpoint_env}").diarize(
                transcript
            )
        try:
            import requests  # type: ignore[import-not-found]
        except ImportError:
            return NoneDiarizationProvider("requests is not installed").diarize(transcript)

        api_key = os.getenv(self.config.hosted_api_key_env, "")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            response = requests.post(
                endpoint,
                headers=headers,
                json={"words": words, "segments": transcript.get("segments", [])},
                timeout=120,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:  # noqa: BLE001 - any provider failure must degrade, never abort.
            return {
                "provider": "none",
                "status": "fallback",
                "errors": ["Diarization provider failed; left speakers unassigned."],
                "speaker_ids": [None] * len(words),
            }

        raw_ids = payload.get("speaker_ids")
        if not isinstance(raw_ids, list) or len(raw_ids) != len(words):
            return {
                "provider": "none",
                "status": "fallback",
                "errors": ["Diarization provider returned a malformed speaker_ids list."],
                "speaker_ids": [None] * len(words),
            }
        speaker_ids = [str(item) if item is not None else None for item in raw_ids]
        return {"provider": "generic-http", "status": "ok", "speaker_ids": speaker_ids}


def register_builtin_providers() -> None:
    from . import providers

    providers.register(
        PROVIDER_KIND,
        "none",
        lambda _config: NoneDiarizationProvider(),
        summary="Diarization off. Transcripts stay valid without speaker ids.",
        source="builtin",
        fallback=True,
    )
    for alias in ("", "off", "disabled", "fallback"):
        providers.register_alias(PROVIDER_KIND, alias, "none")
    providers.register(
        PROVIDER_KIND,
        "generic-http",
        GenericHttpDiarizationProvider,
        summary="POST the transcript to your own diarization endpoint.",
        source="builtin",
        requires=("requests",),
    )


def provider_for(config: DiarizationConfig) -> DiarizationProvider:
    from . import providers

    providers.ensure_builtins()
    if providers.spec_for(PROVIDER_KIND, config.provider or "none") is None:
        return NoneDiarizationProvider(f"Unknown diarization provider: {config.provider}")
    return providers.resolve(PROVIDER_KIND, config, name=(config.provider or "none"))


def diarize_project(project_dir: Path, config: VideoReviewConfig) -> Path:
    """Run the configured diarization provider and write ``speaker_id`` onto each
    transcript word in place. Always writes a valid ``transcript.json``, even when
    diarization is unconfigured or fails — existing consumers never break."""
    transcript_path = project_dir / "transcript.json"
    transcript = read_json(transcript_path)
    words = transcript.get("words", []) or []

    result = provider_for(config.diarization).diarize(transcript)
    speaker_ids = list(result.get("speaker_ids") or [])
    if len(speaker_ids) != len(words):
        speaker_ids = (speaker_ids + [None] * len(words))[: len(words)]

    new_words = []
    speakers_seen: list[str] = []
    for word, speaker_id in zip(words, speaker_ids):
        word = dict(word)
        word["speaker_id"] = speaker_id
        new_words.append(word)
        if speaker_id and speaker_id not in speakers_seen:
            speakers_seen.append(speaker_id)
    transcript["words"] = new_words

    diarization_meta: dict[str, Any] = {
        "provider": result.get("provider", "none"),
        "status": result.get("status", "skipped"),
        "speakers": speakers_seen,
        "diarized_at": utc_now_iso(),
    }
    if result.get("errors"):
        diarization_meta["errors"] = result["errors"]
    transcript["diarization"] = diarization_meta
    transcript["transcript_sha256"] = compute_transcript_hash(transcript)

    atomic_write_json(transcript_path, transcript)
    return transcript_path


def known_speakers(transcript: dict[str, Any]) -> list[str]:
    """Distinct speaker ids present on transcript words, in first-seen order."""
    seen: list[str] = []
    for word in transcript.get("words", []) or []:
        speaker_id = word.get("speaker_id")
        if speaker_id and speaker_id not in seen:
            seen.append(speaker_id)
    return seen


def load_speaker_roles(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "speaker_roles.json"
    if not path.exists():
        return {"schema_version": SPEAKER_ROLES_SCHEMA_VERSION, "roles": {}}
    return read_json(path)


def speaker_role_map(project_dir: Path) -> dict[str, str]:
    """``{speaker_id: role}`` for every manually assigned speaker, read fresh each call
    so a role correction takes effect on the next search without touching the transcript."""
    doc = load_speaker_roles(project_dir)
    roles = {}
    for speaker_id, entry in (doc.get("roles") or {}).items():
        role = (entry or {}).get("role")
        if role:
            roles[str(speaker_id)] = str(role)
    return roles


def assign_speaker_role(project_dir: Path, speaker_id: str, role: str, label: str | None = None) -> Path:
    """Manually assign (or correct) the role for a speaker id. CLI: ``assign-speaker``."""
    speaker_id = str(speaker_id).strip()
    role = str(role).strip()
    if not speaker_id:
        raise ValueError("speaker_id is required")
    if not role:
        raise ValueError("role is required")
    doc = load_speaker_roles(project_dir)
    roles = dict(doc.get("roles") or {})
    entry = dict(roles.get(speaker_id) or {})
    entry["role"] = role
    if label is not None:
        entry["label"] = label
    entry["assigned_at"] = utc_now_iso()
    entry["source"] = "manual"
    roles[speaker_id] = entry
    doc["schema_version"] = SPEAKER_ROLES_SCHEMA_VERSION
    doc["roles"] = roles
    out = project_dir / "speaker_roles.json"
    atomic_write_json(out, doc)
    return out
