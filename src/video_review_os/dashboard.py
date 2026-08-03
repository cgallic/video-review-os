from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .approval import approval_status, assembly_approval_status, load_approvals
from .config import VideoReviewConfig
from .edits import edits_for_assembly, load_assembly_edits
from .perception import read_perception
from .utils import atomic_write_json, atomic_write_text, ensure_dir, read_json, utc_now_iso


def _load_watcher_state(projects_dir: Path) -> dict[str, Any] | None:
    state_path = projects_dir / "watcher_state.json"
    if not state_path.exists():
        return None
    try:
        return read_json(state_path)
    except Exception:
        return None


def build_dashboard(config: VideoReviewConfig, project_dirs: list[Path] | None = None) -> tuple[Path, Path]:
    projects_dir = config.paths.projects_dir
    if projects_dir.exists():
        all_project_dirs = sorted(path for path in projects_dir.iterdir() if path.is_dir())
    else:
        all_project_dirs = []
    projects = project_dirs or all_project_dirs
    watcher_state = _load_watcher_state(projects_dir)
    data = {
        "schema_version": "video_review_os.dashboard.v3",
        "created_at": utc_now_iso(),
        "review_only": True,
        "watcher": watcher_state,
        "projects": [_project_summary(project) for project in projects if (project / "source.json").exists()],
    }
    ensure_dir(config.paths.dashboard_dir)
    json_path = config.paths.dashboard_dir / "dashboard.json"
    html_path = config.paths.dashboard_dir / "index.html"
    atomic_write_json(json_path, data)
    atomic_write_text(html_path, dashboard_html(data))
    return json_path, html_path


def _pending_edits(assembly: dict[str, Any], edits_doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Sidecar edits not yet reflected in this assembly. Edits persist in the sidecar
    (they re-apply on every re-assembly), so "pending" means: recorded after the last
    assemble run — i.e. absent from both ``applied_edits`` and ``unmatched_edits``."""
    seen = {
        (edit.get("created_at"), edit.get("op"), edit.get("segment_uid"))
        for edit in list(assembly.get("applied_edits", [])) + list(assembly.get("unmatched_edits", []))
    }
    return [
        edit
        for edit in edits_for_assembly(edits_doc, assembly.get("assembly_id", ""))
        if (edit.get("created_at"), edit.get("op"), edit.get("segment_uid")) not in seen
    ]


def _http_media_path(path_value: Any, project_dir: Path) -> str | None:
    """HTTP path (under ``/media/<project-dir-name>/``) for a file inside the project
    folder, so the served dashboard can display it. ``None`` for files elsewhere —
    those still get their ``file://`` URI for the static dashboard."""
    if not path_value:
        return None
    try:
        rel = Path(path_value).resolve().relative_to(project_dir.resolve())
    except ValueError:
        return None
    return f"/media/{project_dir.name}/" + "/".join(rel.parts)


def _transcript_summary(project_dir: Path) -> dict[str, Any] | None:
    """Transcript segments + word timeline for the dashboard's click-to-create panel.
    Word entries keep their original index into ``transcript.words`` (``i``) — the
    contract the speech-clip word-range API addresses."""
    path = project_dir / "transcript.json"
    if not path.exists():
        return None
    try:
        transcript = read_json(path)
    except Exception:
        return None
    words = []
    for idx, item in enumerate(transcript.get("words", []) or []):
        try:
            word = str(item.get("word", "")).strip()
            if not word:
                continue
            words.append({"i": idx, "w": word, "s": round(float(item["start"]), 3), "e": round(float(item["end"]), 3)})
        except (KeyError, TypeError, ValueError):
            continue
    segments = [
        {"start": segment.get("start"), "end": segment.get("end"), "text": segment.get("text", "")}
        for segment in transcript.get("segments", []) or []
    ]
    return {"segments": segments, "words": words}


def _project_summary(project_dir: Path) -> dict[str, Any]:
    source = read_json(project_dir / "source.json")
    clips = read_json(project_dir / "clips.json") if (project_dir / "clips.json").exists() else {"candidates": []}
    drafts = (
        read_json(project_dir / "drafts" / "copy.json")
        if (project_dir / "drafts" / "copy.json").exists()
        else {"drafts": []}
    )
    captions = _read_optional(project_dir / "captions.json", {"captions": []})
    scenes = _read_optional(project_dir / "scenes.json", {"scenes": []})
    visuals = _read_optional(project_dir / "visuals.json", {"visuals": []})
    renders = _read_optional(project_dir / "renders.json", {"renders": []})
    post_queue = _read_optional(project_dir / "post_queue.json", {"items": []})
    ingestion = _read_optional(project_dir / "ingestion.json", {})
    production_analysis = _analysis_with_http(
        _read_optional(project_dir / "production_analysis.json", {}),
        project_dir,
    )
    production_review = _read_optional(project_dir / "production_review.json", {})
    tags_artifact = _read_optional(project_dir / "tags.json", {"tags": {}})
    assemblies_artifact = _read_optional(project_dir / "assemblies.json", {"assemblies": []})
    assembly_renders = _read_optional(project_dir / "assembly_renders.json", {"renders": []})
    approvals = load_approvals(project_dir)
    edits_doc = load_assembly_edits(project_dir)
    drafts_by_clip = {draft["clip_id"]: draft for draft in drafts.get("drafts", [])}
    captions_by_clip = {item["clip_id"]: item for item in captions.get("captions", [])}
    scenes_by_clip = {item["clip_id"]: _scene_with_uris(item, project_dir) for item in scenes.get("scenes", [])}
    visuals_by_clip = {item["clip_id"]: _visual_with_uris(item, project_dir) for item in visuals.get("visuals", [])}
    renders_by_clip = {item["clip_id"]: _render_with_http(item, project_dir) for item in renders.get("renders", [])}
    post_by_clip = {item["clip_id"]: item for item in post_queue.get("items", [])}
    perception_by_clip = read_perception(project_dir)
    candidates = []
    for candidate in clips.get("candidates", []):
        candidates.append(
            {
                "clip_id": candidate["clip_id"],
                "start": candidate["start"],
                "end": candidate["end"],
                "decision": candidate["decision"],
                "score": candidate.get("quality_gate", {}).get("score"),
                "flags": candidate.get("quality_gate", {}).get("flags", []),
                "repair_ops": candidate.get("quality_gate", {}).get("repair_ops", []),
                "text": candidate.get("text", ""),
                "provenance": candidate.get("provenance"),
                "draft": drafts_by_clip.get(candidate["clip_id"]),
                "caption": captions_by_clip.get(candidate["clip_id"]),
                "scenes": scenes_by_clip.get(candidate["clip_id"]),
                "visual": visuals_by_clip.get(candidate["clip_id"]),
                # What the pixels showed, when perception has run. Absent otherwise.
                "perception": perception_by_clip.get(candidate["clip_id"]),
                "render": renders_by_clip.get(candidate["clip_id"]),
                "post_queue": post_by_clip.get(candidate["clip_id"]),
                "approval_status": approval_status(candidate, approvals),
                "renders_by_default": candidate["decision"] == "keep",
            }
        )
    assembly_renders_by_id = {
        item["assembly_id"]: _render_with_http(item, project_dir) for item in assembly_renders.get("renders", [])
    }
    assemblies = []
    for assembly in assemblies_artifact.get("assemblies", []):
        assemblies.append(
            {
                "assembly_id": assembly["assembly_id"],
                "kind": assembly.get("kind"),
                "rationale": assembly.get("rationale", ""),
                "source_clip_ids": assembly.get("source_clip_ids", []),
                "member_decisions": assembly.get("member_decisions", []),
                "dropped_reject_clip_ids": assembly.get("dropped_reject_clip_ids", []),
                "dropped_missing_clip_ids": assembly.get("dropped_missing_clip_ids", []),
                "segment_count": len(assembly.get("segments", [])),
                "total_duration": assembly.get("total_duration"),
                "renderable": assembly.get("renderable", False),
                "segments": assembly.get("segments", []),
                "applied_ops": assembly.get("applied_ops", []),
                "unresolved_ops": assembly.get("unresolved_ops", []),
                "approval_status": assembly_approval_status(assembly, approvals),
                "render": assembly_renders_by_id.get(assembly["assembly_id"]),
                "applied_edits": assembly.get("applied_edits", []),
                "unmatched_edits": assembly.get("unmatched_edits", []),
                "pending_edits": _pending_edits(assembly, edits_doc),
            }
        )

    return {
        "project_id": source["project_id"],
        "filename": source["source"]["filename"],
        "duration_seconds": source.get("media", {}).get("duration_seconds"),
        "project_dir": str(project_dir),
        "tags": tags_artifact.get("tags", {}),
        "transcript": _transcript_summary(project_dir),
        "ingestion": ingestion,
        "production_analysis": production_analysis,
        "production_review": production_review,
        "candidates": candidates,
        "assemblies": assemblies,
        # Drop trail from assemble time: storyboard entries that lost members (reject or
        # missing clip ids), including entries that dissolved entirely (resolved=False).
        "assembly_drops": assemblies_artifact.get("dropped", []),
    }


def _read_optional(path: Path, fallback: dict[str, Any]) -> dict[str, Any]:
    return read_json(path) if path.exists() else fallback


def _analysis_with_http(analysis: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    copy = dict(analysis)
    findings = []
    for finding in analysis.get("findings", []):
        finding_copy = dict(finding)
        evidence = []
        for record in finding.get("evidence", []):
            record_copy = dict(record)
            http_path = _http_media_path(record.get("path"), project_dir)
            if http_path:
                record_copy["http_path"] = http_path
            evidence.append(record_copy)
        finding_copy["evidence"] = evidence
        findings.append(finding_copy)
    copy["findings"] = findings
    return copy


def _scene_with_uris(scene: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    copy = dict(scene)
    frames = []
    for frame in scene.get("frames", []):
        item = dict(frame)
        path = item.get("path")
        if path and item.get("status") == "written":
            local_path = Path(path)
            if local_path.exists():
                item["uri"] = local_path.resolve().as_uri()
                http_path = _http_media_path(path, project_dir)
                if http_path:
                    item["http_path"] = http_path
        frames.append(item)
    copy["frames"] = frames
    return copy


def _visual_with_uris(visual: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    copy = dict(visual)
    for key in ["thumbnail_svg", "scene_card_svg"]:
        path = copy.get(key)
        if path and Path(path).exists():
            copy[f"{key}_uri"] = Path(path).resolve().as_uri()
            http_path = _http_media_path(path, project_dir)
            if http_path:
                copy[f"{key}_http_path"] = http_path
    return copy


def _render_with_http(record: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    copy = dict(record)
    output_path = copy.get("output_path")
    if output_path and Path(output_path).exists():
        http_path = _http_media_path(output_path, project_dir)
        if http_path:
            copy["http_path"] = http_path
    return copy


def dashboard_html(data: dict[str, Any]) -> str:
    payload = html.escape(json.dumps(data), quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Video Review OS</title>
  <style>
    :root {{ color-scheme: light dark; font-family: Inter, system-ui, -apple-system, sans-serif; }}
    body {{ margin: 0; background: #f7f7f4; color: #1d1d1b; }}
    main {{ max-width: 1120px; margin: 0 auto; padding: 24px 14px 48px; }}
    header {{ display: flex; align-items: baseline; gap: 12px; margin-bottom: 4px; }}
    h1 {{ font-size: 24px; margin: 0; }}
    h2 {{ font-size: 18px; margin: 28px 0 10px; }}
    h3 {{ font-size: 15px; margin: 18px 0 6px; color: #5b5d57; text-transform: uppercase; letter-spacing: 0.04em; }}
    .meta {{ color: #5b5d57; font-size: 14px; margin-bottom: 18px; }}
    .refresh-btn {{ margin-left: auto; background: none; border: 1px solid #c9c9c1; border-radius: 6px;
                    padding: 4px 10px; font-size: 13px; cursor: pointer; color: inherit; }}
    .refresh-btn:hover {{ background: #eeeee8; }}

    /* Queue panel */
    .queue-panel {{ background: #fff; border: 1px solid #d8d8d1; border-radius: 8px; padding: 14px; margin-bottom: 24px; }}
    .queue-empty {{ color: #5b5d57; font-size: 14px; }}
    .queue-grid {{ display: grid; gap: 6px; }}
    .queue-row {{ display: flex; gap: 8px; align-items: center; font-size: 14px; padding: 6px 8px;
                  border-radius: 6px; }}
    .queue-row .filename {{ flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .status-queued    {{ background: #f1f1ec; }}
    .status-processing{{ background: #fff4d6; }}
    .status-done      {{ background: #e8f5ec; }}
    .status-error     {{ background: #f8e4e1; }}
    .spinner {{ display: inline-block; width: 12px; height: 12px; border: 2px solid #c9c9c1;
                border-top-color: #2563eb; border-radius: 50%; animation: spin 0.8s linear infinite; }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    .dot-queued {{ color: #888; font-size: 16px; line-height: 1; }}
    .dot-done   {{ color: #2a8a4a; font-size: 16px; line-height: 1; }}
    .dot-error  {{ color: #c0392b; font-size: 16px; line-height: 1; }}

    /* Project cards */
    .clip {{ background: #fff; border: 1px solid #d8d8d1; border-radius: 8px; padding: 14px; margin: 12px 0; }}
    .assembly {{ border-left: 4px solid #2563eb; }}
    .rejected {{ margin: 12px 0; opacity: 0.85; }}
    .rejected > summary {{ cursor: pointer; color: #8a3b30; font-size: 14px; }}
    .warning {{ color: #8a3b30; font-size: 13px; margin: 6px 0; }}
    .row {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
    .pill {{ border-radius: 999px; border: 1px solid #c9c9c1; padding: 3px 8px; font-size: 12px; }}
    .frames {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; margin: 10px 0; }}
    .frames img {{ width: 100%; aspect-ratio: 16 / 9; object-fit: cover; border-radius: 6px; border: 1px solid #d8d8d1; background: #eee; }}
    .frame-placeholder {{ display: grid; place-items: center; min-height: 78px; border: 1px dashed #c9c9c1; border-radius: 6px; color: #5b5d57; font-size: 12px; }}
    .visual {{ margin: 10px 0; }}
    .visual img {{ width: 100%; max-width: 520px; aspect-ratio: 16 / 9; object-fit: contain; border-radius: 6px; border: 1px solid #d8d8d1; background: #111827; }}
    .decision-keep   {{ background: #e8f5ec; }}
    .decision-trim   {{ background: #fff4d6; }}
    .decision-review {{ background: #e8eef8; }}
    .decision-reject {{ background: #f8e4e1; }}
    p {{ line-height: 1.45; }}
    details {{ margin-top: 8px; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #f1f1ec; padding: 10px; border-radius: 6px; }}

    /* Editor controls: hidden on the static dashboard, shown when /api/health answers. */
    body:not(.editor-on) .editor {{ display: none !important; }}
    body.editor-on .static-note {{ display: none; }}
    .btn {{ background: #fff; border: 1px solid #c9c9c1; border-radius: 6px; padding: 3px 9px;
            font-size: 12px; cursor: pointer; color: inherit; }}
    .btn:hover {{ background: #eeeee8; }}
    .btn:disabled {{ opacity: 0.5; cursor: wait; }}
    .btn-approve {{ border-color: #2a8a4a; color: #2a8a4a; }}
    .btn-danger {{ border-color: #c0392b; color: #c0392b; }}
    .btn-primary {{ border-color: #2563eb; color: #2563eb; }}
    .seg-table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
    .seg-table td, .seg-table th {{ padding: 4px 6px; border-top: 1px solid #e4e4dd; text-align: left; vertical-align: middle; }}
    .seg-table .ops {{ white-space: nowrap; }}
    .seg-uid {{ font-family: ui-monospace, monospace; font-size: 11px; color: #5b5d57; }}
    .transcript-words {{ line-height: 2; }}
    .tw {{ cursor: pointer; padding: 1px 2px; border-radius: 4px; }}
    .tw:hover {{ background: #e8eef8; }}
    .tw.sel {{ background: #2563eb; color: #fff; }}
    .sel-bar {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 8px; }}
    .sel-bar input {{ width: 60px; padding: 2px 4px; border: 1px solid #c9c9c1; border-radius: 4px;
                      background: inherit; color: inherit; }}
    .player {{ margin: 10px 0; }}
    .player video {{ width: 100%; max-width: 520px; border-radius: 6px; border: 1px solid #d8d8d1; background: #000; }}
    .pending {{ background: #fff4d6; }}

    @media (prefers-color-scheme: dark) {{
      body {{ background: #171816; color: #f4f4ee; }}
      .meta {{ color: #b8bbb2; }}
      .clip, .queue-panel {{ background: #22231f; border-color: #44463f; }}
      pre {{ background: #171816; }}
      .frames img {{ border-color: #44463f; background: #171816; }}
      .frame-placeholder {{ border-color: #44463f; color: #b8bbb2; }}
      .visual img {{ border-color: #44463f; }}
      .refresh-btn {{ border-color: #44463f; }}
      .refresh-btn:hover {{ background: #2c2d29; }}
      .status-queued {{ background: #2c2d29; }}
      .status-processing {{ background: #3a320e; }}
      .status-done {{ background: #0e2e18; }}
      .status-error {{ background: #2e100e; }}
      .btn {{ background: #22231f; border-color: #44463f; }}
      .btn:hover {{ background: #2c2d29; }}
      .seg-table td, .seg-table th {{ border-top-color: #44463f; }}
      .tw:hover {{ background: #2c2d29; }}
      .sel-bar input {{ border-color: #44463f; }}
      .player video {{ border-color: #44463f; }}
      .pending {{ background: #3a320e; }}
    }}
  </style>
</head>
<body>
<main>
  <header>
    <h1>Video Review OS</h1>
    <button class="refresh-btn" onclick="location.reload()">Refresh</button>
  </header>
  <div class="meta" id="meta-line">Review-only. Nothing here publishes or moves files to a platform.</div>
  <div id="app" data-json="{payload}"></div>
</main>
<script>
const root = document.getElementById('app');
const data = JSON.parse(root.dataset.json);
const isHttp = location.protocol === 'http:' || location.protocol === 'https:';

// --- editor mode: only when served by `video-review-os serve` (the /api answers) ---
if (isHttp) {{
  fetch('/api/health').then(r => r.ok ? r.json() : null).then(h => {{
    if (h && h.editor) document.body.classList.add('editor-on');
  }}).catch(() => {{}});
}}

async function api(path, payload) {{
  const res = await fetch(path, {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify(payload),
  }});
  let body = {{}};
  try {{ body = await res.json(); }} catch (e) {{}}
  if (!res.ok || !body.ok) {{
    alert('Failed: ' + (body.error || res.status + ' ' + res.statusText));
    return null;
  }}
  return body;
}}

async function act(button, path, payload) {{
  button.disabled = true;
  const result = await api(path, payload);
  if (result) {{
    location.reload();
  }} else {{
    button.disabled = false;
  }}
}}

// --- transcript click-to-select state (per project) ---
const selections = {{}};

function wordSelected(project, i) {{
  const sel = selections[project];
  return sel && sel.start !== null && i >= sel.start && i <= sel.end;
}}

function refreshSelection(project) {{
  document.querySelectorAll(`.tw[data-project="${{project}}"]`).forEach(span => {{
    span.classList.toggle('sel', wordSelected(project, Number(span.dataset.i)));
  }});
  const bar = document.getElementById(`selbar-${{project}}`);
  if (!bar) return;
  const sel = selections[project];
  const active = sel && sel.start !== null;
  bar.hidden = !active;
  if (active) {{
    const words = (data.projects.find(p => p.project_id === project)?.transcript?.words || [])
      .filter(w => w.i >= sel.start && w.i <= sel.end);
    const text = words.map(w => w.w).join(' ');
    const span = words.length ? ` (${{words[0].s.toFixed(1)}}-${{words[words.length - 1].e.toFixed(1)}}s)` : '';
    bar.querySelector('.sel-text').textContent =
      '“' + (text.length > 90 ? text.slice(0, 90) + '…' : text) + '”' + span;
  }}
}}

function onWordClick(span) {{
  const project = span.dataset.project;
  const i = Number(span.dataset.i);
  const sel = selections[project];
  if (!sel || sel.start === null || i < sel.start) {{
    selections[project] = {{ start: i, end: i }};
  }} else {{
    selections[project].end = i;
  }}
  refreshSelection(project);
}}

// --- one delegated handler for every editor control ---
document.addEventListener('click', event => {{
  const word = event.target.closest('.tw');
  if (word && document.body.classList.contains('editor-on')) {{ onWordClick(word); return; }}
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const d = button.dataset;
  const project = d.project;
  switch (d.action) {{
    case 'approve-clip':
      act(button, '/api/approve-clip', {{ project, clip_id: d.clip }});
      break;
    case 'approve-assembly':
      act(button, '/api/approve-assembly', {{ project, assembly_id: d.assembly }});
      break;
    case 'nudge':
      act(button, '/api/edit', {{ project, assembly_id: d.assembly, segment_uid: d.uid, op: d.op, delta: Number(d.delta) }});
      break;
    case 'drop-segment':
      if (confirm('Drop this segment from the cut?'))
        act(button, '/api/edit', {{ project, assembly_id: d.assembly, segment_uid: d.uid, op: 'drop' }});
      break;
    case 'move-segment':
      act(button, '/api/edit', {{ project, assembly_id: d.assembly, segment_uid: d.uid, op: 'move', to_position: Number(d.pos) }});
      break;
    case 'card-text': {{
      const text = prompt('Card text:', d.text || '');
      if (text !== null && text.trim())
        act(button, '/api/edit', {{ project, assembly_id: d.assembly, segment_uid: d.uid, op: 'set_card_text', text }});
      break;
    }}
    case 'clear-edits':
      if (confirm('Discard all recorded edits for this assembly?'))
        act(button, '/api/clear-edits', {{ project, assembly_id: d.assembly }});
      break;
    case 'revert-edits':
      if (confirm('Remove all recorded edits and re-assemble the original cut?')) {{
        button.disabled = true;
        api('/api/clear-edits', {{ project, assembly_id: d.assembly }})
          .then(r => r && api('/api/reassemble', {{ project }}))
          .then(r => r ? location.reload() : (button.disabled = false));
      }}
      break;
    case 'reassemble':
      act(button, '/api/reassemble', {{ project }});
      break;
    case 'render':
      act(button, '/api/render', {{ project }});
      break;
    case 'review-pass':
    case 'review-fail': {{
      const evidence = prompt('Evidence reference (timestamp, frame, report section, or review URL):');
      if (!evidence || !evidence.trim()) break;
      const notes = prompt('Notes (optional):') || '';
      act(button, '/api/review-check', {{
        project,
        check_id: d.check,
        status: d.action === 'review-pass' ? 'pass' : 'fail',
        evidence: [evidence.trim()],
        notes,
        reviewer: 'dashboard',
      }});
      break;
    }}
    case 'review-finalize':
      if (confirm('Finalize this production review? Every configured check must pass.'))
        act(button, '/api/review-finalize', {{ project, reviewer: 'dashboard' }});
      break;
    case 'create-speech-clip': {{
      const sel = selections[project];
      if (!sel || sel.start === null) {{ alert('Click a start word and an end word first.'); break; }}
      const margin = Number(document.querySelector(`#selbar-${{project}} .margin`)?.value || 0.4);
      act(button, '/api/speech-clip', {{
        project, start_word: sel.start, end_word: sel.end,
        margin_before: margin, margin_after: margin,
      }});
      break;
    }}
    case 'clear-selection':
      selections[project] = {{ start: null, end: null }};
      refreshSelection(project);
      break;
  }}
}});

// --- auto-refresh when processing is active ---
(function () {{
  const w = data.watcher;
  if (!w) return;
  const videos = Object.values(w.videos || {{}});
  const active = videos.some(v => v.status === 'queued' || v.status === 'processing');
  if (active) {{
    // refresh every 8s while something is in flight
    setTimeout(() => location.reload(), 8000);
  }}
}})();

// --- watcher panel ---
const watcher = data.watcher;
let watcherHtml = '';
if (watcher) {{
  const videos = Object.values(watcher.videos || {{}});
  const scannedAt = watcher.last_scan_at ? `Last scan: ${{escapeHtml(watcher.last_scan_at)}}` : '';
  const processing = videos.filter(v => v.status === 'processing').length;
  const queued = videos.filter(v => v.status === 'queued').length;
  const done = videos.filter(v => v.status === 'done').length;
  const errors = videos.filter(v => v.status === 'error').length;

  let rows = '';
  if (videos.length === 0) {{
    rows = '<div class="queue-empty">No videos seen yet. Drop a file or folder into the watch directory to begin.</div>';
  }} else {{
    // Show in-flight first, then recent done/error, then older done
    const sorted = [...videos].sort((a, b) => {{
      const order = {{ processing: 0, queued: 1, error: 2, done: 3 }};
      return (order[a.status] ?? 9) - (order[b.status] ?? 9);
    }});
    rows = '<div class="queue-grid">' + sorted.map(v => {{
      const name = escapeHtml(v.path.split('/').pop() || v.path);
      let icon = '';
      if (v.status === 'processing') icon = '<span class="spinner"></span>';
      else if (v.status === 'queued') icon = '<span class="dot-queued">○</span>';
      else if (v.status === 'done') icon = '<span class="dot-done">✓</span>';
      else if (v.status === 'error') icon = '<span class="dot-error">✗</span>';
      const badge = `<span class="pill status-${{escapeHtml(v.status)}}">${{escapeHtml(v.status)}}</span>`;
      const proj = v.project_id ? `<span class="pill">${{escapeHtml(v.project_id)}}</span>` : '';
      const err = v.error ? `<span style="color:#c0392b;font-size:12px;">${{escapeHtml(v.error)}}</span>` : '';
      return `<div class="queue-row status-${{escapeHtml(v.status)}}">${{icon}}<span class="filename">${{name}}</span>${{badge}}${{proj}}${{err}}</div>`;
    }}).join('') + '</div>';
  }}
  const summary = [
    processing ? `<strong>${{processing}}</strong> processing` : null,
    queued ? `<strong>${{queued}}</strong> queued` : null,
    done ? `<strong>${{done}}</strong> done` : null,
    errors ? `<strong>${{errors}}</strong> error` : null,
  ].filter(Boolean).join(' · ') || 'No videos yet';

  watcherHtml = `
    <h3>File drop queue</h3>
    <div class="queue-panel">
      <div class="meta" style="margin-bottom:10px">${{summary}}${{scannedAt ? ` &nbsp;·&nbsp; ${{scannedAt}}` : ''}}</div>
      ${{rows}}
    </div>
  `;
  document.getElementById('meta-line').textContent =
    'Review-only. Drop videos into the watch folder to begin. Dashboard auto-refreshes while processing.';
}}

root.innerHTML = watcherHtml + data.projects.map(project => {{
  const pid = project.project_id;
  const visible = project.candidates.filter(c => c.decision !== 'reject');
  const rejected = project.candidates.filter(c => c.decision === 'reject');
  const assemblies = project.assemblies || [];
  return `
  <section>
    <h2>${{escapeHtml(project.filename)}} <span class="pill">${{project.candidates.length}} candidates</span> <span class="pill">${{assemblies.length}} assemblies</span></h2>
    ${{renderProductionReview(project)}}
    ${{renderTags(project.tags)}}
    ${{renderTranscript(project)}}
    ${{renderAssemblyDrops(project.assembly_drops)}}
    ${{assemblies.length ? `<h3>Auto-generated drafts</h3>${{assemblies.map(a => renderAssembly(a, pid)).join('')}}` : ''}}
    <h3>Clip candidates</h3>
    ${{visible.map(c => renderClip(c, pid)).join('')}}
    ${{rejected.length ? `<details class="rejected"><summary>Rejected (${{rejected.length}}) &mdash; never rendered, never queued</summary>${{rejected.map(c => renderClip(c, pid)).join('')}}</details>` : ''}}
  </section>
  `;
}}).join('');

function renderProductionReview(project) {{
  const analysis = project.production_analysis || {{}};
  const review = project.production_review || {{}};
  if (!analysis.schema_version && !review.schema_version) return '';
  const findings = analysis.findings || [];
  const checks = review.checks || [];
  const findingHtml = findings.map(f => {{
    const frames = (f.evidence || []).filter(e => e.http_path).map(e =>
      `<figure style="margin:6px 0"><img src="${{escapeHtml(e.http_path)}}" style="max-width:220px;border-radius:6px"><figcaption>${{escapeHtml(e.timestamp)}}s</figcaption></figure>`
    ).join('');
    const timestamps = (f.evidence || []).filter(e => e.start !== undefined || e.timestamp !== undefined)
      .map(e => e.timestamp !== undefined ? `${{e.timestamp}}s` : `${{e.start}}-${{e.end}}s`).join(', ');
    return `<article class="clip">
      <div class="row"><strong>${{escapeHtml(f.check_id)}}</strong><span class="pill">${{escapeHtml(f.status)}}</span><span class="pill">${{escapeHtml(f.severity)}}</span></div>
      <p>${{escapeHtml(f.summary)}}</p>
      ${{timestamps ? `<p class="meta">${{escapeHtml(timestamps)}}</p>` : ''}}
      <div class="row">${{frames}}</div>
    </article>`;
  }}).join('');
  const checkHtml = checks.map(c =>
    `<div class="queue-row status-${{c.status === 'pass' ? 'done' : c.status === 'fail' ? 'error' : 'queued'}}">
      <span class="filename">${{escapeHtml(c.label)}}</span>
      <span class="pill">${{escapeHtml(c.mode)}}</span>
      <span class="pill">${{escapeHtml(c.status)}}</span>
      <button class="btn btn-approve editor" data-action="review-pass" data-project="${{escapeHtml(project.project_id)}}" data-check="${{escapeHtml(c.id)}}">Pass</button>
      <button class="btn btn-danger editor" data-action="review-fail" data-project="${{escapeHtml(project.project_id)}}" data-check="${{escapeHtml(c.id)}}">Needs changes</button>
    </div>`
  ).join('');
  return `
    <h3>Production review</h3>
    <div class="queue-panel">
      <div class="row">
        <span class="pill">analysis: ${{escapeHtml(analysis.status || 'not run')}}</span>
        <span class="pill">decision: ${{escapeHtml(review.decision || 'not initialized')}}</span>
        ${{project.ingestion && project.ingestion.provider ? `<span class="pill">source: ${{escapeHtml(project.ingestion.provider)}}</span>` : ''}}
      </div>
      ${{checkHtml ? `<div class="queue-grid" style="margin-top:10px">${{checkHtml}}</div>` : ''}}
      ${{review.schema_version ? `<button class="btn btn-primary editor" style="margin-top:10px" data-action="review-finalize" data-project="${{escapeHtml(project.project_id)}}">Finalize review</button>` : ''}}
    </div>
    ${{findingHtml}}
  `;
}}

function renderTranscript(project) {{
  const transcript = project.transcript;
  if (!transcript) return '';
  const pid = project.project_id;
  const words = transcript.words || [];
  if (words.length) {{
    return `
    <details class="transcript">
      <summary>Transcript &mdash; <span class="editor">click a start word and an end word to cut a clip</span><span class="static-note">word timeline</span></summary>
      <article class="clip">
        <div class="transcript-words">${{words.map(w =>
          `<span class="tw" data-project="${{escapeHtml(pid)}}" data-i="${{w.i}}" title="${{w.s.toFixed(2)}}-${{w.e.toFixed(2)}}s">${{escapeHtml(w.w)}}</span>`
        ).join(' ')}}</div>
        <div class="sel-bar editor" id="selbar-${{escapeHtml(pid)}}" hidden>
          <span class="sel-text"></span>
          <label>margin <input class="margin" type="number" value="0.4" min="0" step="0.1"> s</label>
          <button class="btn btn-primary" data-action="create-speech-clip" data-project="${{escapeHtml(pid)}}">Create clip from selection</button>
          <button class="btn" data-action="clear-selection" data-project="${{escapeHtml(pid)}}">Clear</button>
        </div>
      </article>
    </details>`;
  }}
  const segments = transcript.segments || [];
  if (!segments.length) return '';
  return `
  <details class="transcript">
    <summary>Transcript (no word timestamps &mdash; use <code>speech-clip "&lt;phrase&gt;"</code> to cut by speech)</summary>
    <article class="clip">${{segments.map(s => `<p>${{escapeHtml(s.text)}}</p>`).join('')}}</article>
  </details>`;
}}

function renderTags(tags) {{
  if (!tags || !Object.keys(tags).length) return '';
  const pill = (label, value) => (value === null || value === undefined || value === '') ? '' : `<span class="pill">${{escapeHtml(label)}}: ${{escapeHtml(value)}}</span>`;
  const flags = (tags.quality_flags || []).map(f => `<span class="pill decision-trim">${{escapeHtml(f)}}</span>`).join('');
  return `
    <h3>Content tags</h3>
    <article class="clip">
      <div class="row">
        ${{pill('bucket', tags.bucket)}}
        ${{pill('event', tags.event_type)}}
        ${{pill('performer', tags.performer)}}
        ${{pill('venue', tags.venue)}}
        ${{pill('energy', tags.energy)}}
        ${{pill('orientation', tags.orientation)}}
        ${{pill('vocal', tags.has_vocal ? 'yes' : 'no')}}
        ${{pill('usable_vertical', tags.usable_vertical ? 'yes' : 'no')}}
        ${{flags}}
      </div>
      <details><summary>Tag record</summary><pre>${{escapeHtml(JSON.stringify(tags, null, 2))}}</pre></details>
    </article>
  `;
}}

function renderAssemblyDrops(drops) {{
  const lost = (drops || []).filter(d => !d.resolved);
  if (!lost.length) return '';
  return lost.map(d => `<p class="warning">Warning: assembly ${{escapeHtml(d.assembly_id)}} was dropped entirely${{dropDetail(d)}}.</p>`).join('');
}}

function dropDetail(d) {{
  const parts = [];
  if ((d.dropped_missing_clip_ids || []).length) parts.push(`missing clips: ${{escapeHtml(d.dropped_missing_clip_ids.join(', '))}}`);
  if ((d.dropped_reject_clip_ids || []).length) parts.push(`rejected clips: ${{escapeHtml(d.dropped_reject_clip_ids.join(', '))}}`);
  return parts.length ? ` (${{parts.join('; ')}})` : '';
}}

function renderAssembly(a, pid) {{
  const drops = dropDetail(a);
  const pending = a.pending_edits || [];
  const video = (isHttp && a.render && a.render.http_path && a.render.status === 'rendered')
    ? `<div class="player"><video controls preload="metadata" src="${{escapeHtml(a.render.http_path)}}"></video></div>`
    : '';
  return `
    <article class="clip assembly">
      <div class="row">
        <strong>${{escapeHtml(a.assembly_id)}}</strong>
        <span class="pill">${{escapeHtml(a.kind || 'single')}}</span>
        <span class="pill">${{a.segment_count}} segments</span>
        <span class="pill">${{Number(a.total_duration || 0).toFixed(1)}}s</span>
        <span class="pill">${{escapeHtml(a.approval_status)}}</span>
        ${{a.render ? `<span class="pill">render ${{escapeHtml(a.render.status)}}</span>` : ''}}
        <span class="pill">from ${{escapeHtml((a.source_clip_ids || []).join(', '))}}</span>
        ${{pending.length ? `<span class="pill pending">${{pending.length}} pending edit${{pending.length > 1 ? 's' : ''}}</span>` : ''}}
        ${{(a.applied_edits || []).length ? `<span class="pill">${{a.applied_edits.length}} edit${{a.applied_edits.length > 1 ? 's' : ''}} applied</span>` : ''}}
        ${{a.approval_status !== 'approved' ? `<button class="btn btn-approve editor" data-action="approve-assembly" data-project="${{escapeHtml(pid)}}" data-assembly="${{escapeHtml(a.assembly_id)}}">Approve</button>` : ''}}
        <button class="btn editor" data-action="render" data-project="${{escapeHtml(pid)}}">Re-render</button>
        ${{pending.length ? `<button class="btn btn-primary editor" data-action="reassemble" data-project="${{escapeHtml(pid)}}">Apply edits (re-assemble)</button>` : ''}}
        ${{pending.length ? `<button class="btn btn-danger editor" data-action="clear-edits" data-project="${{escapeHtml(pid)}}" data-assembly="${{escapeHtml(a.assembly_id)}}">Discard pending</button>` : ''}}
        ${{!pending.length && (a.applied_edits || []).length ? `<button class="btn btn-danger editor" data-action="revert-edits" data-project="${{escapeHtml(pid)}}" data-assembly="${{escapeHtml(a.assembly_id)}}">Revert edits</button>` : ''}}
      </div>
      ${{drops ? `<p class="warning">Warning: members dropped${{drops}}.</p>` : ''}}
      ${{a.rationale ? `<p>${{escapeHtml(a.rationale)}}</p>` : ''}}
      ${{video}}
      ${{renderSegmentTable(a, pid)}}
      ${{pending.length ? `<details class="editor"><summary>Pending edits (applied on re-assemble)</summary><pre>${{escapeHtml(JSON.stringify(pending, null, 2))}}</pre></details>` : ''}}
      <details><summary>Edit decision list (${{a.segment_count}} segments)</summary><pre>${{escapeHtml(JSON.stringify(a.segments, null, 2))}}</pre></details>
      ${{(a.applied_ops || []).length ? `<details><summary>Applied repair ops</summary><pre>${{escapeHtml(JSON.stringify(a.applied_ops, null, 2))}}</pre></details>` : ''}}
      ${{(a.unresolved_ops || []).length ? `<details><summary>Needs a person (unresolved)</summary><pre>${{escapeHtml(JSON.stringify(a.unresolved_ops, null, 2))}}</pre></details>` : ''}}
    </article>
  `;
}}

function renderSegmentTable(a, pid) {{
  const segments = a.segments || [];
  if (!segments.length) return '';
  const ref = (uid) => `data-project="${{escapeHtml(pid)}}" data-assembly="${{escapeHtml(a.assembly_id)}}" data-uid="${{escapeHtml(uid)}}"`;
  const nudge = (uid, op, delta, label) =>
    `<button class="btn" data-action="nudge" ${{ref(uid)}} data-op="${{op}}" data-delta="${{delta}}" title="${{op === 'nudge_in' ? 'in' : 'out'}} point ${{delta > 0 ? '+' : ''}}${{delta}}s">${{label}}</button>`;
  const rows = segments.map((seg, idx) => {{
    const uid = seg.segment_uid || '';
    const what = seg.kind === 'source'
      ? `${{Number(seg.start).toFixed(2)}}-${{Number(seg.end).toFixed(2)}}s <span class="pill">${{escapeHtml(seg.from_clip_id || 'source')}}</span>`
      : `<span class="pill">${{escapeHtml(seg.card_kind || 'card')}}</span> ${{escapeHtml(seg.text || '')}}`;
    const trimOps = seg.kind === 'source'
      ? `in ${{nudge(uid, 'nudge_in', -0.5, '&minus;0.5')}}${{nudge(uid, 'nudge_in', -0.1, '&minus;0.1')}}${{nudge(uid, 'nudge_in', 0.1, '+0.1')}}${{nudge(uid, 'nudge_in', 0.5, '+0.5')}}
         out ${{nudge(uid, 'nudge_out', -0.5, '&minus;0.5')}}${{nudge(uid, 'nudge_out', -0.1, '&minus;0.1')}}${{nudge(uid, 'nudge_out', 0.1, '+0.1')}}${{nudge(uid, 'nudge_out', 0.5, '+0.5')}}`
      : `<button class="btn" data-action="card-text" ${{ref(uid)}} data-text="${{escapeHtml(seg.text || '')}}">Edit text</button>`;
    const moveOps = `
      ${{idx > 0 ? `<button class="btn" data-action="move-segment" ${{ref(uid)}} data-pos="${{idx - 1}}" title="Move earlier">&uarr;</button>` : ''}}
      ${{idx < segments.length - 1 ? `<button class="btn" data-action="move-segment" ${{ref(uid)}} data-pos="${{idx + 1}}" title="Move later">&darr;</button>` : ''}}
      <button class="btn btn-danger" data-action="drop-segment" ${{ref(uid)}} title="Drop segment">&#10005;</button>`;
    return `<tr>
      <td>${{idx + 1}}</td>
      <td><span class="seg-uid">${{escapeHtml(uid)}}</span></td>
      <td>${{what}}</td>
      <td class="ops editor">${{trimOps}}</td>
      <td class="ops editor">${{moveOps}}</td>
    </tr>`;
  }}).join('');
  return `<details class="seg-editor" open>
    <summary>Segments</summary>
    <table class="seg-table"><thead><tr>
      <th>#</th><th>uid</th><th>content</th><th class="editor">trim</th><th class="editor">arrange</th>
    </tr></thead><tbody>${{rows}}</tbody></table>
    <p class="editor meta" style="margin:6px 0 0">Edits are recorded to <code>assembly_edits.json</code> and applied when you re-assemble; any change invalidates prior approval.</p>
  </details>`;
}}

function mediaSrc(httpPath, uri) {{
  if (isHttp) return httpPath || null;
  return uri || null;
}}

function renderClip(clip, pid) {{
  const thumbSrc = mediaSrc(clip.visual?.thumbnail_svg_http_path, clip.visual?.thumbnail_svg_uri);
  return `
      <article class="clip decision-${{escapeHtml(clip.decision)}}">
        <div class="row">
          <strong>${{escapeHtml(clip.clip_id)}}</strong>
          ${{clip.provenance && clip.provenance.kind === 'speech' ? `<span class="pill">speech: &ldquo;${{escapeHtml(clip.provenance.query)}}&rdquo;</span>` : ''}}
          <span class="pill decision-${{escapeHtml(clip.decision)}}">${{escapeHtml(clip.decision)}}</span>
          <span class="pill">score ${{clip.score ?? 'n/a'}}</span>
          <span class="pill">${{Number(clip.start).toFixed(1)}}-${{Number(clip.end).toFixed(1)}}s</span>
          <span class="pill">${{escapeHtml(clip.approval_status)}}</span>
          ${{(clip.repair_ops || []).length ? `<span class="pill">repair ${{clip.repair_ops.length}}</span>` : ''}}
          ${{clip.caption ? `<span class="pill">captions ${{escapeHtml(clip.caption.status)}}</span>` : ''}}
          ${{clip.scenes ? `<span class="pill">frames ${{writtenFrames(clip.scenes)}}/${{clip.scenes.frames?.length || 0}}</span>` : ''}}
          ${{clip.visual ? `<span class="pill">visual ${{escapeHtml(clip.visual.status)}}</span>` : ''}}
          ${{clip.perception?.visual?.scene_type && clip.perception.visual.scene_type !== 'unknown' ? `<span class="pill">${{escapeHtml(clip.perception.visual.scene_type)}}</span>` : ''}}
          ${{clip.perception?.visual?.shot_type && clip.perception.visual.shot_type !== 'unknown' ? `<span class="pill">${{escapeHtml(clip.perception.visual.shot_type)}}</span>` : ''}}
          ${{clip.perception?.reframe?.needed ? `<span class="pill decision-trim">reframe</span>` : ''}}
          ${{(clip.perception?.quality_flags || []).map(f => `<span class="pill decision-trim">${{escapeHtml(f)}}</span>`).join('')}}
          ${{clip.render ? `<span class="pill">render ${{escapeHtml(clip.render.status)}}</span>` : ''}}
          ${{clip.post_queue ? `<span class="pill">post ${{escapeHtml(clip.post_queue.status)}}</span>` : ''}}
          ${{clip.decision !== 'reject' && clip.approval_status !== 'approved' ? `<button class="btn btn-approve editor" data-action="approve-clip" data-project="${{escapeHtml(pid)}}" data-clip="${{escapeHtml(clip.clip_id)}}">Approve</button>` : ''}}
        </div>
        ${{isHttp && clip.render?.http_path && clip.render.status === 'rendered' ? `<div class="player"><video controls preload="metadata" src="${{escapeHtml(clip.render.http_path)}}"></video></div>` : ''}}
        ${{thumbSrc ? `<div class="visual"><img src="${{escapeHtml(thumbSrc)}}" alt="${{escapeHtml(clip.clip_id)}} thumbnail draft"></div>` : ''}}
        ${{clip.scenes?.frames?.length ? `<div class="frames">${{clip.scenes.frames.map(frame => mediaSrc(frame.http_path, frame.uri) ? `<img src="${{escapeHtml(mediaSrc(frame.http_path, frame.uri))}}" alt="${{escapeHtml(clip.clip_id)}} frame ${{frame.index}}">` : `<span class="frame-placeholder">${{Number(frame.timestamp).toFixed(1)}}s - ${{escapeHtml(frame.status)}}</span>`).join('')}}</div>` : ''}}
        <p>${{escapeHtml(clip.text || 'No transcript text available.')}}</p>
        ${{(clip.repair_ops || []).length ? `<details><summary>Repair plan (${{clip.repair_ops.length}})</summary><pre>${{escapeHtml(JSON.stringify(clip.repair_ops, null, 2))}}</pre></details>` : ''}}
        ${{clip.draft ? `<details><summary>Draft copy</summary><pre>${{escapeHtml(JSON.stringify(clip.draft, null, 2))}}</pre></details>` : ''}}
        ${{clip.caption ? `<details><summary>Caption files</summary><pre>${{escapeHtml(JSON.stringify(clip.caption, null, 2))}}</pre></details>` : ''}}
        ${{clip.visual ? `<details><summary>Visual drafts</summary><pre>${{escapeHtml(JSON.stringify(clip.visual, null, 2))}}</pre></details>` : ''}}
        ${{clip.perception ? `<details><summary>Visual perception</summary><pre>${{escapeHtml(JSON.stringify({{visual: clip.perception.visual, reframe: clip.perception.reframe, signals: clip.perception.signals}}, null, 2))}}</pre></details>` : ''}}
        ${{clip.post_queue ? `<details><summary>Post queue item</summary><pre>${{escapeHtml(JSON.stringify(clip.post_queue, null, 2))}}</pre></details>` : ''}}
        ${{clip.flags.length ? `<details><summary>Quality flags</summary><pre>${{escapeHtml(JSON.stringify(clip.flags, null, 2))}}</pre></details>` : ''}}
      </article>
  `;
}}
function escapeHtml(value) {{
  return String(value).replace(/[&<>"']/g, char => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[char]));
}}
function writtenFrames(scene) {{
  return (scene.frames || []).filter(frame => frame.status === 'written').length;
}}
</script>
</body>
</html>
"""
