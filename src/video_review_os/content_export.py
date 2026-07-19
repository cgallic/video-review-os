"""Evidence-backed content exports for Brain, Kai, and manual workflows (issue #12).

``video-review-os`` should feed downstream content systems without becoming an
auto-publisher. These commands package *already-curated* clips and quotes —
approved/used quotes from the ledger (#9), and separately-approved candidates
not yet turned into a quote — as local, source-backed content assets: quote
banks, hooks, an ad creative brief, and Brain/Kai handoff bundles.

Every exported item carries its source project, filename, hash, timestamp
range, transcript text, a stable ref, and intent/tags/profile score when
available (#10, #11) — so a downstream reader never has to re-scrub video to
trust a claim. Rejected clips and non-exportable quotes never appear (mirrors
the same reject-is-terminal rule as every other artifact in this repo).

Local-file only: nothing here sends, publishes, or calls out anywhere.
Exports are also deterministic — no wall-clock values in the body, same
invariant ``export.py`` already holds for NLE interchange — so re-running an
export with unchanged inputs reproduces byte-identical output.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .approval import approval_status, load_approvals
from .intent import classify_intent
from .quote import is_export_eligible
from .utils import atomic_write_json, atomic_write_text, read_json

CONTENT_EXPORT_SCHEMA_VERSION = "video_review_os.content_export.v1"
EXPORT_FORMATS = ("markdown", "json")
AD_BRIEF_SECTIONS = (
    "hook",
    "problem_statement",
    "objection",
    "testimonial",
    "before_after",
    "pricing",
    "authority",
    "emotional_peak",
    "cta",
)
AD_BRIEF_MAX_PER_SECTION = 3

SUGGESTED_USE_BY_INTENT: dict[str, str] = {
    "hook": "TikTok opener, landing page proof block",
    "testimonial": "Testimonial reel, case study proof",
    "objection": "Objection-handling ad, sales page FAQ",
    "cta": "Ad closer, landing page CTA block",
    "pricing": "Pricing page proof, sales deck",
    "authority": "About page, sales deck credibility slide",
    "emotional_peak": "Social hook, brand story reel",
    "before_after": "Before/after proof block",
    "problem_statement": "Ad opener, landing page pain-point section",
    "demo_moment": "Product demo reel",
}


def _evidence_item(
    *,
    ref: str,
    kind: str,
    project_id: str,
    filename: str | None,
    source_sha256: str,
    start: float,
    end: float,
    text: str,
    intent: str | None,
    intent_confidence: float | None,
    tags: list[str] | None,
    profile_scores: dict[str, Any] | None,
    status: str | None,
    clip_candidate_id: str | None,
    quote_id: str | None,
) -> dict[str, Any]:
    return {
        "ref": ref,
        "kind": kind,
        "source_project": project_id,
        "source_filename": filename,
        "source_sha256": source_sha256,
        "start": round(float(start), 3),
        "end": round(float(end), 3),
        "text": text,
        "intent": intent,
        "intent_confidence": intent_confidence,
        "tags": list(tags or []),
        "profile_scores": profile_scores,
        "status": status,
        "clip_candidate_id": clip_candidate_id,
        "quote_id": quote_id,
    }


def _resolve_intent(candidate: dict[str, Any] | None, text: str) -> tuple[str | None, float | None]:
    """Prefer a candidate's already-scored intent (issue #10); a quote created
    straight from a search hit or a manual range never went through `score`, so
    fall back to classifying its own text on the fly — same deterministic
    heuristic, just applied lazily instead of persisted."""
    if candidate and candidate.get("intent"):
        return candidate.get("intent"), candidate.get("intent_confidence")
    fallback = classify_intent({"text": text})
    return fallback["intent"], fallback["intent_confidence"]


def project_evidence(project_dir: Path) -> list[dict[str, Any]]:
    """Every approved/used quote, plus every separately-approved candidate not
    already represented by one of those quotes. Reject candidates and
    non-exportable (candidate/rejected/superseded) quotes are never included."""
    source = read_json(project_dir / "source.json")
    project_id = source["project_id"]
    filename = source.get("source", {}).get("filename")
    source_sha256 = source["source"]["sha256"]

    candidates_by_id: dict[str, Any] = {}
    clips_path = project_dir / "clips.json"
    if clips_path.exists():
        candidates_by_id = {item["clip_id"]: item for item in read_json(clips_path).get("candidates", [])}

    items: list[dict[str, Any]] = []
    covered_candidate_ids: set[str] = set()

    quotes_path = project_dir / "quote_ledger.json"
    if quotes_path.exists():
        for quote in read_json(quotes_path).get("quotes", []):
            if not is_export_eligible(quote):
                continue
            clip_id = quote.get("clip_candidate_id")
            candidate = candidates_by_id.get(clip_id) if clip_id else None
            if candidate is not None:
                covered_candidate_ids.add(clip_id)
            intent, intent_confidence = _resolve_intent(candidate, quote["text"])
            items.append(
                _evidence_item(
                    ref=f"quote:{quote['quote_id']}",
                    kind="quote",
                    project_id=project_id,
                    filename=filename,
                    source_sha256=source_sha256,
                    start=quote["start"],
                    end=quote["end"],
                    text=quote["text"],
                    intent=intent,
                    intent_confidence=intent_confidence,
                    tags=quote.get("tags", []),
                    profile_scores=(candidate or {}).get("profile_scores"),
                    status=quote.get("status"),
                    clip_candidate_id=clip_id,
                    quote_id=quote["quote_id"],
                )
            )

    approvals = load_approvals(project_dir)
    for clip_id, candidate in candidates_by_id.items():
        if clip_id in covered_candidate_ids:
            continue
        if str(candidate.get("decision", "")).lower() == "reject":
            continue
        if approval_status(candidate, approvals) != "approved":
            continue
        intent, intent_confidence = _resolve_intent(candidate, candidate["text"])
        items.append(
            _evidence_item(
                ref=f"candidate:{clip_id}",
                kind="candidate",
                project_id=project_id,
                filename=filename,
                source_sha256=source_sha256,
                start=candidate["start"],
                end=candidate["end"],
                text=candidate["text"],
                intent=intent,
                intent_confidence=intent_confidence,
                tags=[],
                profile_scores=candidate.get("profile_scores"),
                status="approved",
                clip_candidate_id=clip_id,
                quote_id=None,
            )
        )

    items.sort(key=lambda item: (item["start"], item["ref"]))
    return items


def _mm_ss(seconds: float) -> str:
    total = max(0, int(round(float(seconds))))
    return f"{total // 60:02d}:{total % 60:02d}"


def _suggested_use(item: dict[str, Any]) -> str:
    return SUGGESTED_USE_BY_INTENT.get(item.get("intent"), "General social/content proof")


def _markdown_item(item: dict[str, Any], heading: str) -> str:
    lines = [
        f"## {heading}",
        "",
        f"“{item['text']}”",
        "",
        f"Source: {item.get('source_filename') or item.get('source_project')}",
        f"Time: {_mm_ss(item['start'])}-{_mm_ss(item['end'])}",
        f"Suggested use: {_suggested_use(item)}",
        f"Ref: {item['ref']}",
    ]
    if item.get("tags"):
        lines.append(f"Tags: {', '.join(item['tags'])}")
    return "\n".join(lines)


def _write_json_export(path: Path, project_id: str, source_sha256: str, kind: str, items: list[dict[str, Any]]) -> Path:
    artifact = {
        "schema_version": CONTENT_EXPORT_SCHEMA_VERSION,
        "export_kind": kind,
        "project_id": project_id,
        "source_sha256": source_sha256,
        "export_only": True,
        "items": items,
    }
    atomic_write_json(path, artifact)
    return path


def _write_markdown_export(path: Path, title: str, project_id: str, items: list[dict[str, Any]], default_heading: str) -> Path:
    lines = [f"# {title} — {project_id}", ""]
    if not items:
        lines.append("_No approved, evidence-backed items are available yet._")
    for item in items:
        heading = str(item.get("intent") or default_heading).replace("_", " ").title()
        lines.append(_markdown_item(item, heading))
        lines.append("")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
    return path


def _export(project_dir: Path, kind: str, items: list[dict[str, Any]], fmt: str, title: str) -> Path:
    fmt = str(fmt).lower()
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"Unknown export format: {fmt!r}; expected one of {', '.join(EXPORT_FORMATS)}.")
    source = read_json(project_dir / "source.json")
    out_dir = project_dir / "exports" / "content"
    if fmt == "json":
        return _write_json_export(out_dir / f"{kind}.json", source["project_id"], source["source"]["sha256"], kind, items)
    return _write_markdown_export(out_dir / f"{kind}.md", title, source["project_id"], items, title.rstrip("s"))


def export_quotes(project_dir: Path, fmt: str = "markdown") -> Path:
    """Every approved/used quote in the ledger — the exportable proof bank."""
    quotes_path = project_dir / "quote_ledger.json"
    eligible_ids = set()
    if quotes_path.exists():
        eligible_ids = {q["quote_id"] for q in read_json(quotes_path).get("quotes", []) if is_export_eligible(q)}
    items = [item for item in project_evidence(project_dir) if item.get("quote_id") in eligible_ids]
    return _export(project_dir, "quotes", items, fmt, title="Quotes")


def export_hooks(project_dir: Path, fmt: str = "markdown") -> Path:
    """Evidence items classified (or tagged) as a hook."""
    items = [
        item
        for item in project_evidence(project_dir)
        if item.get("intent") == "hook" or {"hook", "ad-hook"} & set(item.get("tags") or [])
    ]
    return _export(project_dir, "hooks", items, fmt, title="Hooks")


def export_ad_brief(project_dir: Path) -> Path:
    """A single creative brief grouped by intent (hook, objection, testimonial, ...),
    capped per section so it stays a brief and not a dump. Always markdown."""
    source = read_json(project_dir / "source.json")
    by_intent: dict[str, list[dict[str, Any]]] = {}
    for item in project_evidence(project_dir):
        by_intent.setdefault(item.get("intent") or "uncategorized", []).append(item)

    lines = [f"# Ad Brief — {source['project_id']}", ""]
    wrote_section = False
    for intent in AD_BRIEF_SECTIONS:
        group = by_intent.get(intent)
        if not group:
            continue
        wrote_section = True
        heading = intent.replace("_", " ").title()
        for item in group[:AD_BRIEF_MAX_PER_SECTION]:
            lines.append(_markdown_item(item, heading))
            lines.append("")
    if not wrote_section:
        lines.append("_No approved, evidence-backed items are available yet._")
        lines.append("")

    out = project_dir / "exports" / "content" / "ad_brief.md"
    atomic_write_text(out, "\n".join(lines).rstrip() + "\n")
    return out


def export_brain(project_dir: Path) -> Path:
    """Full evidence pool as a machine-readable bundle for Brain. Always JSON."""
    source = read_json(project_dir / "source.json")
    items = project_evidence(project_dir)
    out = project_dir / "exports" / "content" / "brain.json"
    return _write_json_export(out, source["project_id"], source["source"]["sha256"], "brain_handoff", items)


def export_kai_brief(project_dir: Path) -> Path:
    """Full evidence pool as a human-readable brief for Kai CMO workflows, in
    chronological order (unlike the grouped/capped ad brief). Always markdown."""
    source = read_json(project_dir / "source.json")
    items = project_evidence(project_dir)
    lines = [f"# Kai Content Brief — {source['project_id']}", "", f"{len(items)} evidence-backed item(s) available.", ""]
    out = project_dir / "exports" / "content" / "kai_brief.md"
    return _write_markdown_export_with_intro(out, lines, items)


def _write_markdown_export_with_intro(path: Path, intro_lines: list[str], items: list[dict[str, Any]]) -> Path:
    lines = list(intro_lines)
    if not items:
        lines.append("_No approved, evidence-backed items are available yet._")
    for item in items:
        heading = str(item.get("intent") or "moment").replace("_", " ").title()
        lines.append(_markdown_item(item, heading))
        lines.append("")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
    return path
