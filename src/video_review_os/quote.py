"""Quote ledger (issue #9): reusable, source-backed proof assets.

Many useful video moments are proof assets before they are clips: hooks,
testimonials, objection answers, feature claims, emotional moments. This
ledger turns a selected speech moment into a durable, source-backed content
asset — independent of whether a clip ever gets rendered — so downstream
content workflows (see ``export.py`` / issue #12) can consume proof without
re-scrubbing video.

The ledger is per-project (``quote_ledger.json``, alongside ``clips.json`` and
``speech_hits.json``). Every quote keeps source lineage: source hash, project
id, timestamp range, transcript text, and — when created from a search hit or
existing candidate — the ref it came from. Rejected quotes are never treated
as approved proof; superseded quotes point at the stronger asset that
replaced them instead of being deleted.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .diarization import speaker_role_map
from .speech import _filter_by_speaker, _usable_words, find_matches
from .utils import atomic_write_json, compute_transcript_hash, read_json, sha256_text, utc_now_iso

QUOTE_LEDGER_SCHEMA_VERSION = "video_review_os.quote_ledger.v1"
QUOTE_STATUSES = ("candidate", "approved", "used", "rejected", "superseded")
EXPORT_ELIGIBLE_STATUSES = ("approved", "used")


def load_quote_ledger(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "quote_ledger.json"
    if not path.exists():
        return {"schema_version": QUOTE_LEDGER_SCHEMA_VERSION, "quotes": []}
    return read_json(path)


def list_quotes(project_dir: Path, status: str | None = None, tag: str | None = None) -> list[dict[str, Any]]:
    quotes = load_quote_ledger(project_dir).get("quotes", [])
    if status is not None:
        quotes = [quote for quote in quotes if quote.get("status") == status]
    if tag is not None:
        quotes = [quote for quote in quotes if tag in (quote.get("tags") or [])]
    return quotes


def is_export_eligible(quote: dict[str, Any]) -> bool:
    """Only approved/used quotes may be exported as approved proof (issues #9, #12)."""
    return quote.get("status") in EXPORT_ELIGIBLE_STATUSES


def add_quote(
    project_dir: Path,
    *,
    query: str | None = None,
    hit_index: int = 0,
    words: tuple[int, int] | None = None,
    from_candidate: str | None = None,
    start: float | None = None,
    end: float | None = None,
    text: str | None = None,
    tags: list[str] | None = None,
    speaker: str | None = None,
    speaker_role: str | None = None,
) -> dict[str, Any]:
    """Create (or, for an exact duplicate, reuse) a quote. Exactly one origin is
    required: ``query`` (transcript search), ``words`` (explicit transcript word
    range), ``from_candidate`` (existing clip candidate id), or ``start``/``end``
    (manual range, requires ``text``)."""
    origins_given = sum(
        1
        for given in (query is not None, words is not None, from_candidate is not None, start is not None or end is not None)
        if given
    )
    if origins_given != 1:
        raise ValueError("Provide exactly one of: --query, --words, --from-candidate, or --start/--end.")

    source = read_json(project_dir / "source.json")
    source_sha256 = source["source"]["sha256"]

    if query is not None:
        origin = _from_query(project_dir, query, hit_index, speaker, speaker_role)
    elif words is not None:
        origin = _from_words(project_dir, words)
    elif from_candidate is not None:
        origin = _from_candidate(project_dir, from_candidate)
    else:
        if start is None or end is None:
            raise ValueError("A manual range requires both --start and --end.")
        if not text or not text.strip():
            raise ValueError("A manual range requires --text.")
        origin = {
            "start": float(start),
            "end": float(end),
            "text": text.strip(),
            "speaker_id": None,
            "clip_candidate_id": None,
            "transcript_sha256": None,
            "provenance": {"kind": "manual"},
        }

    q_start, q_end, q_text = origin["start"], origin["end"], origin["text"]
    speaker_id = origin["speaker_id"]
    clip_candidate_id = origin["clip_candidate_id"]
    transcript_sha256 = origin["transcript_sha256"]
    provenance = origin["provenance"]

    if q_end < q_start:
        raise ValueError(f"end ({q_end}) must not be before start ({q_start}).")

    roles = speaker_role_map(project_dir)
    resolved_role = roles.get(speaker_id) if speaker_id else None

    doc = load_quote_ledger(project_dir)
    quotes = doc.setdefault("quotes", [])
    key = _quote_key(source_sha256, q_start, q_end, q_text)
    tag_list = sorted({str(t).strip() for t in (tags or []) if str(t).strip()})

    existing = next((q for q in quotes if q.get("quote_key") == key and q.get("status") != "rejected"), None)
    if existing is not None:
        merged_tags = sorted(set(existing.get("tags", [])) | set(tag_list))
        if merged_tags != existing.get("tags"):
            existing["tags"] = merged_tags
            existing["updated_at"] = utc_now_iso()
            _save(project_dir, doc)
        return existing

    today = utc_now_iso()[:10].replace("-", "")
    quote = {
        "quote_id": _next_quote_id(quotes, today),
        "quote_key": key,
        "source_project": source["project_id"],
        "source_sha256": source_sha256,
        "speaker_id": speaker_id,
        "speaker_role": resolved_role,
        "text": q_text,
        "start": round(q_start, 3),
        "end": round(q_end, 3),
        "clip_candidate_id": clip_candidate_id,
        "transcript_sha256": transcript_sha256,
        "tags": tag_list,
        "status": "candidate",
        "provenance": provenance,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
    }
    quotes.append(quote)
    _save(project_dir, doc)
    return quote


def set_quote_status(
    project_dir: Path,
    quote_id: str,
    status: str,
    note: str | None = None,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    if status not in QUOTE_STATUSES:
        raise ValueError(f"Unknown status {status!r}; expected one of {', '.join(QUOTE_STATUSES)}.")
    doc = load_quote_ledger(project_dir)
    quotes = doc.get("quotes", [])
    quote = next((item for item in quotes if item.get("quote_id") == quote_id), None)
    if quote is None:
        raise ValueError(f"Quote not found: {quote_id}")
    if status == "superseded" and not superseded_by:
        raise ValueError("Marking a quote superseded requires superseded_by (the stronger quote's id).")

    quote["status"] = status
    quote["updated_at"] = utc_now_iso()
    if note is not None:
        quote["status_note"] = note
    if status == "superseded":
        quote["superseded_by"] = superseded_by
    else:
        quote.pop("superseded_by", None)
    _save(project_dir, doc)
    return quote


# ---------------------------------------------------------------------------
# Origins
# ---------------------------------------------------------------------------


def _from_query(
    project_dir: Path,
    query: str,
    hit_index: int,
    speaker: str | None,
    speaker_role: str | None,
) -> dict[str, Any]:
    transcript = read_json(project_dir / "transcript.json")
    roles = speaker_role_map(project_dir)
    matches = _filter_by_speaker(find_matches(transcript, query, speaker_roles=roles), speaker, speaker_role)
    if not matches:
        raise ValueError(f"No transcript matches for query: {query!r}")
    if not 0 <= hit_index < len(matches):
        raise ValueError(f"Hit index {hit_index} is out of range; query has {len(matches)} match(es).")
    match = matches[hit_index]
    provenance = {
        "kind": "speech_search",
        "query": query,
        "hit_id": f"speech-hit-{hit_index + 1:03d}",
        "matched_words": list(match.get("matched_words", [])),
    }
    return {
        "start": float(match["start"]),
        "end": float(match["end"]),
        "text": str(match["text"]),
        "speaker_id": match.get("speaker_id"),
        "clip_candidate_id": None,
        "transcript_sha256": transcript.get("transcript_sha256") or compute_transcript_hash(transcript),
        "provenance": provenance,
    }


def _from_words(project_dir: Path, words: tuple[int, int]) -> dict[str, Any]:
    transcript = read_json(project_dir / "transcript.json")
    start_word, end_word = sorted(int(value) for value in words)
    usable = _usable_words(transcript.get("words", []))
    if not usable:
        raise ValueError("Transcript has no usable word timestamps; use --query or --start/--end instead.")
    run = [word for word in usable if start_word <= word["index"] <= end_word]
    if not run:
        raise ValueError(
            f"Word range {start_word}:{end_word} matches no transcript words "
            f"(usable indices span {usable[0]['index']}..{usable[-1]['index']})."
        )
    text = " ".join(word["word"] for word in run)
    provenance = {"kind": "transcript_selection", "matched_words": [word["index"] for word in run]}
    return {
        "start": run[0]["start"],
        "end": run[-1]["end"],
        "text": text,
        "speaker_id": run[0].get("speaker_id"),
        "clip_candidate_id": None,
        "transcript_sha256": transcript.get("transcript_sha256") or compute_transcript_hash(transcript),
        "provenance": provenance,
    }


def _from_candidate(project_dir: Path, clip_id: str) -> dict[str, Any]:
    clips = read_json(project_dir / "clips.json")
    candidate = next((item for item in clips.get("candidates", []) if item.get("clip_id") == clip_id), None)
    if candidate is None:
        raise ValueError(f"Clip candidate not found: {clip_id}")
    speaker_id = (candidate.get("provenance") or {}).get("speaker_id")
    provenance = {"kind": "candidate", "clip_id": clip_id, "decision": candidate.get("decision")}
    return {
        "start": float(candidate["start"]),
        "end": float(candidate["end"]),
        "text": str(candidate["text"]),
        "speaker_id": speaker_id,
        "clip_candidate_id": clip_id,
        "transcript_sha256": candidate.get("transcript_sha256"),
        "provenance": provenance,
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _quote_key(source_sha256: str, start: float, end: float, text: str) -> str:
    return sha256_text(f"{source_sha256}|{float(start):.3f}|{float(end):.3f}|{sha256_text(text)}")


def _next_quote_id(quotes: list[dict[str, Any]], today: str) -> str:
    prefix = f"quote_{today}_"
    highest = 0
    for quote in quotes:
        quote_id = str(quote.get("quote_id", ""))
        if quote_id.startswith(prefix):
            try:
                highest = max(highest, int(quote_id[len(prefix) :]))
            except ValueError:
                continue
    return f"{prefix}{highest + 1:03d}"


def _save(project_dir: Path, doc: dict[str, Any]) -> None:
    doc["schema_version"] = QUOTE_LEDGER_SCHEMA_VERSION
    atomic_write_json(project_dir / "quote_ledger.json", doc)
