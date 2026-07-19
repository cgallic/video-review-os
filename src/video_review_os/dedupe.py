"""Dedupe and best-quote retrieval (issue #13).

Once speech search (#8) and the quote ledger (#9) exist, the archive
accumulates repeated or overlapping moments — the same objection answer
found via three different queries, the same testimonial line quoted from two
different renders. This module groups near-duplicate quotes and keeps the
strongest one active, marking the rest ``superseded`` (never deleted) via the
existing quote status lifecycle (issue #9) — nothing is silently lost, and a
person can always see what a quote was superseded by.

Quotes a human has already curated (``approved``/``used``) are never
auto-superseded — dedupe only ever retires ``candidate`` quotes in favor of a
stronger one (candidate or already-curated). A group made up entirely of
curated quotes is left untouched.

``best-quote`` composes library search (#8) with this module's dedupe pass to
answer "what's the best moment we have for X?" across the whole library — a
read-only ranked retrieval, not a mutation of the quote ledger.
"""

from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from .config import VideoReviewConfig
from .library import discover_projects, library_search
from .quote import load_quote_ledger, set_quote_status
from .utils import read_json

TEXT_SIMILARITY_THRESHOLD = 0.85
OVERLAP_RATIO_THRESHOLD = 0.5
ACTIVE_STATUSES = ("candidate", "approved", "used")
PROTECTED_STATUSES = ("approved", "used")
DEDUPE_DIMENSIONS = ("transcript", "range", "both")

ScoreLookup = Callable[[dict[str, Any]], float]


def _normalized(text: str) -> str:
    return " ".join(str(text).lower().split())


def _text_similar(a: str, b: str) -> float:
    return SequenceMatcher(None, _normalized(a), _normalized(b)).ratio()


def _overlap_ratio(a: dict[str, Any], b: dict[str, Any]) -> float:
    lo = max(float(a["start"]), float(b["start"]))
    hi = min(float(a["end"]), float(b["end"]))
    overlap = max(0.0, hi - lo)
    if overlap <= 0.0:
        return 0.0
    shorter = min(float(a["end"]) - float(a["start"]), float(b["end"]) - float(b["start"])) or 1e-9
    return overlap / shorter


def _are_duplicates(a: dict[str, Any], b: dict[str, Any], by: str = "both") -> str | None:
    """Dedupe reason if ``a``/``b`` are duplicates under dimension ``by``, else None."""
    same_source = bool(a.get("source_sha256")) and a.get("source_sha256") == b.get("source_sha256")
    if by in ("range", "both") and same_source and _overlap_ratio(a, b) >= OVERLAP_RATIO_THRESHOLD:
        return "overlapping_range"
    if by in ("transcript", "both") and _text_similar(a.get("text", ""), b.get("text", "")) >= TEXT_SIMILARITY_THRESHOLD:
        return "near_identical_text"
    return None


def _group_duplicates(items: list[Any], is_dup: Callable[[Any, Any], bool]) -> list[list[int]]:
    """Union-find grouping over ``items`` by index."""
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[rx] = ry

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if is_dup(items[i], items[j]):
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _quality_key(quote: dict[str, Any], score_lookup: ScoreLookup | None) -> tuple[int, float, float]:
    status_rank = 2 if quote.get("status") in PROTECTED_STATUSES else 1
    score = score_lookup(quote) if score_lookup else 0.0
    duration = float(quote.get("end", 0.0)) - float(quote.get("start", 0.0))
    return (status_rank, score, duration)


def find_duplicate_groups(
    quotes: list[dict[str, Any]],
    by: str = "both",
    score_lookup: ScoreLookup | None = None,
) -> list[dict[str, Any]]:
    """Group near-duplicate quotes (only among ``ACTIVE_STATUSES``) and pick the
    strongest member of each group to keep. A group is omitted from the result when
    every member is curated (``approved``/``used``) — those are never auto-changed."""
    active = [quote for quote in quotes if quote.get("status") in ACTIVE_STATUSES]
    index_groups = _group_duplicates(active, lambda a, b: _are_duplicates(a, b, by=by) is not None)

    result = []
    for indices in index_groups:
        if len(indices) < 2:
            continue
        members = [active[i] for i in indices]
        ranked = sorted(members, key=lambda quote: _quality_key(quote, score_lookup), reverse=True)
        keep, rest = ranked[0], ranked[1:]
        supersede = [quote for quote in rest if quote.get("status") not in PROTECTED_STATUSES]
        protected = [quote for quote in rest if quote.get("status") in PROTECTED_STATUSES]
        if not supersede:
            continue
        result.append({"keep": keep, "supersede": supersede, "protected": protected})
    return result


def _local_score_lookup(project_dir: Path) -> ScoreLookup:
    clips_path = project_dir / "clips.json"
    candidates: dict[str, Any] = {}
    if clips_path.exists():
        candidates = {item["clip_id"]: item for item in read_json(clips_path).get("candidates", [])}

    def lookup(quote: dict[str, Any]) -> float:
        candidate = candidates.get(quote.get("clip_candidate_id"))
        if not candidate:
            return 0.0
        scores = [entry.get("score", 0.0) for entry in (candidate.get("profile_scores") or {}).values()]
        return max(scores) if scores else 0.0

    return lookup


def dedupe_project(project_dir: Path, by: str = "both", apply: bool = True) -> dict[str, Any]:
    """Dedupe one project's quote ledger. Returns a report of what was (or, with
    ``apply=False``, would be) marked superseded. Uses each candidate's best
    profile score (issue #10) to rank duplicates when scoring has run."""
    quotes = load_quote_ledger(project_dir).get("quotes", [])
    groups = find_duplicate_groups(quotes, by=by, score_lookup=_local_score_lookup(project_dir))

    report: dict[str, Any] = {"groups": [], "superseded_count": 0}
    for group in groups:
        keep = group["keep"]
        superseded_ids = [quote["quote_id"] for quote in group["supersede"]]
        if apply:
            for quote_id in superseded_ids:
                set_quote_status(
                    project_dir,
                    quote_id,
                    "superseded",
                    note=f"dedupe: near-duplicate ({by})",
                    superseded_by=keep["quote_id"],
                )
        report["groups"].append({"keep": keep["quote_id"], "superseded": superseded_ids})
        report["superseded_count"] += len(superseded_ids)
    return report


def dedupe_library(config: VideoReviewConfig, by: str = "both", apply: bool = True) -> dict[str, Any]:
    """Dedupe quotes across every project's ledger. Pointers use ``project_id::quote_id``
    since a duplicate's stronger version may live in a different project."""
    project_dir_by_id: dict[str, Path] = {}
    all_quotes: list[dict[str, Any]] = []
    for project_dir in discover_projects(config.paths.projects_dir):
        quotes = load_quote_ledger(project_dir).get("quotes", [])
        if not quotes:
            continue
        project_id = quotes[0].get("source_project")
        if not project_id:
            continue
        project_dir_by_id[project_id] = project_dir
        all_quotes.extend(quotes)

    lookup_cache: dict[str, ScoreLookup] = {}

    def score_lookup(quote: dict[str, Any]) -> float:
        project_id = quote.get("source_project")
        if project_id not in lookup_cache:
            project_dir = project_dir_by_id.get(project_id)
            lookup_cache[project_id] = _local_score_lookup(project_dir) if project_dir else (lambda _q: 0.0)
        return lookup_cache[project_id](quote)

    groups = find_duplicate_groups(all_quotes, by=by, score_lookup=score_lookup)

    report: dict[str, Any] = {"groups": [], "superseded_count": 0}
    for group in groups:
        keep = group["keep"]
        keep_ref = f"{keep['source_project']}::{keep['quote_id']}"
        superseded_refs = []
        for quote in group["supersede"]:
            quote_ref = f"{quote['source_project']}::{quote['quote_id']}"
            superseded_refs.append(quote_ref)
            if apply:
                set_quote_status(
                    project_dir_by_id[quote["source_project"]],
                    quote["quote_id"],
                    "superseded",
                    note=f"dedupe: near-duplicate ({by}, library-wide)",
                    superseded_by=keep_ref,
                )
        report["groups"].append({"keep": keep_ref, "superseded": superseded_refs})
        report["superseded_count"] += len(superseded_refs)
    return report


# ---------------------------------------------------------------------------
# best-quote: read-only ranked retrieval over library search results
# ---------------------------------------------------------------------------


def _match_rank_key(match: dict[str, Any]) -> tuple[float, float]:
    confidence = match.get("confidence")
    confidence = 0.5 if confidence is None else float(confidence)  # neutral default (e.g. segment-level fallback)
    word_count = len(str(match.get("text", "")).split())
    length_bonus = min(word_count / 8.0, 1.0)  # favor a substantial phrase; very short hits rank lower
    return (round(confidence, 3), round(length_bonus, 3))


def _dedupe_search_matches(matches: list[dict[str, Any]], by: str = "both") -> list[dict[str, Any]]:
    index_groups = _group_duplicates(matches, lambda a, b: _are_duplicates(a, b, by=by) is not None)
    best = [max((matches[i] for i in indices), key=_match_rank_key) for indices in index_groups]
    return best


def best_quotes(config: VideoReviewConfig, query: str, limit: int = 10, by: str = "both") -> list[dict[str, Any]]:
    """Search the whole library, dedupe overlapping/near-identical hits, and return the
    top ``limit`` (clamped to 1-10) source-backed moments, best first. Read-only."""
    matches = library_search(config, query)
    deduped = _dedupe_search_matches(matches, by=by)
    ranked = sorted(deduped, key=_match_rank_key, reverse=True)
    limit = max(1, min(int(limit), 10))
    return ranked[:limit]
