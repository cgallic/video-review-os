"""Clip intent taxonomy and platform score profiles (issue #10).

The quality gate (``quality_gate.py``) answers "is this candidate usable at
all?" and stays the sole render-eligibility gate — nothing here changes a
candidate's ``decision``. This module answers a different, additive
question: *what kind* of useful moment is this, and how well does it fit a
specific platform or use case (TikTok hook, testimonial, ad hook, case
study)? Intent and profile scores are stored alongside ``quality_gate`` on
each candidate, layered on top of it, never overwriting it.

Both the taxonomy and the scoring are deterministic keyword/metric heuristics
— the same "inspect and refine" contract as the tagger and storyboard
fallback providers, not a claim of ground truth.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .utils import atomic_write_json, clamp, read_json

INTENTS = (
    "hook",
    "objection",
    "testimonial",
    "demo_moment",
    "problem_statement",
    "before_after",
    "pricing",
    "authority",
    "emotional_peak",
    "cta",
    "filler",
)

PROFILES = ("tiktok", "testimonial", "ad-hook", "case-study")

# Each keyword votes for one intent; the intent with the most matched keywords
# wins, ties broken by INTENTS declaration order.
INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "objection": (
        "but",
        "worried",
        "concern",
        "too expensive",
        "what about",
        "isn't it",
        "doesn't it",
        "however",
        "skeptical",
    ),
    "testimonial": (
        "changed",
        "since we started",
        "best decision",
        "love",
        "recommend",
        "game changer",
        "honestly",
        "worked with",
    ),
    "demo_moment": ("watch this", "here's how", "let me show", "click", "see how", "so what happens", "watch what"),
    "problem_statement": (
        "problem",
        "frustrated",
        "struggle",
        "used to",
        "before we",
        "biggest issue",
        "pain point",
        "kept losing",
    ),
    "before_after": ("before", "after", "used to be", "now we", "went from", "then vs", "used to take"),
    "pricing": ("price", "pricing", "cost", "$", "per month", "per year", "plan", "budget"),
    "authority": (
        "years of experience",
        "founder",
        "ceo",
        "built this",
        "we've helped",
        "certified",
        "award",
        "featured in",
    ),
    "emotional_peak": ("cried", "amazing", "incredible", "unbelievable", "shocked", "blown away", "life changing"),
    "cta": ("book a call", "sign up", "link in bio", "get started", "try it", "download", "visit", "dm me"),
    "hook": ("if you", "here's why", "nobody tells you", "the truth about", "stop doing", "you need to know"),
}

EMOTION_WORDS = (
    "amazing",
    "incredible",
    "love",
    "hate",
    "cried",
    "shocked",
    "unbelievable",
    "honestly",
    "blown away",
    "life changing",
    "terrified",
    "thrilled",
)
PROOF_WORDS = (
    "results",
    "increased",
    "reduced",
    "roi",
    "case study",
    "data",
    "proof",
    "before and after",
    "customers",
    "clients",
    "revenue",
    "conversion",
)
CTA_WORDS = ("book a call", "sign up", "link in bio", "get started", "try it", "download", "visit", "dm me", "learn more")

# Weights per profile over 0..1 component scores. Weights don't need to sum to
# 1.0 — the weighted total is normalized by the sum of weights actually used.
PROFILE_WEIGHTS: dict[str, dict[str, float]] = {
    "tiktok": {
        "speed_to_hook": 0.28,
        "clarity_without_context": 0.14,
        "emotionality": 0.18,
        "proof_value": 0.06,
        "cta_presence": 0.06,
        "novelty": 0.14,
        "awkward_pauses": 0.08,
        "visual_quality": 0.06,
    },
    "testimonial": {
        "speed_to_hook": 0.05,
        "clarity_without_context": 0.20,
        "emotionality": 0.20,
        "proof_value": 0.30,
        "cta_presence": 0.05,
        "novelty": 0.05,
        "awkward_pauses": 0.10,
        "visual_quality": 0.05,
    },
    "ad-hook": {
        "speed_to_hook": 0.32,
        "clarity_without_context": 0.13,
        "emotionality": 0.15,
        "proof_value": 0.10,
        "cta_presence": 0.15,
        "novelty": 0.05,
        "awkward_pauses": 0.05,
        "visual_quality": 0.05,
    },
    "case-study": {
        "speed_to_hook": 0.05,
        "clarity_without_context": 0.15,
        "emotionality": 0.05,
        "proof_value": 0.40,
        "cta_presence": 0.05,
        "novelty": 0.05,
        "awkward_pauses": 0.10,
        "visual_quality": 0.15,
    },
}


def classify_intent(candidate: dict[str, Any]) -> dict[str, Any]:
    """Deterministic first-pass intent classification. Meant to be inspected and
    corrected, not treated as ground truth — same contract as the tagger."""
    text = str(candidate.get("text", "")).strip()
    if not text:
        return {"intent": "filler", "intent_confidence": 0.0, "intent_reason": "No transcript text is available for this range."}

    lower = text.lower()
    matched: dict[str, list[str]] = {}
    for intent in INTENTS:
        hits = [keyword for keyword in INTENT_KEYWORDS.get(intent, ()) if keyword in lower]
        if hits:
            matched[intent] = hits

    if not matched:
        word_count = len(lower.split())
        if word_count < 6:
            return {
                "intent": "filler",
                "intent_confidence": 0.35,
                "intent_reason": f"Only {word_count} word(s); too short/low-signal to classify confidently.",
            }
        return {
            "intent": "hook",
            "intent_confidence": 0.2,
            "intent_reason": "No taxonomy keyword matched; defaulted to hook for a person to review.",
        }

    best = max(matched, key=lambda intent: (len(matched[intent]), -INTENTS.index(intent)))
    confidence = round(clamp(0.45 + 0.15 * len(matched[best]), 0.0, 0.95), 2)
    cues = ", ".join(f"'{keyword}'" for keyword in matched[best][:3])
    return {"intent": best, "intent_confidence": confidence, "intent_reason": f"Matched {best} cues: {cues}."}


def score_candidate(candidate: dict[str, Any], profile: str, tags: dict[str, Any] | None = None) -> dict[str, Any]:
    """Score one candidate against a platform/use-case profile. Additive: reads
    ``quality_gate`` but never mutates it or the candidate's ``decision``."""
    if profile not in PROFILE_WEIGHTS:
        raise ValueError(f"Unknown score profile: {profile!r}; expected one of {', '.join(PROFILES)}.")

    gate = candidate.get("quality_gate") or {}
    text_lower = str(candidate.get("text", "")).lower()
    tokens = re.findall(r"[a-z0-9']+", text_lower)

    components = {
        "speed_to_hook": _score_speed_to_hook(gate),
        "clarity_without_context": _score_clarity_without_context(gate),
        "emotionality": _keyword_ratio(text_lower, EMOTION_WORDS),
        "proof_value": _score_proof_value(text_lower),
        "cta_presence": _keyword_ratio(text_lower, CTA_WORDS),
        "novelty": _score_novelty(tokens),
        "awkward_pauses": _score_awkward_pauses(gate),
        "visual_quality": _score_visual_quality(tags),
    }
    weights = PROFILE_WEIGHTS[profile]
    total_weight = sum(weights.values()) or 1.0
    weighted = sum(components[key] * weight for key, weight in weights.items())
    score = round(clamp((weighted / total_weight) * 100.0, 0.0, 100.0), 1)
    return {
        "profile": profile,
        "score": score,
        "components": {key: round(value, 3) for key, value in components.items()},
        "weights": dict(weights),
    }


def score_project(project_dir: Path, profile: str) -> Path:
    """Classify intent and score every candidate in ``clips.json`` against
    ``profile``, writing both back as an additive layer (never touching
    ``quality_gate``/``decision``, and never dropping a previously scored
    profile for the same candidates)."""
    clips_path = project_dir / "clips.json"
    doc = read_json(clips_path)
    tags_path = project_dir / "tags.json"
    tag_record = read_json(tags_path).get("tags") if tags_path.exists() else None

    for candidate in doc.get("candidates", []):
        intent_result = classify_intent(candidate)
        candidate["intent"] = intent_result["intent"]
        candidate["intent_confidence"] = intent_result["intent_confidence"]
        candidate["intent_reason"] = intent_result["intent_reason"]
        profile_scores = candidate.setdefault("profile_scores", {})
        profile_scores[profile] = score_candidate(candidate, profile, tags=tag_record)

    atomic_write_json(clips_path, doc)
    return clips_path


def filter_candidates(
    clips_doc: dict[str, Any],
    intent: str | None = None,
    profile: str | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    candidates = list(clips_doc.get("candidates", []))
    if intent is not None:
        candidates = [candidate for candidate in candidates if candidate.get("intent") == intent]
    if profile is not None:
        candidates = [candidate for candidate in candidates if profile in (candidate.get("profile_scores") or {})]
        if min_score is not None:
            candidates = [
                candidate for candidate in candidates if candidate["profile_scores"][profile]["score"] >= min_score
            ]
    return candidates


# ---------------------------------------------------------------------------
# Component scores (each 0..1)
# ---------------------------------------------------------------------------


def _flag_ids(gate: dict[str, Any]) -> set[str]:
    return {flag.get("id") for flag in gate.get("flags", [])}


def _score_speed_to_hook(gate: dict[str, Any]) -> float:
    bad = {"filler_heavy_opening", "starts_mid_thought", "missing_context_opening"}
    return 0.3 if bad & _flag_ids(gate) else 0.9


def _score_clarity_without_context(gate: dict[str, Any]) -> float:
    bad = {"starts_mid_thought", "missing_context_opening"}
    return 0.35 if bad & _flag_ids(gate) else 0.85


def _score_awkward_pauses(gate: dict[str, Any]) -> float:
    if "awkward_pause" in _flag_ids(gate):
        return 0.25
    gap = float((gate.get("metrics") or {}).get("max_word_gap_seconds", 0.0) or 0.0)
    return clamp(1.0 - gap / 3.0, 0.4, 1.0)


def _score_visual_quality(tags: dict[str, Any] | None) -> float:
    if not tags:
        return 0.6  # neutral default: no per-source visual signal available
    flags = set(tags.get("quality_flags") or [])
    if "horizontal_needs_reframe" in flags:
        return 0.45
    if tags.get("usable_vertical"):
        return 0.85
    return 0.6


def _score_proof_value(text_lower: str) -> float:
    base = _keyword_ratio(text_lower, PROOF_WORDS)
    has_number = bool(re.search(r"\d+(\.\d+)?\s*%|\$\s?\d", text_lower))
    return clamp(base + (0.25 if has_number else 0.0), 0.0, 1.0)


def _score_novelty(tokens: list[str]) -> float:
    if not tokens:
        return 0.0
    return clamp(len(set(tokens)) / len(tokens), 0.0, 1.0)


def _keyword_ratio(text_lower: str, keywords: tuple[str, ...]) -> float:
    hits = sum(1 for keyword in keywords if keyword in text_lower)
    return clamp(hits / 3.0, 0.0, 1.0)
