"""Source-to-asset lineage graph (issue #11).

``video-review-os`` already threads strong lineage through every artifact:
``source_sha256`` on almost everything, ``text_sha256``/``approval_key`` on
clips, ``assembly_signature`` on assemblies and every export cut from one,
``clip_candidate_id``/``transcript_sha256`` on quotes. This module makes that
lineage explicit and walkable, matching the desired chain::

    source_video -> transcript -> quote -> candidate_clip -> storyboard -> assembly -> render -> post_queue_item

``build_graph`` reads whatever artifacts a project currently has — a project
mid-pipeline just produces fewer nodes, nothing here requires the full chain
to exist — and returns a flat ``ref -> node`` map, each node carrying its own
parent refs. ``describe_ref`` resolves one ref's ancestors (up to the source)
and direct children for the ``lineage`` CLI command.

``check_staleness`` re-derives each approval's key/signature and each quote's
source lineage from the *current* artifacts and reports anything that no
longer matches — the same comparison ``approval_status``/
``assembly_approval_status`` already do on lookup (a changed key just misses
silently), surfaced here as a readable, actionable report instead. Nothing in
this module mutates state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .approval import approval_key as compute_approval_key
from .assembly import assembly_signature as compute_assembly_signature
from .utils import compute_transcript_hash, read_json

RESOLVED_QUOTE_STATUSES = ("rejected", "superseded")


def _source_ref(source_sha256: str) -> str:
    return f"source:{source_sha256}"


def _transcript_ref(project_id: str) -> str:
    return f"transcript:{project_id}"


def _candidate_ref(clip_id: str) -> str:
    return f"candidate:{clip_id}"


def _quote_ref(quote_id: str) -> str:
    return f"quote:{quote_id}"


def _storyboard_ref(assembly_id: str) -> str:
    return f"storyboard:{assembly_id}"


def _assembly_ref(assembly_id: str) -> str:
    return f"assembly:{assembly_id}"


def _render_ref(assembly_id: str) -> str:
    return f"render:{assembly_id}"


def _export_ref(assembly_id: str, fmt: str) -> str:
    return f"export:{assembly_id}:{fmt}"


def _post_queue_ref(assembly_id: str) -> str:
    return f"post_queue:{assembly_id}"


def _approval_ref(approval: dict[str, Any]) -> str:
    if approval.get("kind") == "assembly":
        return f"approval:assembly:{approval.get('assembly_id')}"
    return f"approval:clip:{approval.get('clip_id')}"


def build_graph(project_dir: Path) -> dict[str, dict[str, Any]]:
    """Every lineage node this project currently has, keyed by ref."""
    nodes: dict[str, dict[str, Any]] = {}

    def add(ref: str, kind: str, node_id: Any, parents: list[str | None], meta: dict[str, Any]) -> None:
        nodes[ref] = {
            "ref": ref,
            "kind": kind,
            "id": node_id,
            "parents": [parent for parent in parents if parent],
            "meta": meta,
        }

    source_path = project_dir / "source.json"
    if not source_path.exists():
        return nodes
    source = read_json(source_path)
    source_sha = source["source"]["sha256"]
    source_ref = _source_ref(source_sha)
    add(
        source_ref,
        "source_video",
        source_sha,
        [],
        {"project_id": source.get("project_id"), "filename": source.get("source", {}).get("filename")},
    )

    project_id = source.get("project_id")
    transcript_path = project_dir / "transcript.json"
    transcript_ref = None
    if transcript_path.exists():
        transcript = read_json(transcript_path)
        transcript_hash = transcript.get("transcript_sha256") or compute_transcript_hash(transcript)
        transcript_ref = _transcript_ref(project_id)
        add(
            transcript_ref,
            "transcript",
            transcript_hash,
            [source_ref],
            {"provider": transcript.get("provider"), "status": transcript.get("status"), "transcript_sha256": transcript_hash},
        )

    clips_path = project_dir / "clips.json"
    if clips_path.exists():
        for candidate in read_json(clips_path).get("candidates", []):
            clip_id = candidate.get("clip_id")
            ref = _candidate_ref(clip_id)
            add(
                ref,
                "candidate_clip",
                clip_id,
                [source_ref, transcript_ref],
                {"start": candidate.get("start"), "end": candidate.get("end"), "decision": candidate.get("decision")},
            )

    quotes_path = project_dir / "quote_ledger.json"
    if quotes_path.exists():
        for quote in read_json(quotes_path).get("quotes", []):
            ref = _quote_ref(quote["quote_id"])
            clip_ref = _candidate_ref(quote["clip_candidate_id"]) if quote.get("clip_candidate_id") else None
            add(
                ref,
                "quote",
                quote["quote_id"],
                [source_ref, transcript_ref, clip_ref if clip_ref in nodes else None],
                {"status": quote.get("status"), "start": quote.get("start"), "end": quote.get("end")},
            )

    storyboard_path = project_dir / "storyboard.json"
    if storyboard_path.exists():
        for entry in read_json(storyboard_path).get("assemblies", []):
            assembly_id = entry.get("assembly_id")
            ref = _storyboard_ref(assembly_id)
            member_ids = entry.get("member_clip_ids") or entry.get("ordering") or []
            parents = [_candidate_ref(clip_id) for clip_id in member_ids if _candidate_ref(clip_id) in nodes]
            add(ref, "storyboard", assembly_id, parents, {"member_clip_ids": member_ids, "rationale": entry.get("rationale")})

    assemblies_path = project_dir / "assemblies.json"
    if assemblies_path.exists():
        for assembly in read_json(assemblies_path).get("assemblies", []):
            assembly_id = assembly.get("assembly_id")
            ref = _assembly_ref(assembly_id)
            parents = []
            storyboard_ref = _storyboard_ref(assembly_id)
            if storyboard_ref in nodes:
                parents.append(storyboard_ref)
            for clip_id in assembly.get("source_clip_ids", []):
                candidate_ref = _candidate_ref(clip_id)
                if candidate_ref in nodes and candidate_ref not in parents:
                    parents.append(candidate_ref)
            add(
                ref,
                "assembly",
                assembly_id,
                parents,
                {
                    "assembly_signature": assembly.get("assembly_signature"),
                    "renderable": assembly.get("renderable"),
                    "source_clip_ids": assembly.get("source_clip_ids"),
                },
            )

    renders_path = project_dir / "assembly_renders.json"
    if renders_path.exists():
        for render in read_json(renders_path).get("renders", []):
            assembly_id = render.get("assembly_id")
            ref = _render_ref(assembly_id)
            parents = [_assembly_ref(assembly_id)] if _assembly_ref(assembly_id) in nodes else []
            add(ref, "render", assembly_id, parents, {"status": render.get("status"), "output_path": render.get("output_path")})

    exports_path = project_dir / "exports" / "exports.json"
    if exports_path.exists():
        for export in read_json(exports_path).get("exports", []):
            assembly_id = export.get("assembly_id")
            fmt = export.get("format")
            ref = _export_ref(assembly_id, fmt)
            parents = [_assembly_ref(assembly_id)] if _assembly_ref(assembly_id) in nodes else []
            add(
                ref,
                "export",
                f"{assembly_id}:{fmt}",
                parents,
                {"path": export.get("path"), "stale": export.get("stale"), "assembly_signature": export.get("assembly_signature")},
            )

    post_queue_path = project_dir / "assembly_post_queue.json"
    if post_queue_path.exists():
        for item in read_json(post_queue_path).get("items", []):
            assembly_id = item.get("assembly_id")
            ref = _post_queue_ref(assembly_id)
            render_ref = _render_ref(assembly_id)
            assembly_ref = _assembly_ref(assembly_id)
            parent = render_ref if render_ref in nodes else (assembly_ref if assembly_ref in nodes else None)
            add(ref, "post_queue_item", assembly_id, [parent], {"status": item.get("status")})

    approvals_path = project_dir / "approvals.json"
    if approvals_path.exists():
        for approval in read_json(approvals_path).get("approvals", []):
            ref = _approval_ref(approval)
            if approval.get("kind") == "assembly":
                assembly_ref = _assembly_ref(approval.get("assembly_id"))
                parents = [assembly_ref if assembly_ref in nodes else None]
                node_id = approval.get("assembly_id")
            else:
                candidate_ref = _candidate_ref(approval.get("clip_id"))
                parents = [candidate_ref if candidate_ref in nodes else None]
                node_id = approval.get("clip_id")
            add(ref, "approval", node_id, parents, {"status": approval.get("status"), "reviewer": approval.get("reviewer")})

    return nodes


def _children_map(nodes: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {ref: [] for ref in nodes}
    for ref, node in nodes.items():
        for parent_ref in node["parents"]:
            children.setdefault(parent_ref, []).append(ref)
    return children


def list_refs(project_dir: Path) -> list[str]:
    return sorted(build_graph(project_dir).keys())


def describe_ref(project_dir: Path, ref: str) -> dict[str, Any]:
    """One node's full ancestry (nearest parent first, up to the source) and direct children."""
    nodes = build_graph(project_dir)
    if ref not in nodes:
        raise ValueError(f"Unknown lineage ref: {ref!r}. Run `lineage <project>` with no ref to list known refs.")
    children_map = _children_map(nodes)

    ancestors: list[str] = []
    seen: set[str] = set()
    frontier = list(nodes[ref]["parents"])
    while frontier:
        parent_ref = frontier.pop(0)
        if parent_ref in seen or parent_ref not in nodes:
            continue
        seen.add(parent_ref)
        ancestors.append(parent_ref)
        frontier.extend(nodes[parent_ref]["parents"])

    return {"node": nodes[ref], "ancestors": ancestors, "children": sorted(children_map.get(ref, []))}


def check_staleness(project_dir: Path) -> list[dict[str, Any]]:
    """Re-derive each approval's key/signature and each active quote's source lineage
    from the current artifacts; report anything that no longer matches. Read-only —
    nothing here changes an approval or a quote's status."""
    findings: list[dict[str, Any]] = []

    source_path = project_dir / "source.json"
    if not source_path.exists():
        return findings
    current_source_sha = read_json(source_path)["source"]["sha256"]

    clips_path = project_dir / "clips.json"
    candidates_by_id = {}
    if clips_path.exists():
        candidates_by_id = {item["clip_id"]: item for item in read_json(clips_path).get("candidates", [])}

    assemblies_path = project_dir / "assemblies.json"
    assemblies_by_id = {}
    if assemblies_path.exists():
        assemblies_by_id = {item["assembly_id"]: item for item in read_json(assemblies_path).get("assemblies", [])}

    transcript_path = project_dir / "transcript.json"
    current_transcript_hash = None
    if transcript_path.exists():
        transcript = read_json(transcript_path)
        current_transcript_hash = transcript.get("transcript_sha256") or compute_transcript_hash(transcript)

    approvals_path = project_dir / "approvals.json"
    if approvals_path.exists():
        for approval in read_json(approvals_path).get("approvals", []):
            ref = _approval_ref(approval)
            if approval.get("kind") == "assembly":
                assembly = assemblies_by_id.get(approval.get("assembly_id"))
                if assembly is None:
                    findings.append({"ref": ref, "reason": "assembly no longer exists"})
                    continue
                current_sig = assembly.get("assembly_signature") or compute_assembly_signature(assembly)
                if current_sig != approval.get("approval_key"):
                    findings.append({"ref": ref, "reason": "assembly changed since approval (signature mismatch)"})
            else:
                candidate = candidates_by_id.get(approval.get("clip_id"))
                if candidate is None:
                    findings.append({"ref": ref, "reason": "candidate no longer exists"})
                    continue
                if compute_approval_key(candidate) != approval.get("approval_key"):
                    findings.append({"ref": ref, "reason": "candidate range/text changed since approval (key mismatch)"})

    quotes_path = project_dir / "quote_ledger.json"
    if quotes_path.exists():
        for quote in read_json(quotes_path).get("quotes", []):
            if quote.get("status") in RESOLVED_QUOTE_STATUSES:
                continue
            ref = _quote_ref(quote["quote_id"])
            if quote.get("source_sha256") and quote["source_sha256"] != current_source_sha:
                findings.append({"ref": ref, "reason": "source video changed since quote was captured"})
                continue
            clip_id = quote.get("clip_candidate_id")
            if clip_id:
                candidate = candidates_by_id.get(clip_id)
                if candidate is None:
                    findings.append({"ref": ref, "reason": "source candidate no longer exists"})
                    continue
                if (
                    abs(float(candidate.get("start", 0.0)) - float(quote.get("start", 0.0))) > 1e-6
                    or abs(float(candidate.get("end", 0.0)) - float(quote.get("end", 0.0))) > 1e-6
                ):
                    findings.append({"ref": ref, "reason": "source candidate range changed since quote was captured"})
                    continue
            quote_transcript_hash = quote.get("transcript_sha256")
            if quote_transcript_hash and current_transcript_hash and quote_transcript_hash != current_transcript_hash:
                findings.append({"ref": ref, "reason": "transcript changed since quote was captured"})

    return findings
