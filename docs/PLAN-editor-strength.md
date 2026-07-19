# Plan — make the package stronger for any kind of video editor

Written 2026-07-19. Derived from open issue #5 (speech-addressable clip selection),
the capability-gap list in `docs/AGENT_PLAN.md` §3C, and the decisions already made
there (D2: the dashboard is the editor, OTIO export stays in; D9: publishing is out
of scope). All invariants in `AGENT_PLAN.md` §2 apply to every workstream below.

## Why these four

The pipeline today is machine-first: it decides the candidates, the repairs, and the
assemblies, and a human can only approve or reject the result. The four workstreams
below give the *editor* handles on the edit — regardless of whether they cut talking
heads, performances, tutorials, or vlogs — without weakening the review-only safety
model:

1. Editors think in words, not timestamps → speech-addressable selection (issue #5).
2. Editors need to nudge/drop/reorder without hand-editing JSON → HITL edit ops.
3. Editors live in NLEs too → OTIO + CMX3600 EDL export (interchange, per D2).
4. Editors need the render to not fall over on real-world footage → hardening
   (audio-less sources, visible dropped refs; V1 + V5 from `AGENT_PLAN.md` §3B).

## Workstream A — Speech-addressable clip selection (issue #5)

New `speech.py`. `speech-search <project> "<phrase>"` searches the transcript
(exact word-sequence match first, normalized for case/punctuation; segment-text
fallback when no word timestamps) and writes `speech_hits.json`
(`video_review_os.speech_hits.v1`, with `speaker_id: null` reserved for future
diarization). `speech-clip <project> "<phrase>" --margin 0.4` expands the matched
word range by lead/trail margins, creates a normal candidate in `clips.json` with
speech provenance, and runs it through the existing quality gate — so reject rules,
render policy, and approval signatures apply unchanged.

## Workstream B — Render/assembly hardening (V1 + V5)

- A source with no audio stream feeds `anullsrc` into the filtergraph instead of
  `[N:a]`, so silent b-roll and screen recordings render instead of aborting ffmpeg.
- Storyboard members that reference unknown clip ids are recorded on the assembly
  as dropped-missing (alongside `dropped_reject_clip_ids`) and surfaced on the
  dashboard — an edit never silently shrinks.

## Workstream C — Human-in-the-loop edit ops (Phase 4 subset)

Stable `segment_uid` per assembly segment (hash of source hash + pre-edit range, or
card kind + text) so edits survive re-assembly. `assembly_edits.json` sidecar +
`edit-assembly` CLI: nudge in/out, drop, move, replace card text. Edits are applied
at assemble time after repair ops, recorded as `applied_edits` (stale uids land in
`unmatched_edits`, never guessed), and always recompute `assembly_signature` so
prior approvals invalidate.

## Workstream D — NLE interchange export (D2)

New `export.py` + CLI: `export-otio` writes an OpenTimelineIO `.otio` JSON timeline
per assembly (stdlib-only writer, no new dependency); `export-edl` writes CMX3600
EDL. Source segments become clips with source-file references; cards become
placeholder events carrying their text. An `exports.json` manifest records the
`assembly_signature` each export was cut from, so stale exports are detectable.
Export-only: no import path, no publishing.

## Explicitly not in this round

- Diarization / speaker ids (schema reserves the field; issue #5 defers it).
- Library/cross-project work, tiers/routing, generation APIs (Phases 3/5/6 —
  blocked on work that is not in this tree).
- Anything past the local manual queue (D9: out of scope, permanently).
