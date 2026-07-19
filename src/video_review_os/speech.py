"""Speech-addressable clip selection (issue #5).

Find a spoken phrase in the transcript, record the hits as an artifact, and turn a
hit into a normal clip candidate that goes through the exact same quality gate and
reject rules as automatic candidates. Reject clips are never assembled, rendered,
or queued; nothing here auto-publishes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .clip_select import CLIPS_SCHEMA_VERSION, _normalized_words
from .config import VideoReviewConfig
from .diarization import speaker_role_map
from .quality_gate import evaluate_candidate
from .utils import atomic_write_json, compute_transcript_hash, read_json, sha256_text, utc_now_iso

SPEECH_HITS_SCHEMA_VERSION = "video_review_os.speech_hits.v1"
CONTEXT_WORDS = 6


def search_transcript(
    project_dir: Path,
    query: str,
    speaker: str | None = None,
    speaker_role: str | None = None,
) -> list[dict[str, Any]]:
    """Search the project transcript for a spoken phrase. Returns matches, best first in
    transcript order. ``speaker``/``speaker_role`` filter to a diarized speaker id or the
    role assigned to it via ``assign_speaker_role``; both are no-ops on transcripts that
    were never diarized."""
    transcript = read_json(project_dir / "transcript.json")
    roles = speaker_role_map(project_dir)
    matches = find_matches(transcript, query, speaker_roles=roles)
    return _filter_by_speaker(matches, speaker, speaker_role)


def find_matches(
    transcript: dict[str, Any],
    query: str,
    speaker_roles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    query_tokens = _query_tokens(query)
    if not query_tokens:
        raise ValueError("Query contains no searchable words.")
    words = _usable_words(transcript.get("words", []))
    if words:
        return _word_matches(words, query_tokens, speaker_roles)
    return _segment_matches(transcript.get("segments", []), query_tokens, speaker_roles)


def _filter_by_speaker(
    matches: list[dict[str, Any]],
    speaker: str | None,
    speaker_role: str | None,
) -> list[dict[str, Any]]:
    if speaker:
        matches = [match for match in matches if match.get("speaker_id") == speaker]
    if speaker_role:
        wanted = speaker_role.strip().lower()
        matches = [match for match in matches if str(match.get("speaker_role") or "").lower() == wanted]
    return matches


def write_speech_hits(
    project_dir: Path,
    query: str,
    matches: list[dict[str, Any]],
    speaker: str | None = None,
    speaker_role: str | None = None,
) -> Path:
    """Write speech_hits.json. Written on every search, including zero matches."""
    source = read_json(project_dir / "source.json")
    artifact = {
        "schema_version": SPEECH_HITS_SCHEMA_VERSION,
        "created_at": utc_now_iso(),
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "query": query,
        "speaker_filter": speaker,
        "speaker_role_filter": speaker_role,
        "matches": [dict(match, hit_id=_hit_id(idx)) for idx, match in enumerate(matches, start=1)],
    }
    out = project_dir / "speech_hits.json"
    atomic_write_json(out, artifact)
    return out


def create_speech_candidate(
    project_dir: Path,
    config: VideoReviewConfig,
    query: str,
    margin_before: float = 0.4,
    margin_after: float = 0.4,
    hit_index: int = 0,
    speaker: str | None = None,
    speaker_role: str | None = None,
) -> dict[str, Any]:
    """Turn a speech hit into a clip candidate in clips.json, gated exactly like automatic
    candidates. ``speaker``/``speaker_role`` restrict which hits are eligible (issue #14);
    ``hit_index`` then selects among that filtered set."""
    source = read_json(project_dir / "source.json")
    transcript = read_json(project_dir / "transcript.json")
    roles = speaker_role_map(project_dir)
    matches = _filter_by_speaker(find_matches(transcript, query, speaker_roles=roles), speaker, speaker_role)
    write_speech_hits(project_dir, query, matches, speaker=speaker, speaker_role=speaker_role)
    if not matches:
        raise ValueError(f"No transcript matches for query: {query!r}")
    if not 0 <= hit_index < len(matches):
        raise ValueError(f"Hit index {hit_index} is out of range; query has {len(matches)} match(es).")
    match = matches[hit_index]
    provenance = {
        "kind": "speech",
        "origin": "search",
        "query": query,
        "hit_id": _hit_id(hit_index + 1),
        "matched_words": list(match.get("matched_words", [])),
        "speaker_id": match.get("speaker_id"),
        "speaker_role": match.get("speaker_role"),
    }
    return _append_speech_candidate(
        project_dir,
        config,
        source,
        transcript,
        phrase_start=float(match["start"]),
        phrase_end=float(match["end"]),
        fallback_text=str(match["text"]),
        provenance=provenance,
        margin_before=margin_before,
        margin_after=margin_after,
    )


def create_selection_candidate(
    project_dir: Path,
    config: VideoReviewConfig,
    start_word: int,
    end_word: int,
    margin_before: float = 0.4,
    margin_after: float = 0.4,
) -> dict[str, Any]:
    """Turn an explicit transcript word range (inclusive indices into ``transcript.words``)
    into a clip candidate — the dashboard's click-to-create path. Same margins, same
    quality gate, same reject rules as every other candidate."""
    source = read_json(project_dir / "source.json")
    transcript = read_json(project_dir / "transcript.json")
    start_word = int(start_word)
    end_word = int(end_word)
    if start_word > end_word:
        start_word, end_word = end_word, start_word
    usable = _usable_words(transcript.get("words", []))
    if not usable:
        raise ValueError("Transcript has no usable word timestamps; use a phrase query instead.")
    run = [word for word in usable if start_word <= word["index"] <= end_word]
    if not run:
        raise ValueError(
            f"Word range {start_word}:{end_word} matches no transcript words "
            f"(usable indices span {usable[0]['index']}..{usable[-1]['index']})."
        )
    roles = speaker_role_map(project_dir)
    speaker_id = run[0].get("speaker_id")
    provenance = {
        "kind": "speech",
        "origin": "transcript_selection",
        "query": " ".join(word["word"] for word in run),
        "matched_words": [word["index"] for word in run],
        "speaker_id": speaker_id,
        "speaker_role": roles.get(speaker_id) if speaker_id else None,
    }
    return _append_speech_candidate(
        project_dir,
        config,
        source,
        transcript,
        phrase_start=run[0]["start"],
        phrase_end=run[-1]["end"],
        fallback_text=provenance["query"],
        provenance=provenance,
        margin_before=margin_before,
        margin_after=margin_after,
    )


def _append_speech_candidate(
    project_dir: Path,
    config: VideoReviewConfig,
    source: dict[str, Any],
    transcript: dict[str, Any],
    *,
    phrase_start: float,
    phrase_end: float,
    fallback_text: str,
    provenance: dict[str, Any],
    margin_before: float,
    margin_after: float,
) -> dict[str, Any]:
    margin_before = max(0.0, float(margin_before))
    margin_after = max(0.0, float(margin_after))
    media_duration = source.get("media", {}).get("duration_seconds")
    start = max(0.0, phrase_start - margin_before)
    end = phrase_end + margin_after
    if media_duration is not None:
        end = min(end, float(media_duration))
    end = max(end, start)
    provenance = dict(provenance, margin_before=margin_before, margin_after=margin_after)

    words = [
        word
        for word in _normalized_words(transcript.get("words", []))
        if word["start"] >= start - 1e-6 and word["end"] <= end + 1e-6
    ]
    text = " ".join(word["word"] for word in words).strip() or fallback_text

    clips_path = project_dir / "clips.json"
    if clips_path.exists():
        artifact = read_json(clips_path)
    else:
        artifact = {
            "created_at": utc_now_iso(),
            "project_id": source["project_id"],
            "source_sha256": source["source"]["sha256"],
            "candidates": [],
            "selection_policy": {
                "default_render_decisions": list(config.render.default_decisions),
                "reject_never_renders": True,
                "auto_publish_enabled": False,
            },
        }
    artifact["schema_version"] = CLIPS_SCHEMA_VERSION
    candidates = artifact.setdefault("candidates", [])

    candidate = {
        "clip_id": _next_speech_clip_id(candidates),
        "project_id": source["project_id"],
        "source_sha256": source["source"]["sha256"],
        "transcript_sha256": transcript.get("transcript_sha256")
        or (compute_transcript_hash(transcript) if transcript else None),
        "start": round(start, 3),
        "end": round(end, 3),
        "text": text,
        "text_sha256": sha256_text(text),
        "words": words,
        "media_duration_seconds": media_duration,
        "provenance": provenance,
    }
    candidate["quality_gate"] = evaluate_candidate(candidate, config.gate)
    candidate["decision"] = candidate["quality_gate"]["decision"]
    candidates.append(candidate)
    atomic_write_json(clips_path, artifact)
    return candidate


def _hit_id(index: int) -> str:
    return f"speech-hit-{index:03d}"


def _next_speech_clip_id(candidates: list[dict[str, Any]]) -> str:
    highest = 0
    for candidate in candidates:
        matched = re.fullmatch(r"speech-(\d+)", str(candidate.get("clip_id", "")))
        if matched:
            highest = max(highest, int(matched.group(1)))
    return f"speech-{highest + 1:03d}"


def _norm_token(value: str) -> str:
    return re.sub(r"[^a-z0-9']+", "", value.lower())


def _query_tokens(query: str) -> list[str]:
    return [token for token in (_norm_token(part) for part in str(query).split()) if token]


def _usable_words(raw_words: Any) -> list[dict[str, Any]]:
    """Transcript words with usable timestamps, keyed back to their original index."""
    words = []
    for idx, item in enumerate(raw_words or []):
        try:
            word = str(item.get("word", "")).strip()
            norm = _norm_token(word)
            if not norm:
                continue
            words.append(
                {
                    "index": idx,
                    "word": word,
                    "norm": norm,
                    "start": float(item["start"]),
                    "end": float(item["end"]),
                    "confidence": item.get("confidence"),
                    "speaker_id": item.get("speaker_id"),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return words


def _find_token_runs(tokens: list[str], query_tokens: list[str]) -> list[int]:
    span = len(query_tokens)
    return [pos for pos in range(len(tokens) - span + 1) if tokens[pos : pos + span] == query_tokens]


def _word_matches(
    words: list[dict[str, Any]],
    query_tokens: list[str],
    speaker_roles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    speaker_roles = speaker_roles or {}
    matches = []
    norms = [word["norm"] for word in words]
    for pos in _find_token_runs(norms, query_tokens):
        run = words[pos : pos + len(query_tokens)]
        confidences = [word["confidence"] for word in run if isinstance(word["confidence"], (int, float))]
        context_lo = max(0, pos - CONTEXT_WORDS)
        context_hi = min(len(words), pos + len(query_tokens) + CONTEXT_WORDS)
        speaker_id = run[0].get("speaker_id")
        matches.append(
            {
                "start": round(run[0]["start"], 3),
                "end": round(run[-1]["end"], 3),
                "text": " ".join(word["word"] for word in run),
                "matched_words": [word["index"] for word in run],
                "context": " ".join(word["word"] for word in words[context_lo:context_hi]),
                "speaker_id": speaker_id,
                "speaker_role": speaker_roles.get(speaker_id) if speaker_id else None,
                "confidence": min(confidences) if confidences else None,
                "match_kind": "words",
            }
        )
    return matches


def _segment_matches(
    raw_segments: Any,
    query_tokens: list[str],
    speaker_roles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Fallback when the transcript has no usable word timestamps: segment-level ranges."""
    speaker_roles = speaker_roles or {}
    matches = []
    for segment in raw_segments or []:
        text = str(segment.get("text", "")).strip()
        tokens = [token for token in (_norm_token(part) for part in text.split()) if token]
        if not _find_token_runs(tokens, query_tokens):
            continue
        try:
            start = float(segment["start"])
            end = float(segment["end"])
        except (KeyError, TypeError, ValueError):
            continue
        speaker_id = segment.get("speaker_id")
        matches.append(
            {
                "start": round(start, 3),
                "end": round(end, 3),
                "text": text,
                "matched_words": [],
                "context": text,
                "speaker_id": speaker_id,
                "speaker_role": speaker_roles.get(speaker_id) if speaker_id else None,
                "confidence": None,
                "match_kind": "segment",
            }
        )
    return matches
