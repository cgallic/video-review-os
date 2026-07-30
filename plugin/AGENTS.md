# Video Review OS — agent context

Local-first video pipeline. Raw footage in, reviewable artifacts out. Every stage writes
JSON you can read. Nothing is ever published.

Skills live in `skills/` and follow the open Agent Skills format, so the same files load
in Claude Code, Codex CLI, Gemini CLI, Cursor, and Copilot. Start with
`skills/video-review-os/SKILL.md`; load `video-perception`, `video-tagging`, or
`video-review-os-plugins` when the work lands in one of those areas.

## Orientation

```bash
video-review-os providers    # every pluggable capability and the active implementation
video-review-os run-once     # process the watch folder end to end
video-review-os dashboard    # build the static review surface
```

Pipeline: `scan → ingest → transcribe → select-clips → scenes → perceive → tag → captions
→ silence → storyboard → assemble → render-assemblies → approve`.

## Invariants

1. `reject` clips never render, assemble, or queue — by any route.
2. Provider output is untrusted: sanitize to known enums, degrade to the deterministic
   fallback, never raise out of a provider.
3. Anything that changes what renders changes `assembly_signature`, invalidating prior
   approvals. Never route around it.
4. Human corrections live in content-hash-keyed sidecars, never array indices.
5. No auto-publish. No upload adapters. The pipeline ends at local renders.
6. Change an artifact's shape, bump its `schema_version`.
7. One `filter_complex` per render — no per-segment intermediates, no concat demuxer.

## No vendor is hardcoded

Transcription, diarization, copy, tagging, storyboard, and visual perception are all
named providers resolved from `config.toml`. "Use model X" is a config edit, not a patch.
Adding a backend means registering a provider — see `skills/video-review-os-plugins`.
