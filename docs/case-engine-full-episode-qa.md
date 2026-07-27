# Case Engine Full-Episode Video QA

This workflow is for final podcast episode review. It is separate from Video Review OS's short-clip selection pipeline.

## Authority and intake

The native Case Engine `campaign_task` is the work authority. A review may not begin from an unlinked Slack message or a loose Descript/Drive URL.

Use `ingest-review` with all of the following:

- native `campaign_task` ID;
- native `campaign_plan` ID;
- Case Engine client ID and client name;
- episode number and title;
- Slack source thread;
- Descript project;
- Google Drive final export;
- editor and reviewer;
- the exact local video export being reviewed.

This writes `review_context.json` and binds the task, episode, external sources, and exact video SHA-256.

## Required gate

Every final episode must pass:

1. Correct client, episode, and final export.
2. Export resolution and format.
3. Audio integrity: clipping, hiss, room echo, clicks, and ambient noise.
4. Speaker leveling and mastering.
5. Audio/video synchronization.
6. Color, exposure, and lighting consistency.
7. Skin retouch.
8. Framing, crop, and composition.
9. Natural eye contact; no AI eye-contact artifacts.
10. Multicam cadence and intentional reaction shots.
11. Brand palette and graphic treatment.
12. Dialogue edits, pauses, fillers, and regenerated words.
13. Chapter markers.

Machine or assisted checks may surface candidates, but a human reviewer owns the final creative judgment. Every pass or fail requires an evidence reference such as a timestamp, frame, waveform/report path, or review URL.

## Approval contract

`finalize-episode-qa` refuses approval while any check is pending or failed. It also refuses approval if the source video hash or task binding changed.

Successful finalization writes `case_engine_review_packet.json`, bound to:

- the native Case Engine task;
- the plan and client;
- the Slack, Descript, and Drive sources;
- the exact video SHA-256;
- every check, reviewer, timestamp, and evidence reference;
- a packet SHA-256.

The packet does **not** close the Case Engine task and does **not** allow publishing. A separate Case Engine adapter must append the packet to the native task, read it back, and only then transition the task according to Case Engine policy.
