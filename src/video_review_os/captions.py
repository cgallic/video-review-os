from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import VideoReviewConfig
from .utils import atomic_write_json, atomic_write_text, ensure_dir, read_json, utc_now_iso


def write_project_captions(project_dir: Path, config: VideoReviewConfig) -> Path:
    clips = read_json(project_dir / "clips.json")
    include = set(config.captions.include_decisions)
    captions = []
    captions_dir = ensure_dir(project_dir / "captions")

    for candidate in clips.get("candidates", []):
        decision = str(candidate.get("decision", ""))
        if decision not in include:
            captions.append(
                {
                    "clip_id": candidate["clip_id"],
                    "decision": decision,
                    "status": "skipped",
                    "reason": "Decision is not configured for captions.",
                }
            )
            continue

        cues = build_caption_cues(candidate, **cue_options(config))
        srt_path = captions_dir / f"{candidate['clip_id']}.srt"
        vtt_path = captions_dir / f"{candidate['clip_id']}.vtt"
        atomic_write_text(srt_path, cues_to_srt(cues))
        atomic_write_text(vtt_path, cues_to_vtt(cues))
        captions.append(
            {
                "clip_id": candidate["clip_id"],
                "decision": decision,
                "status": "written",
                "srt_path": str(srt_path),
                "vtt_path": str(vtt_path),
                "cue_count": len(cues),
            }
        )

    artifact = {
        "schema_version": "video_review_os.captions.v1",
        "created_at": utc_now_iso(),
        "project_id": clips["project_id"],
        "source_sha256": clips["source_sha256"],
        "include_decisions": list(config.captions.include_decisions),
        "captions": captions,
    }
    out = project_dir / "captions.json"
    atomic_write_json(out, artifact)
    return out


#: Words that should start a new cue rather than trail the previous one. Breaking here
#: keeps a phrase intact, which is what actually makes a caption easy to read — the old
#: pure character-count split cheerfully cut "the / dance floor" in half.
_CLAUSE_STARTERS = frozenset(
    """and but or so because although though while when whenever if unless until after before
    since that which who whom whose what where why how then plus also however therefore""".split()
)
#: Punctuation that ends a thought. A cue that ends here reads as complete.
_HARD_STOPS = (".", "?", "!", "…")
_SOFT_STOPS = (",", ";", ":", "—", "–")


def build_caption_cues(
    candidate: dict[str, Any],
    *,
    max_chars: int = 42,
    max_seconds: float = 3.5,
    min_seconds: float = 1.0,
    max_lines: int = 2,
    max_chars_per_line: int = 21,
    max_reading_cps: float = 17.0,
    break_on_clauses: bool = True,
) -> list[dict[str, Any]]:
    clip_start = float(candidate.get("start", 0.0))
    clip_end = float(candidate.get("end", clip_start))
    words = _relative_words(candidate.get("words", []), clip_start, clip_end)
    if not words:
        text = str(candidate.get("text", "")).strip() or "Review this clip before posting."
        return [
            {
                "index": 1,
                "start": 0.0,
                "end": max(0.1, clip_end - clip_start),
                "text": _wrap_lines(text[:max_chars], max_lines, max_chars_per_line),
            }
        ]
    return _chunk_cues(
        words,
        max_chars,
        max_seconds,
        min_seconds=min_seconds,
        max_lines=max_lines,
        max_chars_per_line=max_chars_per_line,
        max_reading_cps=max_reading_cps,
        break_on_clauses=break_on_clauses,
        limit=max(0.1, clip_end - clip_start),
    )


def cue_options(config: VideoReviewConfig) -> dict[str, Any]:
    """Caption shaping knobs as kwargs, so both caption paths stay in step."""
    captions = config.captions
    return {
        "max_chars": captions.max_chars,
        "max_seconds": captions.max_seconds,
        "min_seconds": captions.min_seconds,
        "max_lines": captions.max_lines,
        "max_chars_per_line": captions.max_chars_per_line,
        "max_reading_cps": captions.max_reading_cps,
        "break_on_clauses": captions.break_on_clauses,
    }


def _chunk_cues(
    words: list[dict[str, Any]],
    max_chars: int,
    max_seconds: float,
    *,
    min_seconds: float = 1.0,
    max_lines: int = 2,
    max_chars_per_line: int = 21,
    max_reading_cps: float = 17.0,
    break_on_clauses: bool = True,
    limit: float | None = None,
) -> list[dict[str, Any]]:
    """Group words into cues that a person can actually read.

    Three constraints, in priority order:

    1. **Grammar** — end a cue at a sentence stop, and start one at a clause boundary,
       so a cue is a phrase rather than an arbitrary 42 characters.
    2. **Length** — a cue never exceeds ``max_chars`` overall or ``max_lines`` ×
       ``max_chars_per_line`` on screen.
    3. **Time** — a cue lives at least ``min_seconds`` (no strobing) and is held long
       enough to be read at ``max_reading_cps`` characters per second.

    Timing is stretched *after* grouping, never at the cost of overlapping the next cue
    or running past the clip: captions that drift out of sync are worse than short ones.
    """
    cues: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    ceiling = max(1, max_chars if max_lines <= 0 else min(max_chars, max_lines * max_chars_per_line))

    def overflows(text: str) -> bool:
        """Would this cue break the budget once it is actually wrapped?

        Checking raw length is not enough: 42 characters only fit two 21-character lines
        when the words happen to fall on the boundary. Ask the wrapper instead.
        """
        return len(text) > ceiling or not _fits(text, max_lines, max_chars_per_line)

    def flush() -> None:
        nonlocal current
        if not current:
            return
        cues.append(
            {
                "index": len(cues) + 1,
                "start": current[0]["start"],
                "end": max(current[-1]["end"], current[0]["start"] + 0.1),
                "text": _wrap_lines(" ".join(word["word"] for word in current).strip(), max_lines, max_chars_per_line),
            }
        )
        current = []

    for word in words:
        candidate_text = " ".join([*(item["word"] for item in current), word["word"]]).strip()
        cue_seconds = word["end"] - current[0]["start"] if current else 0.0
        too_long = overflows(candidate_text)
        too_slow = cue_seconds > max_seconds
        starts_clause = (
            break_on_clauses
            and bool(current)
            and _is_clause_start(word["word"])
            # Only break early if the cue already reads as a usable chunk; otherwise a
            # sentence of short conjunctions would shatter into one-word flashes.
            and len(" ".join(item["word"] for item in current)) >= ceiling // 2
        )
        if current and (too_long or too_slow or starts_clause):
            flush()
        current.append(word)
        if break_on_clauses and _ends_sentence(word["word"]):
            flush()
    flush()
    return _apply_reading_time(cues, min_seconds, max_reading_cps, limit)


def _apply_reading_time(
    cues: list[dict[str, Any]],
    min_seconds: float,
    max_reading_cps: float,
    limit: float | None,
) -> list[dict[str, Any]]:
    """Hold each cue long enough to read, borrowing only from the gap that follows."""
    if not cues:
        return cues
    for index, cue in enumerate(cues):
        text = str(cue["text"]).replace("\n", " ")
        needed = float(min_seconds)
        if max_reading_cps > 0:
            needed = max(needed, len(text) / max_reading_cps)
        target = float(cue["start"]) + needed
        # Never overlap the next cue; never run past the clip.
        room = float(cues[index + 1]["start"]) if index + 1 < len(cues) else (limit if limit is not None else target)
        cue["start"] = round(float(cue["start"]), 3)
        cue["end"] = round(max(float(cue["end"]), min(target, room)), 3)
    return cues


def _is_clause_start(word: str) -> bool:
    return word.strip().strip("\"'“”‘’").lower().strip(".,;:!?") in _CLAUSE_STARTERS


def _ends_sentence(word: str) -> bool:
    return word.strip().endswith(_HARD_STOPS)


def _wrap_lines(text: str, max_lines: int, max_chars_per_line: int) -> str:
    """Balance a cue across at most ``max_lines`` lines.

    Two short lines read faster than one long one, and a line that ends on a comma reads
    faster still. Returns the text unchanged when it already fits on one line.
    """
    text = " ".join(text.split())
    if max_lines <= 1 or max_chars_per_line <= 0 or len(text) <= max_chars_per_line:
        return text

    words = text.split(" ")
    if max_lines == 2:
        split = _best_two_line_split(words, max_chars_per_line)
        if split is not None:
            return "\n".join(split)
    return "\n".join(_greedy_lines(words, max_lines, max_chars_per_line))


def _best_two_line_split(words: list[str], max_chars_per_line: int) -> list[str] | None:
    """Pick the break that reads best: inside the line budget, at punctuation if possible,
    and otherwise as balanced as the words allow. ``None`` when nothing fits."""
    best: tuple[int, int] | None = None
    best_at = 0
    for index in range(1, len(words)):
        first = " ".join(words[:index])
        second = " ".join(words[index:])
        if len(first) > max_chars_per_line or len(second) > max_chars_per_line:
            continue
        # Lower is better: a clean punctuation break wins outright, then balance.
        score = (0 if _ends_clause(first) else 1, abs(len(first) - len(second)))
        if best is None or score < best:
            best, best_at = score, index
    if best is None:
        return None
    return [" ".join(words[:best_at]), " ".join(words[best_at:])]


def _fits(text: str, max_lines: int, max_chars_per_line: int) -> bool:
    """True when ``text`` wraps into ``max_lines`` without any line running over.

    A single word longer than the line limit is unfixable by wrapping, so it does not
    count as a failure — splitting words mid-syllable would be worse than a long line.
    """
    if max_lines <= 1 or max_chars_per_line <= 0:
        return True
    lines = _greedy_lines(text.split(" "), max_lines + 1, max_chars_per_line)
    if len(lines) > max_lines:
        return False
    return all(len(line) <= max_chars_per_line or " " not in line for line in lines)


def _greedy_lines(words: list[str], max_lines: int, max_chars_per_line: int) -> list[str]:
    """Fill lines left to right. The final line absorbs any overflow — a cue longer than
    ``max_lines × max_chars_per_line`` cannot be wrapped without dropping words, and
    dropping a viewer's words is never the right trade."""
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars_per_line and len(lines) < max_lines - 1:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _ends_clause(text: str) -> bool:
    return text.strip().endswith(_SOFT_STOPS + _HARD_STOPS)


def build_assembly_captions(project_dir: Path, config: VideoReviewConfig) -> Path:
    """Caption the *final assembled timeline*, not just the source clips.

    For each assembly we walk the EDL in order, re-base each source segment's words to
    its position on the output timeline, and write both a full-timeline SRT/VTT sidecar
    and per-segment SRTs (segment-local) that the renderer burns into each source cut.
    Card segments advance the clock but carry no cues (the card shows its own text).
    Deterministic: missing word timings fall back to the clip text as a single cue.
    """
    clips = read_json(project_dir / "clips.json")
    assemblies = read_json(project_dir / "assemblies.json")
    words_by_clip = {c["clip_id"]: c.get("words", []) for c in clips.get("candidates", [])}
    text_by_clip = {c["clip_id"]: str(c.get("text", "")) for c in clips.get("candidates", [])}
    options = cue_options(config)
    max_chars = options["max_chars"]
    captions_dir = ensure_dir(project_dir / "captions" / "assemblies")

    records = []
    for assembly in assemblies.get("assemblies", []):
        assembly_id = assembly["assembly_id"]
        seg_dir = ensure_dir(captions_dir / assembly_id)
        out_offset = 0.0
        full_cues: list[dict[str, Any]] = []
        segment_captions = []
        for idx, segment in enumerate(assembly.get("segments", []), start=1):
            if segment.get("kind") == "source":
                seg_start = float(segment["start"])
                seg_end = float(segment["end"])
                words = _relative_words(words_by_clip.get(segment.get("from_clip_id"), []), seg_start, seg_end)
                if words:
                    local = _chunk_cues(
                        words,
                        max_chars,
                        options["max_seconds"],
                        min_seconds=options["min_seconds"],
                        max_lines=options["max_lines"],
                        max_chars_per_line=options["max_chars_per_line"],
                        max_reading_cps=options["max_reading_cps"],
                        break_on_clauses=options["break_on_clauses"],
                        limit=max(0.1, seg_end - seg_start),
                    )
                else:
                    text = text_by_clip.get(segment.get("from_clip_id"), "").strip() or "Review this clip before posting."
                    local = [
                        {
                            "index": 1,
                            "start": 0.0,
                            "end": max(0.1, seg_end - seg_start),
                            "text": _wrap_lines(
                                text[:max_chars], options["max_lines"], options["max_chars_per_line"]
                            ),
                        }
                    ]
                srt_path = seg_dir / f"seg-{idx:03d}.srt"
                atomic_write_text(srt_path, cues_to_srt(local))
                segment_captions.append(
                    {"segment_index": idx, "srt_path": str(srt_path), "cue_count": len(local)}
                )
                for cue in local:
                    full_cues.append(
                        {
                            "index": len(full_cues) + 1,
                            "start": round(cue["start"] + out_offset, 3),
                            "end": round(cue["end"] + out_offset, 3),
                            "text": cue["text"],
                        }
                    )
                out_offset += max(0.0, seg_end - seg_start)
            else:
                out_offset += float(segment.get("duration", 0.0))

        full_srt = captions_dir / f"{assembly_id}.srt"
        full_vtt = captions_dir / f"{assembly_id}.vtt"
        atomic_write_text(full_srt, cues_to_srt(full_cues))
        atomic_write_text(full_vtt, cues_to_vtt(full_cues))
        records.append(
            {
                "assembly_id": assembly_id,
                "status": "written",
                "srt_path": str(full_srt),
                "vtt_path": str(full_vtt),
                "cue_count": len(full_cues),
                "segment_captions": segment_captions,
            }
        )

    artifact = {
        "schema_version": "video_review_os.assembly_captions.v1",
        "created_at": utc_now_iso(),
        "project_id": clips["project_id"],
        "source_sha256": clips["source_sha256"],
        "captions": records,
    }
    out = project_dir / "assembly_captions.json"
    atomic_write_json(out, artifact)
    return out


def cues_to_srt(cues: list[dict[str, Any]]) -> str:
    blocks = []
    for cue in cues:
        blocks.append(
            "\n".join(
                [
                    str(cue["index"]),
                    f"{_srt_time(float(cue['start']))} --> {_srt_time(float(cue['end']))}",
                    str(cue["text"]),
                ]
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def cues_to_vtt(cues: list[dict[str, Any]]) -> str:
    blocks = ["WEBVTT"]
    for cue in cues:
        blocks.append(
            "\n".join(
                [
                    f"{_vtt_time(float(cue['start']))} --> {_vtt_time(float(cue['end']))}",
                    str(cue["text"]),
                ]
            )
        )
    return "\n\n".join(blocks) + "\n"


def _relative_words(raw_words: Any, clip_start: float, clip_end: float) -> list[dict[str, Any]]:
    words = []
    for item in raw_words or []:
        word = str(item.get("word", "")).strip()
        if not word:
            continue
        try:
            start = round(max(0.0, float(item["start"]) - clip_start), 3)
            end = round(min(max(0.0, clip_end - clip_start), float(item["end"]) - clip_start), 3)
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            words.append({"word": word, "start": start, "end": end})
    return sorted(words, key=lambda item: item["start"])


def _srt_time(seconds: float) -> str:
    hours, remainder = divmod(max(0.0, seconds), 3600)
    minutes, remainder = divmod(remainder, 60)
    whole = int(remainder)
    millis = int(round((remainder - whole) * 1000))
    if millis == 1000:
        whole += 1
        millis = 0
    return f"{int(hours):02d}:{int(minutes):02d}:{whole:02d},{millis:03d}"


def _vtt_time(seconds: float) -> str:
    return _srt_time(seconds).replace(",", ".")
