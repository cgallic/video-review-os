---
description: Run the Video Review OS pipeline over new footage and summarize what needs a human
argument-hint: "[project id or video path]"
---

Process footage with Video Review OS and report back. Do not publish anything.

Target: $ARGUMENTS (if empty, process everything waiting in the watch folder).

1. `video-review-os providers` — confirm which providers are active, and say so if the
   perception or transcription provider is the deterministic fallback, since that changes
   how much the tags are worth.
2. Run the pipeline: `video-review-os run-once` for the watch folder, or the individual
   stages for a single target.
3. Read `clips.json`, `perception.json`, and `tags.json` for each project.
4. Report:
   - counts by decision, and the specific gate reason behind every `reject`
   - clips flagged `reframe_needed`, and whether `[assembly] fit_mode` is set to `subject`
     to act on them
   - visual quality flags worth a human's attention (underexposed, flat contrast, letterboxed)
   - anything the deterministic pass left `unknown` that a vision provider would resolve
5. Stop there. Renders and approvals are the user's call — offer, don't run them.
