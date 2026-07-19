import pytest

from video_review_os.cli import main
from video_review_os.quote import (
    EXPORT_ELIGIBLE_STATUSES,
    add_quote,
    is_export_eligible,
    list_quotes,
    load_quote_ledger,
    set_quote_status,
)
from video_review_os.utils import atomic_write_json, read_json

SHA = "c" * 64


def words_from(text, start=0.0, duration=0.4, gap=0.1, confidence=0.9, speaker_id=None):
    words = []
    cursor = start
    for token in text.split():
        words.append(
            {
                "word": token,
                "start": round(cursor, 3),
                "end": round(cursor + duration, 3),
                "confidence": confidence,
                "speaker_id": speaker_id,
            }
        )
        cursor += duration + gap
    return words


def make_project(tmp_path, words=None, duration=30.0, name="proj-cccccccccccc"):
    project = tmp_path / name
    project.mkdir()
    atomic_write_json(
        project / "source.json",
        {
            "project_id": name,
            "source": {"filename": "clip.mp4", "sha256": SHA, "active_path": str(project / "clip.mp4")},
            "media": {"duration_seconds": duration},
        },
    )
    atomic_write_json(
        project / "transcript.json",
        {
            "schema_version": "video_review_os.transcript.v1",
            "project_id": name,
            "source_sha256": SHA,
            "provider": "test",
            "status": "ok",
            "segments": [],
            "words": words or [],
            "errors": [],
            "metadata": {},
        },
    )
    return project


def add_candidate(project, clip_id="speech-001", start=124.2, end=131.8, text="the best part is here"):
    clips_path = project / "clips.json"
    doc = read_json(clips_path) if clips_path.exists() else {"candidates": []}
    doc.setdefault("candidates", []).append(
        {
            "clip_id": clip_id,
            "start": start,
            "end": end,
            "text": text,
            "decision": "keep",
            "provenance": {"speaker_id": "speaker_1"},
        }
    )
    atomic_write_json(clips_path, doc)


def test_add_quote_from_query_has_source_lineage(tmp_path):
    words = words_from("the best part is it books the call for me")
    project = make_project(tmp_path, words=words)
    quote = add_quote(project, query="the best part", tags=["testimonial", "booking"])

    assert quote["quote_id"].startswith("quote_")
    assert quote["source_project"] == project.name
    assert quote["source_sha256"] == SHA
    assert quote["text"] == "the best part"
    assert quote["tags"] == ["booking", "testimonial"]
    assert quote["status"] == "candidate"
    assert quote["clip_candidate_id"] is None
    assert quote["provenance"]["kind"] == "speech_search"

    ledger = load_quote_ledger(project)
    assert ledger["schema_version"] == "video_review_os.quote_ledger.v1"
    assert ledger["quotes"][0]["quote_id"] == quote["quote_id"]


def test_add_quote_from_words(tmp_path):
    words = words_from("today we talk about the best part of the show")
    project = make_project(tmp_path, words=words)
    quote = add_quote(project, words=(4, 6))
    assert quote["text"] == "the best part"
    assert quote["provenance"]["kind"] == "transcript_selection"


def test_add_quote_from_candidate_carries_speaker(tmp_path):
    project = make_project(tmp_path, words=[])
    add_candidate(project)
    quote = add_quote(project, from_candidate="speech-001", tags=["hook"])
    assert quote["clip_candidate_id"] == "speech-001"
    assert quote["speaker_id"] == "speaker_1"
    assert quote["text"] == "the best part is here"
    assert quote["provenance"]["kind"] == "candidate"

    with pytest.raises(ValueError):
        add_quote(project, from_candidate="does-not-exist")


def test_add_quote_manual_range_requires_text_and_bounds(tmp_path):
    project = make_project(tmp_path, words=[])
    quote = add_quote(project, start=10.0, end=15.0, text="Manually chosen line.")
    assert quote["start"] == 10.0
    assert quote["end"] == 15.0
    assert quote["provenance"]["kind"] == "manual"

    with pytest.raises(ValueError):
        add_quote(project, start=10.0, end=15.0, text="")
    with pytest.raises(ValueError):
        add_quote(project, start=10.0, text="missing end")
    with pytest.raises(ValueError):
        add_quote(project, end=5.0, start=10.0, text="end before start")


def test_add_quote_requires_exactly_one_origin(tmp_path):
    project = make_project(tmp_path, words=words_from("hello world"))
    with pytest.raises(ValueError):
        add_quote(project)
    with pytest.raises(ValueError):
        add_quote(project, query="hello", words=(0, 1))


def test_duplicate_quote_is_merged_not_duplicated(tmp_path):
    words = words_from("the best part is it books the call for me")
    project = make_project(tmp_path, words=words)
    first = add_quote(project, query="the best part", tags=["testimonial"])
    second = add_quote(project, words=(0, 2), tags=["ad-hook"])  # same start/end/text via a different origin

    assert first["quote_id"] == second["quote_id"]
    assert second["tags"] == ["ad-hook", "testimonial"]
    assert len(load_quote_ledger(project)["quotes"]) == 1


def test_rejected_duplicate_creates_a_fresh_quote(tmp_path):
    words = words_from("the best part is it books the call for me")
    project = make_project(tmp_path, words=words)
    first = add_quote(project, query="the best part")
    set_quote_status(project, first["quote_id"], "rejected")
    second = add_quote(project, query="the best part")
    assert second["quote_id"] != first["quote_id"]
    assert len(load_quote_ledger(project)["quotes"]) == 2


def test_quote_ids_increment_within_the_same_day(tmp_path):
    words = words_from("hello world this is a longer sentence to search across")
    project = make_project(tmp_path, words=words)
    first = add_quote(project, query="hello world")
    second = add_quote(project, query="a longer")
    assert first["quote_id"] != second["quote_id"]
    assert first["quote_id"].rsplit("_", 1)[0] == second["quote_id"].rsplit("_", 1)[0]


def test_status_lifecycle_and_export_eligibility(tmp_path):
    project = make_project(tmp_path, words=[])
    quote = add_quote(project, start=1.0, end=2.0, text="Proof point.")
    assert not is_export_eligible(quote)

    approved = set_quote_status(project, quote["quote_id"], "approved", note="looks great")
    assert approved["status"] == "approved"
    assert approved["status_note"] == "looks great"
    assert is_export_eligible(approved)
    assert approved["updated_at"] >= quote["updated_at"]

    used = set_quote_status(project, quote["quote_id"], "used")
    assert is_export_eligible(used)
    assert set(EXPORT_ELIGIBLE_STATUSES) == {"approved", "used"}

    rejected = set_quote_status(project, quote["quote_id"], "rejected")
    assert not is_export_eligible(rejected)

    with pytest.raises(ValueError):
        set_quote_status(project, quote["quote_id"], "not-a-real-status")
    with pytest.raises(ValueError):
        set_quote_status(project, "quote_missing", "approved")


def test_superseded_requires_pointer_and_stores_it(tmp_path):
    project = make_project(tmp_path, words=[])
    weak = add_quote(project, start=1.0, end=2.0, text="Weaker phrasing.")
    strong = add_quote(project, start=5.0, end=6.0, text="Stronger phrasing.")

    with pytest.raises(ValueError):
        set_quote_status(project, weak["quote_id"], "superseded")

    superseded = set_quote_status(project, weak["quote_id"], "superseded", superseded_by=strong["quote_id"])
    assert superseded["superseded_by"] == strong["quote_id"]

    # moving back out of superseded clears the stale pointer
    restored = set_quote_status(project, weak["quote_id"], "candidate")
    assert "superseded_by" not in restored


def test_list_quotes_filters_by_status_and_tag(tmp_path):
    project = make_project(tmp_path, words=[])
    a = add_quote(project, start=1.0, end=2.0, text="First.", tags=["hook"])
    b = add_quote(project, start=3.0, end=4.0, text="Second.", tags=["testimonial"])
    set_quote_status(project, a["quote_id"], "approved")

    assert [q["quote_id"] for q in list_quotes(project, status="approved")] == [a["quote_id"]]
    assert [q["quote_id"] for q in list_quotes(project, tag="testimonial")] == [b["quote_id"]]
    assert len(list_quotes(project)) == 2


def test_cli_quote_add_status_list(tmp_path, capsys):
    words = words_from("the best part is it books the call for me")
    project = make_project(tmp_path, words=words)

    assert main(["quote", "add", str(project), "--query", "the best part", "--tag", "testimonial"]) == 0
    out = capsys.readouterr().out
    assert "quote_" in out and "candidate" in out

    quote_id = read_json(project / "quote_ledger.json")["quotes"][0]["quote_id"]

    assert main(["quote", "status", str(project), quote_id, "approved"]) == 0
    out2 = capsys.readouterr().out.strip()
    assert out2 == f"{quote_id}  approved"

    assert main(["quote", "list", str(project), "--status", "approved"]) == 0
    out3 = capsys.readouterr().out
    assert quote_id in out3
    assert "1 quote(s)" in out3

    # superseded without --superseded-by errors cleanly instead of raising
    assert main(["quote", "status", str(project), quote_id, "superseded"]) == 1

    # no subcommand -> usage, not a crash
    assert main(["quote"]) == 1
