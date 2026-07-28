# Agent Plan — from "review pipeline" to "editing creation machine"

Written 2026-07-07, updated same day with Connor's decisions (see §3A — most blockers are
now RESOLVED). Audience: implementation agents picking this up with no chat history.
Read this whole file before touching code.

---

## 1. What is real today (verified against the working tree)

All of this is implemented, tested (104/104 from clean bytecode), and wired into the CLI.
It is **local-only, uncommitted** work sitting on `main`:

| Layer | Module | State |
| --- | --- | --- |
| Ingest → transcribe → clip select → quality gate | `ingest.py`, `transcribe.py`, `clip_select.py`, `quality_gate.py` | Committed baseline + new uncommitted whole-clip filler/stammer `drop_span` ops (`strip_filler_interjections`) |
| Tagging (source bucket + per-clip role/beat/topics) | `tagging.py` (new locally; **collides with origin/main — see Phase 0**) | fallback + generic-http providers, sanitized; `tag_overrides.json` sidecar keyed by `approval_key`; CLI `tag`, `set-tag` |
| Shared library ("the bin") | `library.py` (new) | Pools all projects' clips into `library/library.json` with role/beat/topic/score + `sources` sha→path map; CLI `library` |
| Cross-project compose | `storyboard.py` (`compose_from_library`, `compose`) | Slot plans (pin `project::clip` or filter role/beat/project/topics), never invents footage, appends to `storyboard.json`; CLI `compose <project> <plan.json>` |
| Cross-project assembly + render | `assembly.py`, `render.py` | Qualified `project_id::clip_id` members resolve foreign clips **with their own silence intervals**; render resolves per-segment source path via `library.resolve_source_path` |
| Dashboard | `dashboard.py` | Shows the source-level tag record per project |

**Upstream state (fetched 2026-07-07):** `origin/main` is one commit ahead at `2e61111`
("feat: add content media tagger stage (#2)", greatfamilyartists-dev). That commit is a
**strict subset** of the local tagging work — its `evaluate_source` is byte-identical to the
local one — but published under different names: `TaggingConfig` / `config.tagging` /
`[tagging]` config section / flat `video_review_os.tags.v1` schema (source-level only).
Local uses `TagConfig` / `config.tags` / `[tags]` / `tags.v2` (`source` + `clips` sections)
and adds the per-clip pass, overrides, and library/compose consumers. Env var names
(`VIDEO_REVIEW_TAG_ENDPOINT`/`_API_KEY`) already agree.

**Not built yet but now fully specified:** `tiers.py` treatment-tier generator and
destination routing (post/ads/remake/archive) — authoritative spec in
`docs/SPEC-tiers-routing.md` (see D5).

**Manual workflow in flight:** the Vox/Omni b-roll round-trip (`vox-handoff/README.md`,
`_scratch/vox_uploads_beats/omni_prompts.md`). Phase 3 formalizes and automates it.

## 2. Invariants — every agent must preserve these

1. **Reject is radioactive.** A `reject` clip is never assembled, rendered, or queued — including via library pins, filters, overlays, overrides, or LLM output.
2. **Providers are never trusted.** Any hosted/LLM output is sanitized to known enums/refs and degrades to the deterministic fallback on any failure. Never raise out of a provider.
3. **Approval = signature.** Any change to what renders (segments, ranges, cards, overlays, lanes, media overrides) MUST change `assembly_signature` / `approval_key` so stale approvals can't carry forward.
4. **Human overrides survive regeneration.** Sidecars keyed by content hash (`tag_overrides.json` pattern), never by array index.
5. **Schema bumps.** Any change to an artifact's shape bumps its `schema_version`.
6. **No auto-publish.** Ever. Post queues stay manual.
7. **Atomic writes** (`atomic_write_json`), deterministic fallbacks, tests pass from clean `__pycache__`.
8. **Single-pass render.** Keep everything in one `filter_complex`; no per-segment intermediates, no concat-demuxer (AAC priming drift is why).
9. **Open standards at the edges.** LLM providers speak OpenAI-compatible APIs so any model (local or hosted) can serve them. The timeline uses the lane semantics real NLEs use (V/A/G/CC tracks) and maps cleanly onto OTIO for export (D2) — but the dashboard is the primary editing surface; OTIO is interchange, not workflow.
10. **Publishing is out of scope entirely (D9).** The pipeline ends at approved local renders and manual queue files. No upload adapters, no platform APIs — anything past the local queue is someone else's system.

## 3. The unknowns

### 3A. Decisions — status after Connor's 2026-07-07 review

| ID | Decision | Status |
| --- | --- | --- |
| **D1** | tagging collision with origin/main | **RESOLVED: merge.** Rebase local work onto `origin/main@2e61111`; adopt the *published* names (`TaggingConfig`, `config.tagging`, `[tagging]`); keep the local superset (per-clip pass, overrides, unified writer); supersede `tags.v1` with `tags.v2` via schema bump (source fields are already identical, so v1→v2 is purely additive). Details in Phase 0. |
| **D2** | HITL cut surface | **RESOLVED (amended 2x):** the served dashboard is the primary editor — Connor will never open Resolve/Premiere, so it must carry the full HITL load itself. **OTIO export stays in** (Connor: "keep the otio, that makes sense") as a best-practice interchange artifact for other users/tools — export-only, never required for Connor's own loop. File-based edit ops remain the plumbing under both. Phase 4. |
| **D3** | Overlay audio policy | **RESOLVED: overlay/b-roll audio is muted by default.** (A future per-overlay `audio: "mix"` opt-in is allowed by the schema but not required now.) |
| **D4** | Beat taxonomy | Default adopted (not explicitly overruled): `["hook","problem","solution","demo","proof","cta"]` as a validated config enum. Confirm with Connor at Phase 5 kickoff. |
| **D5** | `tiers.py` + destination routing spec | **RESOLVED: spec dictated (Connor delegated: "best practices, one that makes sense").** Authoritative spec now lives at **`docs/SPEC-tiers-routing.md`** — treatment-tier ladder (`t0_raw`→`t3_produced`, bucket-driven defaults, per-variant signatures) + destination routing (`post`/`ads`/`remake`/`archive`, deterministic rules R0–R4, one-way provider safety, remake re-shoot scripts). Phase 6b builds against it. |
| **D6** | LLM tagging provider shape | **RESOLVED: open-model standards.** Primary provider speaks the **OpenAI-compatible chat-completions API** (base_url + key + model from config/env) so it works with local models (Ollama/vLLM/LM Studio), OpenRouter, or any hosted vendor. Must be **vision-capable** (frames in, per D6a below). Keep the existing generic-http contract; Anthropic-native optional. |
| **D6a** | Tag taxonomy depth | **RESOLVED: richer than words.** Tags must include **visual/scene attributes** — scene type, shot type, setting/area, etc. — derived from the already-extracted `scenes/` frames, not just transcript text. Full taxonomy in Phase 5. |
| **D7** | Generation automation | **RESOLVED, then AMENDED (Connor, 2026-07-28): no vendor may be named.** Naming a specific generation API here was the mistake — it is a provider like every other stage. Build the adapter against the registry in `providers.py` (kind `generation`), selected by a config string, with the `from-omni/` drop-folder as the deterministic fallback. Which endpoint anyone points it at is their config, not our code. Phase 3. |
| **D8** | Timeline model | **RESOLVED (new): full multi-lane timeline.** "All lanes real video editors use" — not a single overlay list. See Phase 2 for the lane set. |
| **D9** | Platform push / uploading | **OUT OF SCOPE (Connor, final): "we are just focused on the video editing part. uploading and tiktok trending sounds we don't need."** No publish adapters, no platform APIs, no trending-audio handling, no brand→account mapping. The pipeline ends where it always has: approved local renders + manual queue files. Do not build any of it. |

### 3B. Technical unknowns — verify with cheap experiments BEFORE building on them

| ID | Unknown | How to verify | Expected outcome |
| --- | --- | --- | --- |
| **V1** | **Audio-less source segments break the render.** `_build_assembly_filtergraph` unconditionally emits `[N:a]aresample…` per source input (`render.py:366`). A b-roll file with no audio stream should make ffmpeg abort. | Generate a silent test mp4 (`-an`), ingest, assemble, `render-assemblies`. | Confirmed failure → fixed in Phase 1 (substitute `anullsrc` when `source.json.media.audio` is empty). |
| **V2** | Cross-project renders with mixed fps/resolution/sample-rate/orientation sources through one filtergraph. | Integration test: vertical phone clip + horizontal screen recording from two projects in one compose plan. | Likely works (per-segment scale/fps/aresample exists) but is untested. |
| **V3** | Filler-strip choppiness: unconditional `drop_span` per "um/uh" can machine-gun jump cuts. `min_segment_seconds=0.4` guards tiny slivers, not visual rhythm. | Render a real talky clip with `strip_filler_interjections` on vs off; human listen/watch. | Tune: merge adjacent drops, widen pad, or add audio crossfade at joins (Phase 7). |
| **V4** | Dashboard display of qualified `project::clip` refs in cross-project assemblies. | Build dashboard after a cross-mix render, open it. | Cosmetic fixes at most. |
| **V5** | Stale `library.json`: a dangling ref is *silently dropped* (`_resolve_member` returns None). Silent shrinkage of an edit is a trust problem. | Delete a referenced project, re-assemble. | Record dropped refs in the assembly artifact + surface on dashboard (Phase 1). |
| **V6** | Beat-filter slots match nothing under fallback tags (fallback always emits `beat: null`); `_scratch/mix_plan.json` presumably only worked because `set-tag` was run by hand. | Fresh project, no set-tag, compose with a beat slot. | Confirms Phase 5 is the critical path to "machine". |
| **V7** | Media-override duration mismatch (e.g. a 9.8s generated clip for a 9.6s beat). | Design policy, not experiment. | Trim + `override_duration_mismatch` flag; never stretch, never loop. Phase 3. |
| **V8** | Filtergraph complexity ceiling: a multi-lane timeline (overlays + music + SFX + captions) in ONE `filter_complex` — where does ffmpeg get unwieldy (input count, graph string length, memory)? | Synthetic stress test: 12 segments × 2 overlay lanes + music + burned captions, watch for failures/perf cliffs. | Establishes the practical lane/segment budget for Phase 2; documents when (if ever) invariant #8 needs a documented exception. |
| **V9** | Which generation APIs are reachable for automated b-roll (access, quotas, latency, per-clip cost; which of the browser-only tools have a programmable endpoint at all)? | Spike: generate ONE beat via API end-to-end, log cost + wall time. | Informs *documentation*, not architecture — the adapter is vendor-neutral either way, and the drop-folder remains the fallback regardless. |
| **V10** | Library single source of truth across machines (laptop vs agent box both render/tag today; byte-parity was verified manually this morning). Editing across machines needs a defined answer. | Decide: one canonical library host + sync direction, or per-machine libraries with qualified refs. | Needed before the library grows past what manual sha-checking tolerates. |
| **V11** | Render/transcribe throughput at library scale (GPU/NVENC availability on the render box; whisper batch speed across hundreds of raws) + storage lifecycle for projects/proxies/generated b-roll. | Benchmark one heavy day's footage end-to-end; measure disk growth. | Sets `run-once` batch expectations and a retention policy (never delete sources — invariant; proxies/intermediates are fair game). |

### 3C. Capability gaps (the distance to "ultimate machine")

- **No lanes.** The EDL is strictly sequential; "b-roll" today *replaces* voice+picture. Real-editor lanes (V1/V2+ video, A1 dialogue, A2 music, A3 SFX, graphics, captions) are architecturally absent → Phase 2.
- **No first-class media override or generation.** The Omni round-trip is manual agent labor → Phase 3.
- **No HITL cut editing.** Humans can approve/reject and re-tag, but cannot nudge an in-point, drop a segment, or reorder without hand-editing `storyboard.json` → Phase 4.
- **Tags are placeholder-grade and text-only.** Fallback tagger: everything `a_roll`, `beat=null`, confidence 0.2, keyword topics; nothing looks at the pixels → Phase 5.
- **No library search.** Compose plans are hand-written JSON against a file you have to read yourself → Phase 6.
- **No auto-compose.** Nothing turns a creative brief + the library into candidate cross-source storyboards → Phase 6.
- **No transitions.** Hard cuts only → Phase 7.
- **`horizontal_needs_reframe` is decorative.** The tag exists; nothing consumes it → Phase 7.

## 4. Phased work packages

Dependencies: `0 → 1 → {2, 3} → 4`, `5 → 6`, `7` floats. Phases 2/3 are independent of each
other. There is no publishing phase — the pipeline deliberately ends at approved local
renders + manual queues (D9).
Each phase = one branch, tests green before merge, README + example config updated in the same PR.

### Phase 0 — Merge the tagging collision + land the current work *(UNBLOCKED — do first)*
`origin/main@2e61111` published the source-level tagger; the local tree holds a superset
under different names. Concrete reconciliation (adopt published names, keep local features):

1. Branch from `origin/main`. Bring over the local working tree.
2. Rename local `TagConfig` → **`TaggingConfig`**, `config.tags` → **`config.tagging`**, `[tags]` → **`[tagging]`** everywhere (tagging.py, config.py, cli.py, library.py consumers, tests, example config). Merge the two dataclasses: upstream's fields are a subset; add local `max_topics`/`default_role`/`roles` into the published class.
3. Schema: write **`video_review_os.tags.v2`** (`source` + `clips` sections) — supersedes upstream's flat v1. Upstream's dashboard reads the flat record; local dashboard already reads `tags["source"]` — keep the local reader, it lands in the same commit.
4. Reconcile `tests/test_tagging.py` (upstream has 94 lines targeting v1; local suite targets v2 — merge into one suite, keep every upstream assertion that still applies).
5. README: upstream already documents `tag`; extend with `set-tag`, `library`, `compose`, cross-project `project::clip` syntax, `library.json`/`tag_overrides.json` artifacts.
6. Version bump + changelog. PR against origin/main; ping greatfamilyartists-dev (Jordan) on the PR since it renames nothing of theirs but recontracts the schema version their dashboard code reads.
**AC:** one `tagging.py`, published naming, v2 schema, merged test suite green from wiped `__pycache__`, PR open.

### Phase 1 — Harden cross-project render *(small/medium; unblocks everything)*
1. Fix **V1**: when the segment's source has no audio stream (check `source.json` media facts, or ffprobe at plan time), feed `anullsrc` for that segment's audio lane instead of `[N:a]`.
2. Resolve **V5**: record silently-dropped members as `dropped_missing` on the assembly (alongside `dropped_reject`), surface both on the dashboard.
3. Add the **V2** integration test (mixed formats, cross-project, with a silent source).
4. Run **V3** and **V8**, file the findings (fixes land in Phase 7 / inform Phase 2 budgets).
**AC:** integration test renders a cross-project mix containing one audio-less source; missing refs are visible, never silent.

### Phase 2 — Multi-lane timeline, `assemblies.v2` *(large; the core "real editor" ask; D3/D8 resolved)*
Replace the flat segment list with a **track-based timeline** using the lane vocabulary
real NLEs use (familiar to any editor, and the shape Phase 4's dashboard editor renders):

| Lane | Contents | v2 scope |
| --- | --- | --- |
| `V1` | Primary picture (a-roll segments + cards) — today's segment list | Full |
| `V2+` | B-roll overlays, PiP, full-frame inserts (`fit`, `position`, `scale`, `opacity`) | Full (one overlay lane minimum; schema allows N) |
| `A1` | Dialogue — follows V1 sources (today's audio) | Full |
| `A2` | Music bed — promote today's global `music_path` config into a timeline lane (per-range, ducked) | Full |
| `A3` | SFX — same lane mechanics as A2 | Schema + render support; no tooling that authors it yet |
| `G1` | Graphics/titles — cards become lane citizens (can overlap V1 instead of only interrupting it) | Schema; render as overlay |
| `CC` | Captions — already computed on the final timeline; formalize as a lane in the artifact | Full |

Rules:
- **Overlay audio is muted by default** (D3). Schema reserves `audio: "mute" | "mix"`; only `mute` need render in v2.
- Overlay/lane refs resolve like members (library lookup; reject/dangling rules identical); every lane item is inside `assembly_signature`.
- A-roll dialogue and captions are unaffected by overlays — assert in tests.
- Render stays one `filter_complex` (invariant #8); V8's stress-test findings set the documented lane/segment budget.
- Compose plan slots gain `"lane": "V2", "over": <slot|segment_uid>, "at": <seconds>, "duration": <s>`.
- `min/max` semantics, duration caps, and title-card position config keep working on V1 unchanged.
**AC:** unit tests for timeline resolution + filtergraph string; integration render with (a) b-roll overlay over a talking segment with dialogue continuing, (b) music lane ducked under voice, (c) a title overlapping footage; changing any lane item invalidates approval; reject clip in any lane is impossible.

### Phase 3 — Media override + generation APIs *(medium; V7 policy set, D7 resolved)*
1. `media_overrides.json` sidecar per project, keyed by `approval_key` like tag overrides: `{approval_key, clip_id, media_path, media_sha256, set_at, reviewer, notes, origin: "manual" | "generated:<adapter>"}`.
2. CLI `set-media <project> <clip_id> <file>` and `ingest-overrides --from-dir vox-handoff/from-omni` (re-associate by exact filename, per the existing handoff contract — this stays as the manual fallback).
3. **Generation adapter layer (D7):** `generate.py` registering a `generation` kind with `providers.register`, exactly like `perception`. An adapter takes (beat clip metadata, prompt from the prompt template, target duration) and returns a media file that lands as an override with `origin: "generated:<provider-name>"`. Ship a `generic-http` adapter and a `drop-folder` fallback; anything vendor-specific is a plugin, not a builtin. Prompts live in a template file, never hardcoded. Cost ceiling per run in config; dry-run mode prints prompts without spending.
4. Render resolves: override path → library path → home source. Override sha is part of the signature. Duration mismatch: trim + `override_duration_mismatch` flag; never stretch, never loop.
**AC:** (manual path) drop a file in `from-omni/`, one command, re-render uses it; (API path) one command generates b-roll for every un-overridden beat in a plan, under the cost ceiling, and re-render uses the results; missing overrides fall back to the raw beat; swapping an override invalidates approval.

### Phase 4 — HITL cuts *(large; D2 resolved: the dashboard IS the editor — no NLE, ever)*
1. **Stable segment addressing:** `segment_uid` = short hash of (source_sha256, original start/end | card text) so edits survive re-assembly.
2. **Edit ops plumbing:** `assembly_edits.json` sidecar + CLI `edit-assembly <project> <asm-id> --nudge-in seg:±s --nudge-out seg:±s --drop seg --move seg:pos --card-text seg:"…"` (+ lane ops once Phase 2 lands: `--add-overlay`, `--remove-lane-item`). Applied at assemble time after storyboard resolution and repair ops; recorded in the artifact (`applied_edits`); signature recomputes → approvals invalidate.
3. **The editor — `dashboard --serve`:** stdlib HTTP server wrapping the static dashboard; buttons POST approvals, tag overrides, and edit ops to the existing sidecar writers; localhost bind only, no framework. Because no external NLE will ever be opened, this surface must carry the full review-edit loop on its own:
   - **Timeline view:** render the v2 lanes (V1/V2+/A2/G1) as horizontal tracks per assembly — read-only visualization first, then op buttons per lane item (nudge/drop/move/replace).
   - **Preview:** frame stills at segment boundaries (already in `scenes/`) for nudge feedback; the rendered MP4 (or a fast low-res proxy render preset) embedded via `<video>` for full playback; "re-cut & re-render proxy" button in the UI.
   - **Library drawer:** browse/search pooled clips (role/beat/shot/scene filters once Phase 5 lands) and add one as a V2 overlay or new member directly from the browser.
   - Iteration loop target: edit → proxy re-render → replay in well under a minute for a 60s short (drives the proxy preset choice).
4. **OTIO export (kept per amended D2):** `export-otio <project> <asm-id>` maps the v2 lane timeline onto OpenTimelineIO tracks. Export-only; exists for interchange/other users, not for Connor's loop; import round-trip stays a future decision.
**AC:** a human can reorder, trim ±, drop a segment, add/remove an overlay, fix a card, re-render, replay, and approve — entirely in the browser, without hand-editing JSON or opening any external editor; the exported `.otio` loads in an OTIO-compatible tool; every edit is inspectable in the artifact.

### Phase 5 — The tagging machine *(D6/D6a LANDED 2026-07-28; remainder: role/beat inference)*

**Shipped:** `perception.py` (provider kind `perception`) with a deterministic offline
reading — motion, exposure, contrast, saturation, letterbox detection, cut density, and a
saliency-weighted reframe window from a small RGB grid, no dependencies — plus an
`openai-compatible` provider that carries the D6 "open standards" requirement without
naming a vendor. `tags.v2` joins those attributes to per-clip topics. `providers.py` makes
every kind pluggable via config module or entry point, so D6 is satisfied structurally,
not by picking a favourite model. Reframe is consumed by `fit_mode = "subject"` (closes the
`horizontal_needs_reframe` gap in §3C) and is inside `assembly_signature`.

**Still open:** per-clip `role`/`beat` inference (V6's critical path) — the fallback still
emits no beat, so beat-filter slots match nothing without `set-tag`. Shot type, people
count, and setting are `unknown` under the deterministic provider by design; a vision
provider fills them.

Original scope, for reference:
1. **Taxonomy expansion (D6a)** — `tags.v3`, per-clip section grows visual/scene attributes alongside role/beat/topics:
   - `shot_type`: wide | medium | close_up | extreme_close_up | insert | screen | unknown
   - `scene_type`: talking_head | demo | performance | crowd | product | environment | b_roll_abstract | unknown
   - `setting`: indoor | outdoor | unknown, plus free-ish `area` label sanitized to a config list (e.g. office, venue, dance_floor, outside, vehicle, home)
   - `people_count`: 0 | 1 | 2 | group | unknown; `camera_motion`: static | handheld | pan | zoom | unknown; `text_on_screen`: bool; `objects`: list (capped, lowercased)
   - Every enum lives in `TaggingConfig` with the existing sanitize-or-fallback contract; beats become the validated D4 enum.
2. **Open-model provider (D6):** `openai-compatible` provider — `base_url`/`api_key_env`/`model` in config; sends transcript text + timing **and the clip's `scenes/` frame stills** (vision) in one structured-output request per clip batch; response sanitized to the v3 enums. Works unmodified against Ollama/vLLM/LM Studio/OpenRouter/hosted. Keep `generic-http` and `fallback` as-is; Anthropic-native optional extra.
3. Source-level pass gains the same visual attributes where meaningful (dominant scene_type, setting) — feeds the GFA bucket logic without changing it.
4. `tag --all` batch command; `run-once` keeps tag→library ordering; per-project cost/latency logged; cost ceiling in config.
**AC:** on real footage with NO `set-tag`, roles/beats/shot/scene/setting are plausible (spot-check ≥20 clips); a hostile endpoint response cannot inject unknown enums (extend sanitize tests to every new field); fallback still works with no key and no network; library.json carries the new fields.

### Phase 6 — Library search + auto-compose *(medium; needs Phase 5)*
1. `library search --role --beat --shot --scene --setting --topic --project --text --min-score` → prints qualified refs + scores (feeds hand-written plans and humans).
2. `auto-compose --brief <file> --count N`: the same openai-compatible provider reads a library digest + creative brief, emits compose *plans* (slots + lane placements) — sanitized through `compose_from_library` so it can never invent footage or resurrect rejects. Appends N candidate storyboards for dashboard review.
3. **6b (unblocked):** `tiers.py` treatment tiers + `routing.py` destination routing (post/ads/remake/archive), built exactly to **`docs/SPEC-tiers-routing.md`**. Routing's deterministic rules can ship before Phase 5 lands (they run on gate flags + copy + duration alone); tiers `t3_produced` needs Phases 2/3.
**AC:** brief in → N candidate cross-source lane timelines → assemble → dashboard review → approve → render. Zero footage invented.

### Phase 7 — Finish quality *(independent polish, pick by V3/V8 findings)*
- Audio crossfades at `drop_span` joins (fix the filler machine-gun), optional video xfade between V1 members.
- Consume `horizontal_needs_reframe`: per-segment `fit_mode`; subject-aware crop only if a dependency is approved (default stays deterministic center/blur).
- Dashboard library view (pool browser with role/beat/shot/scene filters) + cross-project lineage links.
- Music beat-alignment is explicitly deferred (out of scope until asked).

## 5. First moves for the next agent

1. **Phase 0 is unblocked — start there.** The merge target (`origin/main@2e61111`) is fetched; the reconciliation list in Phase 0 is complete.
2. Run **V1** and **V6** (~15 min each) before Phase 1/5 work; run the **V9** generation-API spike in parallel with anything.
3. Only remaining check-in with Connor: a nod on the **D4** beat enum at Phase 5 kickoff. Everything else is decided; publishing is explicitly out of scope (D9) — do not drift into it.
