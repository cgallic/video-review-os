from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import providers
from .approval import approve_assembly, approve_clip
from .assembly import build_assemblies
from .captions import build_assembly_captions, write_project_captions
from .clip_select import select_project_clips
from .config import VideoReviewConfig, write_example_config
from .content_export import EXPORT_FORMATS, export_ad_brief, export_brain, export_hooks, export_kai_brief, export_quotes
from .copy import draft_project_copy
from .dashboard import build_dashboard
from .dedupe import DEDUPE_DIMENSIONS, best_quotes, dedupe_library, dedupe_project
from .diarization import assign_speaker_role, diarize_project, known_speakers, speaker_role_map
from .export import export_assemblies
from .ingest import discover_videos, ingest_many, ingest_video
from .intent import INTENTS, PROFILES, filter_candidates, score_project
from .library import library_search, write_library_index
from .lineage import check_staleness, describe_ref, list_refs
from .perception import perceive_project
from .posting import create_assembly_post_queue, create_post_queue
from .production_analysis import analyze_production
from .production_review import finalize_review, initialize_review, parse_external_refs, record_review_check
from .quote import QUOTE_STATUSES, add_quote, list_quotes, set_quote_status
from .render import render_assemblies, render_project
from .scenes import extract_project_scenes
from .silence import detect_silence
from .speech import create_selection_candidate, create_speech_candidate, search_transcript, write_speech_hits
from .storyboard import propose_storyboard
from .source_ingest import PROVIDERS, ingest_source
from .tagging import tag_project
from .transcribe import transcribe_project
from .visuals import make_project_visuals
from .watcher import watch_loop


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init-config":
        write_example_config(Path(args.path))
        print(f"Wrote {args.path}")
        return 0

    config = VideoReviewConfig.from_file(Path(args.config) if args.config else None)
    # Builtin providers first, then any plugin modules/entry points this config asks for,
    # so `[perception] provider = "my-plugin"` resolves before any stage runs.
    providers.bootstrap(config)

    if args.command == "providers":
        return _print_providers(config, as_json=args.json)

    if args.command == "perceive":
        print(perceive_project(resolve_project(args.project, config), config, dry_run=args.dry_run))
        return 0

    if args.command == "scan":
        videos = discover_videos(config.paths.watch_dir)
        for video in videos:
            print(video)
        print(f"{len(videos)} video(s)")
        return 0

    if args.command == "ingest":
        paths = [Path(path) for path in args.paths]
        projects = ingest_many(paths, config)
        for project in projects:
            print(project)
        return 0

    if args.command == "ingest-source":
        try:
            project = ingest_source(
                args.source,
                config,
                provider=args.provider,
                name=args.name,
                editable_source_url=args.editable_source_url,
                descript_resolution=args.descript_resolution,
                poll_interval=args.poll_interval,
                timeout_seconds=args.timeout,
            )
        except (ValueError, RuntimeError, TimeoutError, FileNotFoundError) as error:
            print(f"ingest-source: {error}", file=sys.stderr)
            return 1
        print(project)
        print(project / "ingestion.json")
        return 0

    if args.command == "production-review":
        try:
            project = ingest_source(
                args.source,
                config,
                provider=args.provider,
                name=args.name,
                editable_source_url=args.editable_source_url,
                descript_resolution=args.descript_resolution,
                poll_interval=args.poll_interval,
                timeout_seconds=args.timeout,
            )
            initialize_review(
                project,
                profile_path=Path(args.profile) if args.profile else None,
                external_refs=parse_external_refs(args.external_ref),
                editor=args.editor,
                reviewer=args.reviewer,
            )
            analyze_production(project, config, frame_count=args.frame_count)
        except (ValueError, RuntimeError, TimeoutError, FileNotFoundError) as error:
            print(f"production-review: {error}", file=sys.stderr)
            return 1
        print(project)
        print(project / "ingestion.json")
        print(project / "production_analysis.json")
        print(project / "production_review.json")
        return 0

    if args.command == "review-analyze":
        try:
            out = analyze_production(
                resolve_project(args.project, config),
                config,
                frame_count=args.frame_count,
            )
        except (ValueError, RuntimeError, FileNotFoundError) as error:
            print(f"review-analyze: {error}", file=sys.stderr)
            return 1
        print(out)
        return 0

    if args.command == "review-init":
        try:
            refs = parse_external_refs(args.external_ref)
            out = initialize_review(
                resolve_project(args.project, config),
                profile_path=Path(args.profile) if args.profile else None,
                external_refs=refs,
                editor=args.editor,
                reviewer=args.reviewer,
            )
        except (ValueError, FileNotFoundError) as error:
            print(f"review-init: {error}", file=sys.stderr)
            return 1
        print(out)
        return 0

    if args.command == "review-check":
        try:
            out = record_review_check(
                resolve_project(args.project, config),
                args.check_id,
                args.status,
                args.reviewer,
                args.evidence,
                args.notes,
            )
        except (ValueError, FileNotFoundError) as error:
            print(f"review-check: {error}", file=sys.stderr)
            return 1
        print(out)
        return 0

    if args.command == "review-finalize":
        try:
            out = finalize_review(
                resolve_project(args.project, config),
                args.reviewer,
                profile_path=Path(args.profile) if args.profile else None,
            )
        except (ValueError, FileNotFoundError) as error:
            print(f"review-finalize: {error}", file=sys.stderr)
            return 1
        print(out)
        return 0

    if args.command == "transcribe":
        print(transcribe_project(resolve_project(args.project, config), config))
        return 0

    if args.command == "select-clips":
        print(select_project_clips(resolve_project(args.project, config), config))
        return 0

    if args.command == "speech-search":
        project = resolve_project(args.project, config)
        try:
            matches = search_transcript(project, args.query, speaker=args.speaker, speaker_role=args.speaker_role)
        except ValueError as error:
            print(f"speech-search: {error}", file=sys.stderr)
            return 1
        hits_path = write_speech_hits(project, args.query, matches, speaker=args.speaker, speaker_role=args.speaker_role)
        for idx, match in enumerate(matches, start=1):
            speaker_bits = "  ".join(
                bit
                for bit in (
                    f"speaker={match['speaker_id']}" if match.get("speaker_id") else "",
                    f"role={match['speaker_role']}" if match.get("speaker_role") else "",
                )
                if bit
            )
            suffix = f"  [{speaker_bits}]" if speaker_bits else ""
            print(f"speech-hit-{idx:03d}  {match['start']:.3f}-{match['end']:.3f}  {match['text']}{suffix}")
        print(f"{len(matches)} match(es)")
        print(hits_path)
        return 0

    if args.command == "speech-clip":
        margin_before = args.margin_before if args.margin_before is not None else args.margin
        margin_after = args.margin_after if args.margin_after is not None else args.margin
        if bool(args.query) == bool(args.words):
            print("speech-clip: provide exactly one of a phrase query or --words START:END", file=sys.stderr)
            return 1
        try:
            if args.words:
                start_word, sep, end_word = args.words.partition(":")
                if not sep:
                    raise ValueError(f"--words expects START:END, got: {args.words!r}")
                candidate = create_selection_candidate(
                    resolve_project(args.project, config),
                    config,
                    int(start_word),
                    int(end_word),
                    margin_before=margin_before,
                    margin_after=margin_after,
                )
            else:
                candidate = create_speech_candidate(
                    resolve_project(args.project, config),
                    config,
                    args.query,
                    margin_before=margin_before,
                    margin_after=margin_after,
                    hit_index=args.hit,
                    speaker=args.speaker,
                    speaker_role=args.speaker_role,
                )
        except ValueError as error:
            print(f"speech-clip: {error}", file=sys.stderr)
            return 1
        print(f"{candidate['clip_id']}  {candidate['start']:.3f}-{candidate['end']:.3f}  {candidate['decision']}")
        return 0

    if args.command == "diarize":
        print(diarize_project(resolve_project(args.project, config), config))
        return 0

    if args.command == "speakers":
        project = resolve_project(args.project, config)
        from .utils import read_json as _read_json

        transcript_path = project / "transcript.json"
        transcript = _read_json(transcript_path) if transcript_path.exists() else {}
        speakers = transcript.get("diarization", {}).get("speakers") or known_speakers(transcript)
        roles = speaker_role_map(project)
        if not speakers:
            print("No diarized speakers. Run `diarize` first (requires a diarization provider).")
        for speaker_id in speakers:
            role = roles.get(speaker_id, "(unassigned)")
            print(f"{speaker_id}  role={role}")
        return 0

    if args.command == "assign-speaker":
        try:
            path = assign_speaker_role(
                resolve_project(args.project, config), args.speaker_id, args.role, label=args.label
            )
        except ValueError as error:
            print(f"assign-speaker: {error}", file=sys.stderr)
            return 1
        print(path)
        return 0

    if args.command == "library":
        if args.library_command == "speech-search":
            try:
                results = library_search(
                    config,
                    args.query,
                    project=args.project,
                    min_score=args.min_score,
                    speaker=args.speaker,
                    speaker_role=args.speaker_role,
                )
            except ValueError as error:
                print(f"library speech-search: {error}", file=sys.stderr)
                return 1
            for result in results:
                print(f"{result['ref']}  {result['text']}")
            print(f"{len(results)} match(es)")
            return 0
        if args.library_command == "index":
            print(write_library_index(config))
            return 0
        if args.library_command == "dedupe":
            report = dedupe_library(config, by=args.by, apply=not args.dry_run)
            _print_dedupe_report(report, dry_run=args.dry_run)
            return 0
        if args.library_command == "best-quote":
            try:
                results = best_quotes(config, args.query, limit=args.limit, by=args.by)
            except ValueError as error:
                print(f"library best-quote: {error}", file=sys.stderr)
                return 1
            for result in results:
                print(f"{result['ref']}  {result['text']}")
            print(f"{len(results)} result(s)")
            return 0
        print("usage: video-review-os library {speech-search,index,dedupe,best-quote} ...", file=sys.stderr)
        return 1

    if args.command == "dedupe":
        project_dir = resolve_project(args.project, config)
        report = dedupe_project(project_dir, by=args.by, apply=not args.dry_run)
        _print_dedupe_report(report, dry_run=args.dry_run)
        return 0

    if args.command == "lineage":
        project_dir = resolve_project(args.project, config)
        if args.stale:
            findings = check_staleness(project_dir)
            for finding in findings:
                print(f"{finding['ref']}  {finding['reason']}")
            print(f"{len(findings)} stale finding(s)")
            return 0
        if args.ref is None:
            for ref in list_refs(project_dir):
                print(ref)
            return 0
        try:
            result = describe_ref(project_dir, args.ref)
        except ValueError as error:
            print(f"lineage: {error}", file=sys.stderr)
            return 1
        node = result["node"]
        print(f"{node['ref']}  ({node['kind']})")
        for key, value in node["meta"].items():
            if value is not None:
                print(f"  {key}: {value}")
        print("ancestors:")
        for ancestor in result["ancestors"]:
            print(f"  {ancestor}")
        print("children:")
        for child in result["children"]:
            print(f"  {child}")
        return 0

    if args.command == "quote":
        if args.quote_command is None:
            print("usage: video-review-os quote {add,status,list} ...", file=sys.stderr)
            return 1
        project_dir = resolve_project(args.project, config)
        if args.quote_command == "add":
            words = None
            if args.words:
                start_word, sep, end_word = args.words.partition(":")
                if not sep:
                    print("quote add: --words expects START:END", file=sys.stderr)
                    return 1
                words = (int(start_word), int(end_word))
            try:
                quote = add_quote(
                    project_dir,
                    query=args.query,
                    hit_index=args.hit,
                    words=words,
                    from_candidate=args.from_candidate,
                    start=args.start,
                    end=args.end,
                    text=args.text,
                    tags=args.tags,
                    speaker=args.speaker,
                    speaker_role=args.speaker_role,
                )
            except ValueError as error:
                print(f"quote add: {error}", file=sys.stderr)
                return 1
            print(f"{quote['quote_id']}  {quote['start']:.3f}-{quote['end']:.3f}  {quote['status']}  {quote['text']}")
            return 0
        if args.quote_command == "status":
            try:
                quote = set_quote_status(
                    project_dir, args.quote_id, args.status, note=args.note, superseded_by=args.superseded_by
                )
            except ValueError as error:
                print(f"quote status: {error}", file=sys.stderr)
                return 1
            print(f"{quote['quote_id']}  {quote['status']}")
            return 0
        if args.quote_command == "list":
            quotes = list_quotes(project_dir, status=args.status, tag=args.tag)
            for quote in quotes:
                print(f"{quote['quote_id']}  {quote['status']}  {quote['start']:.3f}-{quote['end']:.3f}  {quote['text']}")
            print(f"{len(quotes)} quote(s)")
            return 0
        print("usage: video-review-os quote {add,status,list} ...", file=sys.stderr)
        return 1

    if args.command == "score":
        from .utils import read_json as _read_json

        project_dir = resolve_project(args.project, config)
        try:
            score_project(project_dir, args.profile)
        except (ValueError, FileNotFoundError) as error:
            print(f"score: {error}", file=sys.stderr)
            return 1
        doc = _read_json(project_dir / "clips.json")
        candidates = filter_candidates(doc, intent=args.intent, profile=args.profile, min_score=args.min_score)
        for candidate in candidates:
            result = candidate["profile_scores"][args.profile]
            print(
                f"{candidate['clip_id']}  intent={candidate['intent']}({candidate['intent_confidence']:.2f})  "
                f"{args.profile}={result['score']:.1f}  decision={candidate['decision']}"
            )
        print(f"{len(candidates)}/{len(doc.get('candidates', []))} candidate(s)")
        return 0

    if args.command == "draft-copy":
        print(draft_project_copy(resolve_project(args.project, config), config))
        return 0

    if args.command == "tag":
        print(tag_project(resolve_project(args.project, config), config))
        return 0

    if args.command == "captions":
        print(write_project_captions(resolve_project(args.project, config), config))
        return 0

    if args.command == "scenes":
        print(
            extract_project_scenes(
                resolve_project(args.project, config),
                config,
                dry_run=args.dry_run,
                strict=args.strict,
            )
        )
        return 0

    if args.command == "silence":
        print(detect_silence(resolve_project(args.project, config), config))
        return 0

    if args.command == "visuals":
        print(make_project_visuals(resolve_project(args.project, config), config, dry_run=args.dry_run))
        return 0

    if args.command == "storyboard":
        print(propose_storyboard(resolve_project(args.project, config), config))
        return 0

    if args.command == "assemble":
        print(build_assemblies(resolve_project(args.project, config), config))
        return 0

    if args.command == "assembly-captions":
        print(build_assembly_captions(resolve_project(args.project, config), config))
        return 0

    if args.command in {"export-otio", "export-edl"}:
        fmt = "otio" if args.command == "export-otio" else "edl"
        project_dir = resolve_project(args.project, config)
        manifest_path = export_assemblies(project_dir, config, [fmt], assembly_id=args.assembly)
        from .utils import read_json as _read_json

        manifest = _read_json(manifest_path)
        for entry in manifest.get("exports", []):
            if entry.get("format") != fmt or entry.get("stale"):
                continue
            if args.assembly is not None and entry.get("assembly_id") != args.assembly:
                continue
            print(entry["path"])
        print(manifest_path)
        return 0

    if args.command in {"export-quotes", "export-hooks"}:
        project_dir = resolve_project(args.project, config)
        exporter = export_quotes if args.command == "export-quotes" else export_hooks
        try:
            print(exporter(project_dir, fmt=args.format))
        except ValueError as error:
            print(f"{args.command}: {error}", file=sys.stderr)
            return 1
        return 0

    if args.command == "export-ad-brief":
        print(export_ad_brief(resolve_project(args.project, config)))
        return 0

    if args.command == "export-brain":
        print(export_brain(resolve_project(args.project, config)))
        return 0

    if args.command == "export-kai-brief":
        print(export_kai_brief(resolve_project(args.project, config)))
        return 0

    if args.command == "render-assemblies":
        print(
            render_assemblies(
                resolve_project(args.project, config),
                config,
                dry_run=args.dry_run,
                burn_captions=args.burn_captions,
            )
        )
        return 0

    if args.command == "render":
        include = tuple(args.include or config.render.default_decisions)
        print(
            render_project(
                resolve_project(args.project, config),
                config,
                include,
                args.dry_run,
                burn_captions=args.burn_captions,
            )
        )
        return 0

    if args.command == "post-queue":
        print(
            create_post_queue(
                resolve_project(args.project, config),
                platform=args.platform,
                include_unapproved=args.include_unapproved,
            )
        )
        return 0

    if args.command == "assembly-post-queue":
        print(
            create_assembly_post_queue(
                resolve_project(args.project, config),
                platform=args.platform,
                include_unapproved=args.include_unapproved,
            )
        )
        return 0

    if args.command == "approve-assembly":
        print(
            approve_assembly(
                resolve_project(args.project, config),
                args.assembly_id,
                args.reviewer,
                args.notes,
            )
        )
        return 0

    if args.command == "edit-assembly":
        # Self-contained on purpose (local imports): other workstreams touch cli.py too.
        import json as _json

        from .edits import add_assembly_edit, clear_assembly_edits, edits_for_assembly, edits_path, load_assembly_edits

        project_dir = resolve_project(args.project, config)
        if args.clear:
            clear_assembly_edits(project_dir, args.assembly_id)
            print(f"Cleared all edits for {args.assembly_id}")
        wrote = args.clear
        for spec in args.nudge_in or []:
            uid, value = _split_edit_spec(spec, "--nudge-in", "UID:DELTA")
            add_assembly_edit(project_dir, args.assembly_id, uid, "nudge_in", delta=float(value), note=args.note)
            wrote = True
        for spec in args.nudge_out or []:
            uid, value = _split_edit_spec(spec, "--nudge-out", "UID:DELTA")
            add_assembly_edit(project_dir, args.assembly_id, uid, "nudge_out", delta=float(value), note=args.note)
            wrote = True
        for uid in args.drop or []:
            add_assembly_edit(project_dir, args.assembly_id, uid, "drop", note=args.note)
            wrote = True
        for spec in args.move or []:
            uid, value = _split_edit_spec(spec, "--move", "UID:POS")
            add_assembly_edit(project_dir, args.assembly_id, uid, "move", to_position=int(value), note=args.note)
            wrote = True
        for spec in args.card_text or []:
            uid, value = _split_edit_spec(spec, "--card-text", "UID:TEXT")
            add_assembly_edit(project_dir, args.assembly_id, uid, "set_card_text", text=value, note=args.note)
            wrote = True
        if args.list_edits:
            edits_doc = load_assembly_edits(project_dir)
            for edit in edits_for_assembly(edits_doc, args.assembly_id):
                print(_json.dumps(edit, sort_keys=True))
        if wrote:
            print(edits_path(project_dir))
            print("Edits recorded. Re-run `assemble` (then re-render) to apply them; stale approvals invalidate automatically.")
        return 0

    if args.command == "dashboard":
        projects = [resolve_project(project, config) for project in args.projects] if args.projects else None
        json_path, html_path = build_dashboard(config, projects)
        print(json_path)
        print(html_path)
        return 0

    if args.command == "approve":
        print(approve_clip(resolve_project(args.project, config), args.clip_id, args.reviewer, args.notes))
        return 0

    if args.command == "run-once":
        projects = run_once(
            config,
            render=args.render,
            burn_captions=args.burn_captions,
            scenes=not args.no_scenes,
            visuals=not args.no_visuals,
            assemble=not args.no_assemble,
            post_queue=args.post_queue,
            perception=not args.no_perception,
        )
        json_path, html_path = build_dashboard(config, projects)
        for project in projects:
            print(project)
        print(json_path)
        print(html_path)
        return 0

    if args.command == "watch":
        watch_loop(
            config,
            interval=args.interval,
            render=args.render,
            burn_captions=args.burn_captions,
            scenes=not args.no_scenes,
            visuals=not args.no_visuals,
            assemble=not args.no_assemble,
            post_queue=args.post_queue,
            perception=not args.no_perception,
        )
        return 0

    if args.command == "serve":
        from .serve import serve_dashboard

        serve_dashboard(
            config,
            host=args.host,
            port=args.port,
            interval=args.interval,
            render=args.render,
            burn_captions=args.burn_captions,
            scenes=not args.no_scenes,
            visuals=not args.no_visuals,
            assemble=not args.no_assemble,
            post_queue=args.post_queue,
            perception=not args.no_perception,
        )
        return 0

    parser.print_help()
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-review-os",
        description="Local-first raw video review pipeline. Default behavior is review-only.",
    )
    parser.add_argument("--config", help="Path to config.toml")
    sub = parser.add_subparsers(dest="command")

    init = sub.add_parser("init-config", help="Write an example config.toml")
    init.add_argument("--path", default="config.toml")

    sub.add_parser("scan", help="List videos in the configured watch folder")

    ingest = sub.add_parser("ingest", help="Create project folders for source videos")
    ingest.add_argument("paths", nargs="+")

    ingest_source_parser = sub.add_parser(
        "ingest-source",
        help="Ingest local, HTTP, Google Drive, or Descript media into the same normalized project format",
    )
    ingest_source_parser.add_argument("source")
    ingest_source_parser.add_argument("--provider", choices=list(PROVIDERS), default="auto")
    ingest_source_parser.add_argument("--name", default=None, help="Filename to use for a downloaded source")
    ingest_source_parser.add_argument(
        "--editable-source-url",
        default=None,
        help="Optional editor/project URL retained as provenance for a local or remote export",
    )
    ingest_source_parser.add_argument(
        "--descript-resolution",
        choices=["480p", "720p", "1080p", "1440p", "4K"],
        default="1080p",
    )
    ingest_source_parser.add_argument("--poll-interval", type=float, default=2.0)
    ingest_source_parser.add_argument("--timeout", type=float, default=900.0)

    production_review = sub.add_parser(
        "production-review",
        help="Ingest a source, run technical analysis, and initialize the human production-review gate",
    )
    production_review.add_argument("source")
    production_review.add_argument("--provider", choices=list(PROVIDERS), default="auto")
    production_review.add_argument("--name", default=None)
    production_review.add_argument("--editable-source-url", default=None)
    production_review.add_argument(
        "--descript-resolution",
        choices=["480p", "720p", "1080p", "1440p", "4K"],
        default="1080p",
    )
    production_review.add_argument("--poll-interval", type=float, default=2.0)
    production_review.add_argument("--timeout", type=float, default=900.0)
    production_review.add_argument("--profile", default=None)
    production_review.add_argument("--external-ref", action="append", default=[], metavar="KEY=VALUE")
    production_review.add_argument("--editor", default=None)
    production_review.add_argument("--reviewer", default=None)
    production_review.add_argument("--frame-count", type=int, default=12)

    review_init = sub.add_parser("review-init", help="Initialize an evidence-backed production review")
    review_init.add_argument("project")
    review_init.add_argument("--profile", default=None, help="Optional review_profile.v1 JSON")
    review_init.add_argument("--external-ref", action="append", default=[], metavar="KEY=VALUE")
    review_init.add_argument("--editor", default=None)
    review_init.add_argument("--reviewer", default=None)

    review_analyze = sub.add_parser(
        "review-analyze",
        help="Run technical analysis and prepare timestamped/frame evidence for a production review",
    )
    review_analyze.add_argument("project")
    review_analyze.add_argument("--frame-count", type=int, default=12)

    review_check = sub.add_parser("review-check", help="Record one evidence-backed production review result")
    review_check.add_argument("project")
    review_check.add_argument("check_id")
    review_check.add_argument("status", choices=["pass", "fail"])
    review_check.add_argument("--reviewer", required=True)
    review_check.add_argument("--evidence", action="append", default=[], required=True)
    review_check.add_argument("--notes", default="")

    review_finalize = sub.add_parser(
        "review-finalize",
        help="Approve a production review only when every configured check passes",
    )
    review_finalize.add_argument("project")
    review_finalize.add_argument("--reviewer", required=True)
    review_finalize.add_argument("--profile", default=None)

    transcribe = sub.add_parser("transcribe", help="Create transcript.json for a project")
    transcribe.add_argument("project")

    select = sub.add_parser("select-clips", help="Create clips.json with quality gate decisions")
    select.add_argument("project")

    speech_search = sub.add_parser("speech-search", help="Find a spoken phrase in the transcript; writes speech_hits.json")
    speech_search.add_argument("project")
    speech_search.add_argument("query")
    speech_search.add_argument("--speaker", default=None, help="Restrict to a diarized speaker id (e.g. speaker_2)")
    speech_search.add_argument(
        "--speaker-role", default=None, help="Restrict to a speaker role assigned via `assign-speaker`"
    )

    speech_clip = sub.add_parser(
        "speech-clip", help="Create a quality-gated clip candidate from a spoken phrase (reject never renders)"
    )
    speech_clip.add_argument("project")
    speech_clip.add_argument("query", nargs="?", default=None)
    speech_clip.add_argument(
        "--words",
        default=None,
        metavar="START:END",
        help="Create from an explicit inclusive transcript word-index range instead of a phrase query",
    )
    speech_clip.add_argument("--margin", type=float, default=0.4, help="Lead and trail margin seconds around the phrase")
    speech_clip.add_argument("--margin-before", type=float, default=None, help="Lead margin seconds (overrides --margin)")
    speech_clip.add_argument("--margin-after", type=float, default=None, help="Trail margin seconds (overrides --margin)")
    speech_clip.add_argument("--hit", type=int, default=0, help="0-based index into the speech hits to use")
    speech_clip.add_argument(
        "--speaker", default=None, help="Restrict phrase hits to a diarized speaker id (e.g. speaker_2)"
    )
    speech_clip.add_argument(
        "--speaker-role", default=None, help="Restrict phrase hits to a speaker role assigned via `assign-speaker`"
    )

    diarize = sub.add_parser(
        "diarize", help="Assign speaker ids to transcript words via the configured diarization provider (optional)"
    )
    diarize.add_argument("project")

    speakers = sub.add_parser("speakers", help="List diarized speaker ids and their assigned roles")
    speakers.add_argument("project")

    assign_speaker = sub.add_parser(
        "assign-speaker", help="Manually assign or correct the role for a diarized speaker id"
    )
    assign_speaker.add_argument("project")
    assign_speaker.add_argument("speaker_id")
    assign_speaker.add_argument("role", help="Free-text role, e.g. customer, founder, agent, host")
    assign_speaker.add_argument("--label", default=None, help="Optional human-readable name for this speaker")

    library = sub.add_parser(
        "library", help="Archive-wide commands across every ingested project (read-only)"
    )
    library_sub = library.add_subparsers(dest="library_command")

    library_search_cmd = library_sub.add_parser(
        "speech-search", help="Search a spoken phrase across every project's transcript"
    )
    library_search_cmd.add_argument("query")
    library_search_cmd.add_argument("--project", default=None, help="Restrict to a single project id")
    library_search_cmd.add_argument(
        "--min-score", type=float, default=None, help="Minimum transcript word-confidence, 0-100"
    )
    library_search_cmd.add_argument("--speaker", default=None, help="Restrict to a diarized speaker id")
    library_search_cmd.add_argument("--speaker-role", default=None, help="Restrict to an assigned speaker role")

    library_sub.add_parser("index", help="Write library/index.json: a per-project transcript summary")

    library_dedupe_cmd = library_sub.add_parser(
        "dedupe", help="Find near-duplicate quotes across every project and mark weaker ones superseded"
    )
    library_dedupe_cmd.add_argument("--by", choices=list(DEDUPE_DIMENSIONS), default="both")
    library_dedupe_cmd.add_argument(
        "--dry-run", action="store_true", help="Report duplicate groups without changing any quote status"
    )

    library_best_quote_cmd = library_sub.add_parser(
        "best-quote", help="Search, dedupe, and rank the strongest source-backed moments for a topic"
    )
    library_best_quote_cmd.add_argument("query")
    library_best_quote_cmd.add_argument("--limit", type=int, default=10, help="Max results, clamped to 1-10")
    library_best_quote_cmd.add_argument("--by", choices=list(DEDUPE_DIMENSIONS), default="both")

    dedupe_cmd = sub.add_parser(
        "dedupe", help="Find near-duplicate quotes in one project and mark weaker ones superseded (never deletes)"
    )
    dedupe_cmd.add_argument("project")
    dedupe_cmd.add_argument("--by", choices=list(DEDUPE_DIMENSIONS), default="both")
    dedupe_cmd.add_argument(
        "--dry-run", action="store_true", help="Report duplicate groups without changing any quote status"
    )

    lineage_cmd = sub.add_parser(
        "lineage", help="Show an artifact's ancestry/children, or a staleness report (source_video -> ... -> post_queue_item)"
    )
    lineage_cmd.add_argument("project")
    lineage_cmd.add_argument(
        "ref", nargs="?", default=None, help="A lineage ref, e.g. candidate:clip-001. Omit to list known refs."
    )
    lineage_cmd.add_argument(
        "--stale",
        action="store_true",
        help="Report approvals/quotes whose source lineage no longer matches the current artifacts",
    )

    quote_parser = sub.add_parser(
        "quote", help="Reusable, source-backed proof assets: hooks, testimonials, objection answers"
    )
    quote_sub = quote_parser.add_subparsers(dest="quote_command")

    quote_add = quote_sub.add_parser(
        "add",
        help="Add a quote from a search hit, transcript selection, existing candidate, or manual range",
    )
    quote_add.add_argument("project")
    quote_add.add_argument("--query", default=None, help="Create from a transcript phrase search hit")
    quote_add.add_argument("--hit", type=int, default=0, help="0-based index into --query matches")
    quote_add.add_argument(
        "--words", default=None, metavar="START:END", help="Create from an explicit transcript word-index range"
    )
    quote_add.add_argument(
        "--from-candidate", default=None, metavar="CLIP_ID", help="Create from an existing clip candidate"
    )
    quote_add.add_argument("--start", type=float, default=None, help="Manual range start seconds")
    quote_add.add_argument("--end", type=float, default=None, help="Manual range end seconds")
    quote_add.add_argument("--text", default=None, help="Manual range quote text (required with --start/--end)")
    quote_add.add_argument(
        "--tag", action="append", dest="tags", default=None, help="Repeatable, e.g. --tag testimonial --tag booking"
    )
    quote_add.add_argument("--speaker", default=None, help="Restrict --query hits to a diarized speaker id")
    quote_add.add_argument("--speaker-role", default=None, help="Restrict --query hits to an assigned speaker role")

    quote_status_cmd = quote_sub.add_parser("status", help="Change a quote's status")
    quote_status_cmd.add_argument("project")
    quote_status_cmd.add_argument("quote_id")
    quote_status_cmd.add_argument("status", choices=list(QUOTE_STATUSES))
    quote_status_cmd.add_argument("--note", default=None)
    quote_status_cmd.add_argument(
        "--superseded-by", default=None, metavar="QUOTE_ID", help="Required when status is superseded"
    )

    quote_list_cmd = quote_sub.add_parser("list", help="List quotes, optionally filtered")
    quote_list_cmd.add_argument("project")
    quote_list_cmd.add_argument("--status", default=None, choices=list(QUOTE_STATUSES))
    quote_list_cmd.add_argument("--tag", default=None)

    score = sub.add_parser(
        "score",
        help="Classify candidate intent and score against a platform/use-case profile "
        "(additive; never changes quality gate decisions)",
    )
    score.add_argument("project")
    score.add_argument("--profile", required=True, choices=list(PROFILES))
    score.add_argument("--intent", default=None, choices=list(INTENTS), help="Only print candidates with this intent")
    score.add_argument(
        "--min-score", type=float, default=None, help="Only print candidates scoring at or above this (0-100)"
    )

    draft = sub.add_parser("draft-copy", help="Create draft copy sidecars")
    draft.add_argument("project")

    tag = sub.add_parser("tag", help="Write a content tag record (event/performer/venue/energy/orientation/bucket)")
    tag.add_argument("project")

    captions = sub.add_parser("captions", help="Write SRT/VTT caption sidecars for visible candidates")
    captions.add_argument("project")

    providers_cmd = sub.add_parser(
        "providers", help="List every capability and the providers currently selectable for it"
    )
    providers_cmd.add_argument("--json", action="store_true", help="Print the raw catalogue")

    perceive = sub.add_parser(
        "perceive",
        help="Write perception.json: per-clip visual attributes and a subject-aware reframe window",
    )
    perceive.add_argument("project")
    perceive.add_argument(
        "--dry-run", action="store_true", help="Plan without decoding frames or calling a provider"
    )

    scenes = sub.add_parser("scenes", help="Extract representative frame images for clip review")
    scenes.add_argument("project")
    scenes.add_argument("--dry-run", action="store_true", help="Plan frame timestamps without calling ffmpeg")
    scenes.add_argument("--strict", action="store_true", help="Fail when frame extraction fails")

    visuals = sub.add_parser("visuals", help="Make SVG thumbnail and scene-card drafts from extracted frames")
    visuals.add_argument("project")
    visuals.add_argument("--dry-run", action="store_true")

    silence = sub.add_parser("silence", help="Detect audio dead-air (silencedetect) for the assembly layer to drop")
    silence.add_argument("project")

    storyboard = sub.add_parser("storyboard", help="Propose how clips become assemblies (repair/combine/reorder)")
    storyboard.add_argument("project")

    assemble = sub.add_parser("assemble", help="Resolve the storyboard into concrete multi-range edit drafts")
    assemble.add_argument("project")

    assembly_captions = sub.add_parser(
        "assembly-captions", help="Caption the assembled timeline (full sidecar + per-segment SRTs for burn-in)"
    )
    assembly_captions.add_argument("project")

    export_otio_cmd = sub.add_parser(
        "export-otio", help="Export renderable assemblies as OpenTimelineIO (.otio) timelines (interchange only)"
    )
    export_otio_cmd.add_argument("project")
    export_otio_cmd.add_argument("--assembly", default=None, help="Export only this assembly id")

    export_edl_cmd = sub.add_parser(
        "export-edl", help="Export renderable assemblies as CMX3600 EDLs (interchange only)"
    )
    export_edl_cmd.add_argument("project")
    export_edl_cmd.add_argument("--assembly", default=None, help="Export only this assembly id")

    export_quotes_cmd = sub.add_parser(
        "export-quotes", help="Export approved/used quotes as evidence-backed content (local file only, never publishes)"
    )
    export_quotes_cmd.add_argument("project")
    export_quotes_cmd.add_argument("--format", choices=list(EXPORT_FORMATS), default="markdown")

    export_hooks_cmd = sub.add_parser(
        "export-hooks", help="Export hook-intent evidence-backed content (local file only, never publishes)"
    )
    export_hooks_cmd.add_argument("project")
    export_hooks_cmd.add_argument("--format", choices=list(EXPORT_FORMATS), default="markdown")

    export_ad_brief_cmd = sub.add_parser(
        "export-ad-brief", help="Export a creative ad brief grouped by intent (local file only, markdown)"
    )
    export_ad_brief_cmd.add_argument("project")

    export_brain_cmd = sub.add_parser(
        "export-brain", help="Export a machine-readable evidence bundle for Brain (local file only, JSON)"
    )
    export_brain_cmd.add_argument("project")

    export_kai_brief_cmd = sub.add_parser(
        "export-kai-brief", help="Export a content brief for Kai CMO workflows (local file only, markdown)"
    )
    export_kai_brief_cmd.add_argument("project")

    render_assemblies_cmd = sub.add_parser(
        "render-assemblies", help="Render the auto-generated assembly drafts (reject never renders)"
    )
    render_assemblies_cmd.add_argument("project")
    render_assemblies_cmd.add_argument("--dry-run", action="store_true")
    render_assemblies_cmd.add_argument(
        "--burn-captions", action="store_true", help="Burn captions onto the assembled draft"
    )

    render = sub.add_parser("render", help="Render single-clip MP4 drafts for allowed decisions (legacy path)")
    render.add_argument("project")
    render.add_argument(
        "--include",
        action="append",
        choices=["keep", "trim", "review"],
        help="Decision to render. Defaults to keep only. Reject never renders.",
    )
    render.add_argument("--dry-run", action="store_true")
    render.add_argument("--burn-captions", action="store_true", help="Burn existing SRT sidecars into MP4 renders")

    post_queue = sub.add_parser("post-queue", help="Create a manual post queue for approved rendered clips")
    post_queue.add_argument("project")
    post_queue.add_argument("--platform", default="generic")
    post_queue.add_argument("--include-unapproved", action="store_true", help="Include blocked items for review")

    assembly_post_queue = sub.add_parser(
        "assembly-post-queue", help="Create a manual post queue for approved rendered assemblies"
    )
    assembly_post_queue.add_argument("project")
    assembly_post_queue.add_argument("--platform", default="generic")
    assembly_post_queue.add_argument(
        "--include-unapproved", action="store_true", help="Include blocked items for review"
    )

    approve_assembly_cmd = sub.add_parser("approve-assembly", help="Approve an assembly signature for local review state")
    approve_assembly_cmd.add_argument("project")
    approve_assembly_cmd.add_argument("assembly_id")
    approve_assembly_cmd.add_argument("--reviewer", default="local-reviewer")
    approve_assembly_cmd.add_argument("--notes", default="")

    edit_assembly = sub.add_parser(
        "edit-assembly",
        help="Record human edit ops for an assembly (nudge/drop/move/card text); re-run `assemble` to apply",
    )
    edit_assembly.add_argument("project")
    edit_assembly.add_argument("assembly_id")
    edit_assembly.add_argument(
        "--nudge-in", action="append", metavar="UID:DELTA", help="Move a source segment's start by DELTA seconds"
    )
    edit_assembly.add_argument(
        "--nudge-out", action="append", metavar="UID:DELTA", help="Move a source segment's end by DELTA seconds"
    )
    edit_assembly.add_argument("--drop", action="append", metavar="UID", help="Drop the segment with this uid")
    edit_assembly.add_argument(
        "--move", action="append", metavar="UID:POS", help="Move the segment to position POS (0-based)"
    )
    edit_assembly.add_argument(
        "--card-text", action="append", dest="card_text", metavar="UID:TEXT", help="Replace a card segment's text"
    )
    edit_assembly.add_argument("--clear", action="store_true", help="Remove all recorded edits for this assembly first")
    edit_assembly.add_argument(
        "--list", action="store_true", dest="list_edits", help="Print the recorded edits for this assembly"
    )
    edit_assembly.add_argument("--note", default="", help="Optional note stored with each edit added by this call")

    dashboard = sub.add_parser("dashboard", help="Build static dashboard JSON and HTML")
    dashboard.add_argument("projects", nargs="*")

    approve = sub.add_parser("approve", help="Approve a clip signature for local review state")
    approve.add_argument("project")
    approve.add_argument("clip_id")
    approve.add_argument("--reviewer", default="local-reviewer")
    approve.add_argument("--notes", default="")

    run_once_cmd = sub.add_parser("run-once", help="Scan watch folder and run review artifacts once")
    run_once_cmd.add_argument("--render", action="store_true", help="Render the auto-generated assembly drafts")
    run_once_cmd.add_argument("--burn-captions", action="store_true", help="Burn captions onto rendered assemblies")
    run_once_cmd.add_argument("--no-scenes", action="store_true", help="Skip representative frame extraction")
    run_once_cmd.add_argument("--no-perception", action="store_true", help="Skip visual perception analysis")
    run_once_cmd.add_argument("--no-visuals", action="store_true", help="Skip thumbnail and scene-card draft generation")
    run_once_cmd.add_argument("--no-assemble", action="store_true", help="Skip storyboard and assembly generation")
    run_once_cmd.add_argument("--post-queue", action="store_true", help="Write a manual assembly post queue artifact")

    watch = sub.add_parser(
        "watch",
        help="Poll the watch folder for new videos/folders and process only new arrivals",
    )
    watch.add_argument("--interval", type=int, default=30, help="Scan interval in seconds (default 30)")
    watch.add_argument("--render", action="store_true", help="Render the auto-generated assembly drafts")
    watch.add_argument("--burn-captions", action="store_true", help="Burn captions onto rendered assemblies")
    watch.add_argument("--no-scenes", action="store_true", help="Skip representative frame extraction")
    watch.add_argument("--no-perception", action="store_true", help="Skip visual perception analysis")
    watch.add_argument("--no-visuals", action="store_true", help="Skip thumbnail and scene-card draft generation")
    watch.add_argument("--no-assemble", action="store_true", help="Skip storyboard and assembly generation")
    watch.add_argument("--post-queue", action="store_true", help="Write a manual assembly post queue artifact")

    serve = sub.add_parser(
        "serve",
        help="Start an HTTP dashboard server + file-drop watcher. Drop videos into the watch folder to begin.",
    )
    # Localhost by default: the served dashboard can now mutate review state
    # (approvals, edits, clip creation), so exposing it beyond the machine is opt-in.
    serve.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1; use 0.0.0.0 to expose)")
    serve.add_argument("--port", type=int, default=8080, help="HTTP port (default 8080)")
    serve.add_argument("--interval", type=int, default=30, help="Watcher scan interval in seconds (default 30)")
    serve.add_argument("--render", action="store_true", help="Render assembly drafts for new videos")
    serve.add_argument("--burn-captions", action="store_true", help="Burn captions onto rendered assemblies")
    serve.add_argument("--no-scenes", action="store_true", help="Skip frame extraction")
    serve.add_argument("--no-perception", action="store_true", help="Skip visual perception analysis")
    serve.add_argument("--no-visuals", action="store_true", help="Skip thumbnail and scene-card generation")
    serve.add_argument("--no-assemble", action="store_true", help="Skip storyboard and assembly generation")
    serve.add_argument("--post-queue", action="store_true", help="Write a manual assembly post queue artifact")

    return parser


def run_once(
    config: VideoReviewConfig,
    *,
    render: bool = False,
    burn_captions: bool = False,
    scenes: bool = True,
    visuals: bool = True,
    assemble: bool = True,
    post_queue: bool = False,
    perception: bool = True,
) -> list[Path]:
    videos = discover_videos(config.paths.watch_dir)
    projects = [ingest_video(video, config) for video in videos]
    for project in projects:
        transcribe_project(project, config)
        select_project_clips(project, config)
        # Scenes before perception (a vision provider reads those stills), and both
        # before tagging so tags.json carries the visual attributes in one pass.
        if scenes:
            extract_project_scenes(project, config)
        if perception:
            perceive_project(project, config)
        tag_project(project, config)
        draft_project_copy(project, config)
        write_project_captions(project, config)
        if visuals:
            make_project_visuals(project, config)
        if assemble:
            detect_silence(project, config)
            propose_storyboard(project, config)
            build_assemblies(project, config)
            build_assembly_captions(project, config)
            if render:
                render_assemblies(project, config, burn_captions=burn_captions)
        if post_queue:
            create_assembly_post_queue(project)
    return projects


def _print_providers(config: VideoReviewConfig, *, as_json: bool = False) -> int:
    """Show what is selectable, where it came from, and which one this config picks."""
    catalogue = providers.catalogue()
    if as_json:
        import json

        print(json.dumps(catalogue, indent=2, sort_keys=True))
        return 0

    selected = {
        "transcription": config.transcription.provider,
        "diarization": config.diarization.provider,
        "copy": config.copy.provider,
        "tagging": config.tagging.provider,
        "storyboard": config.storyboard.provider,
        "perception": config.perception.provider,
    }
    for kind, detail in sorted(catalogue["kinds"].items()):
        active = providers.resolved_name(kind, None, name=selected.get(kind, ""))
        print(f"{kind}  (active: {active})")
        for spec in detail["providers"]:
            if not spec["name"]:
                continue  # blank-string aliases are plumbing, not a menu entry
            marker = "*" if spec["name"] == active else " "
            requires = f"  [needs {', '.join(spec['requires'])}]" if spec["requires"] else ""
            origin = "" if spec["source"] == "builtin" else f"  ({spec['source']})"
            print(f"  {marker} {spec['name']:<20} {spec['summary']}{requires}{origin}")
        print()
    for error in catalogue["load_errors"]:
        print(f"plugin error: {error}")
    print(f"Add your own: register via the '{catalogue['entry_point_group']}' entry point")
    print("or list an import path under [plugins] modules in config.toml.")
    return 0


def _print_dedupe_report(report: dict, dry_run: bool) -> None:
    for group in report["groups"]:
        print(f"keep={group['keep']}  supersede={','.join(group['superseded'])}")
    suffix = " (dry run, not applied)" if dry_run else ""
    print(f"{report['superseded_count']} quote(s) marked superseded{suffix}")


def _split_edit_spec(spec: str, flag: str, shape: str) -> tuple[str, str]:
    """Split a repeatable edit flag value on the first colon (text may contain more)."""
    uid, sep, value = spec.partition(":")
    if not sep or not uid.strip() or not value.strip():
        raise SystemExit(f"{flag} expects {shape}, got: {spec!r}")
    return uid.strip(), value


def resolve_project(value: str | Path, config: VideoReviewConfig) -> Path:
    path = Path(value)
    if path.exists():
        return path.resolve()
    candidate = config.paths.projects_dir / str(value)
    if candidate.exists():
        return candidate.resolve()
    raise FileNotFoundError(f"Project not found: {value}")


if __name__ == "__main__":
    raise SystemExit(main())
