# Spec — Treatment tiers (`tiers.py`) and destination routing (`routing.py`)

Status: **authoritative for Phase 6b** (dictated 2026-07-07, resolves D5 in `AGENT_PLAN.md`).
Both features follow the house patterns exactly: deterministic fallback that always works,
optional sanitized LLM provider, hash-keyed human overrides, schema-versioned artifacts,
reject-is-radioactive, no auto-publish.

---

## Part 1 — Treatment tiers

### Problem
One storyboard currently produces one finished draft. Real publishing decisions are about
*effort level*: is this moment worth a raw cut, a cleaned cut, a branded cut, or a fully
produced mix with b-roll? Today that choice doesn't exist — everything gets the same
treatment.

### Concept
A **tier** is a named bundle of treatment settings applied at assemble time. One storyboard
entry expands into one assembly **variant per enabled tier**. Variants share the same member
refs but differ in applied ops and lanes, so each gets its own `assembly_signature`, render,
captions, and approval — the existing safety model needs zero changes.

### Tier ladder (config enum, `[tiers]`)

| Tier | Adds on top of previous | Depends on |
| --- | --- | --- |
| `t0_raw` | Straight cut of the storyboard ranges. No repair ops, no cards, no filler strip. Sidecar captions only. Reference/debug tier — off by default. | nothing |
| `t1_clean` | Repair ops + filler/stammer strip + silence drop + loudnorm + burned captions. (= today's default output.) | nothing |
| `t2_branded` | Title/bridge cards, music bed lane, mascot/logo visuals. | Phase 2 lanes for music-as-lane (config-global music works before that) |
| `t3_produced` | B-roll overlay lane fills (library matches first, generation adapter within budget second) + hook-first ordering. | Phase 2 lanes; Phase 3 adapters; Phase 5 tags for good overlay matching |

Tiers are strictly additive down the ladder — a tier never *removes* a cheaper tier's
treatment. New tiers may be added in config; the four above are the standard ladder.

### Bucket → default tiers
Which tiers auto-generate is driven by the source's content `bucket` (from `tags.json`),
because effort should follow content class:

```toml
[tiers]
enabled = ["t1_clean", "t2_branded", "t3_produced"]   # t0_raw opt-in only
[tiers.defaults_by_bucket]
real_gfa       = ["t2_branded", "t3_produced"]   # high-craft lane gets the polish
direct_camera  = ["t1_clean", "t2_branded"]
broll_trending = ["t3_produced"]                  # b-roll only makes sense fully produced
default        = ["t1_clean"]
```

### Mechanics
- Variant IDs: `<assembly_id>@<tier>` (e.g. `asm-001@t2_branded`). The base `assembly_id`
  groups variants; the qualified ID is what renders/approvals/queues reference.
- `assemblies.json` entries gain `"tier": "<tier>"` and `"tier_group": "<assembly_id>"`.
- CLI: `assemble <project> [--tiers t1_clean,t3_produced]` (flag overrides bucket defaults);
  `render-assemblies` renders all variants (`--tier` filter available).
- Dashboard: variants grouped under one draft card, side by side, each with its own
  approve button. Approving one variant does not approve siblings.
- A tier whose dependencies aren't available yet (e.g. `t3_produced` before Phase 2/3 land)
  is skipped with a recorded `skipped_tiers: [{tier, reason}]` — never a crash, never silent.
- Generation spend inside `t3_produced` respects the Phase 3 cost ceiling; when the ceiling
  is hit, the variant still builds with library-only overlays and flags `generation_skipped`.

### Acceptance criteria
- One storyboard entry + two enabled tiers → two assemblies with distinct signatures,
  renders, and approval states; `t1` output is byte-identical to today's single output.
- Bucket defaults respected; `--tiers` flag overrides; unavailable tiers skip visibly.
- No tier ever includes a reject member (inherited, but assert it in tests).

---

## Part 2 — Destination routing

### Problem
A finished, renderable assembly still needs a *where*: organic post, ad candidate, or
"good idea, bad take — re-shoot it." Today everything funnels to one post queue.

### Destinations (closed enum)

| Destination | Meaning | Downstream |
| --- | --- | --- |
| `post` | Organic social publish candidate. Default for renderable work. | existing `assembly_post_queue` flow |
| `ads` | Paid-placement candidate: hook + product relevance + CTA + fits ad duration caps. | new `queues/ads_queue.json`, same approval gate as post |
| `remake` | The content is worth making but the take fails execution (stammers, mid-thought, bad audio). Never published; becomes a re-shoot work order. | `queues/remake_queue.json` with a generated re-shoot script |
| `archive` | Keep in the library as material (b-roll, no-vocal, below-post-quality); do not publish as-is. | none — library only |

### Deterministic fallback rules (first pass, every rule ID recorded)
Evaluated top-down per **best (highest-tier) renderable variant** of each assembly group;
first match wins:

1. `R0_reject_guard` — any reject member ⇒ not routed at all (invariant; can't happen upstream, assert anyway).
2. `R1_remake` — member quality-gate evidence says strong-content/weak-execution: ≥ half the members carry execution flags (stammer/restart, mid-thought start, awkward pause) OR the source has `no_audio_stream`/mis-transcription flags, AND topic extraction found substantive topics. Emits `remake_notes`: the cleaned transcript (fillers stripped) as the re-shoot script + the failing flags per member.
3. `R2_ads` — has a hook (first source segment's clip beat is `hook`, or gate hook-strength passed) AND a CTA signal (beat `cta` present, or draft copy contains a CTA phrase) AND total duration ≤ `ads_max_seconds` AND at least one topic in `ads_topics` (config).
4. `R3_archive` — no vocal (`has_vocal` false) OR every member decision is `review` with score below `archive_below_score`.
5. `R4_post` — default for anything renderable that survives 1–3.

Config `[routing]`: `ads_max_seconds = 45.0`, `ads_topics = []` (empty disables R2),
`archive_below_score = 45`, `provider = "fallback"` (or `openai-compatible`), cost/env keys
matching the Phase 5 provider shape.

### Provider + overrides
- Optional `openai-compatible` provider may re-route with rationale; response sanitized to
  the four destinations, falls back deterministically on any failure. A provider can never
  route a reject, and can never promote `remake`/`archive` → `post`/`ads` without the
  deterministic rules' publishable preconditions passing (one-way safety: providers may
  demote, not launder).
- Human override: `routing_overrides.json`, keyed by `assembly_signature` (the
  `tag_overrides.json` pattern) — survives re-routing, invalidated by re-cutting.
- CLI: `route <project>`, `set-route <project> <asm-id>[@tier] <destination> --notes "…"`.

### Artifacts
`routing.json` per project, `schema_version: video_review_os.routing.v1`:

```json
{
  "assemblies": [
    {
      "assembly_id": "asm-001@t2_branded",
      "tier_group": "asm-001",
      "destination": "ads",
      "confidence": 0.8,
      "rationale": "hook + CTA beat, 32s, topic 'crm' in ads_topics",
      "rule_ids": ["R2_ads"],
      "provider": "fallback",
      "overridden": false,
      "remake_notes": null
    }
  ]
}
```

Queues: extend `posting.py` — `assembly-post-queue --destination post|ads` writes the
destination's queue file; both require the existing approval + rendered-draft gates.
`remake` writes `queues/remake_queue.json` (script + flags + source refs) with **no** media
publish path. `archive` writes nothing. Auto-publishing stays disabled everywhere.

Dashboard: destination pill per variant + a queues summary section; overrides editable once
Phase 4's serve mode exists.

### Acceptance criteria
- Every renderable assembly group gets exactly one destination with recorded rule IDs.
- A stammer-heavy strong-topic take routes `remake` with a usable re-shoot script.
- Empty `ads_topics` ⇒ nothing ever routes `ads`.
- A hostile provider response cannot invent a destination or promote to a publishable
  destination when preconditions fail (tests).
- `post`/`ads` queues still require approval + render; `remake`/`archive` can never reach
  a publish queue.

### Build order
Routing's deterministic rules work from day one (gate flags + copy + duration all exist).
Beat-based signals (`hook`/`cta`) sharpen automatically once Phase 5 tags are real. Ship
routing before or alongside tiers; tiers' `tier_group` field is the only coupling (routing
evaluates the best variant per group — with no tiers, every group has one member).


---

## Part 3 — Platform push: OUT OF SCOPE

Removed per Connor (2026-07-07): *"we are just focused on the video editing part.
uploading and tiktok trending sounds we don't need."*

Do not build publish adapters, platform API integrations, trending-audio handling,
brand→account mapping, or any upload path. Parts 1–2 end exactly where the rest of the
pipeline ends: approved local renders and manual queue files (`post`/`ads`/`remake` queues
are local JSON review artifacts, nothing more). Anything past the queue file is a
different system.
