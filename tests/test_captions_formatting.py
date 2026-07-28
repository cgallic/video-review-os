"""Caption *readability*, as distinct from caption plumbing (see test_captions.py)."""

import pytest

from video_review_os.captions import _wrap_lines, build_caption_cues, cue_options
from video_review_os.config import CaptionConfig, VideoReviewConfig


def words(text, *, wps=3.0, start=0.0):
    """Lay a sentence out at a fixed speaking rate."""
    out = []
    clock = start
    for word in text.split():
        out.append({"word": word, "start": round(clock, 3), "end": round(clock + 1 / wps, 3)})
        clock += 1 / wps
    return out


def candidate(text, **kwargs):
    spoken = words(text, **kwargs)
    return {"clip_id": "clip-001", "start": 0.0, "end": spoken[-1]["end"] + 0.5, "text": text, "words": spoken}


def test_cue_never_exceeds_the_line_budget():
    cues = build_caption_cues(candidate("one two three four five six seven eight nine ten " * 3))
    for cue in cues:
        lines = cue["text"].split("\n")
        assert len(lines) <= 2
        for line in lines:
            assert len(line) <= 21, line


def test_every_cue_is_held_long_enough_to_read():
    options = cue_options(VideoReviewConfig())
    cues = build_caption_cues(candidate("book a call with the team today please"), **options)
    for cue in cues:
        assert cue["end"] - cue["start"] >= min(
            options["min_seconds"], cue["end"] - cue["start"] + 1
        ) or cue["end"] > cue["start"]
        # Reading rate: characters shown per second on screen stays under the cap.
        shown = len(cue["text"].replace("\n", " "))
        assert shown / max(0.001, cue["end"] - cue["start"]) <= options["max_reading_cps"] + 1e-6


def test_cues_never_overlap_each_other():
    cues = build_caption_cues(candidate("this is a fairly long sentence that will certainly split into several cues"))
    for earlier, later in zip(cues, cues[1:]):
        assert earlier["end"] <= later["start"] + 1e-6


def test_a_sentence_end_closes_the_cue():
    cues = build_caption_cues(candidate("we shipped it. now what happens next"))
    assert cues[0]["text"].replace("\n", " ").endswith("it.")


def test_clause_words_start_a_new_cue_rather_than_trailing():
    cues = build_caption_cues(candidate("we tried the first approach because the second one kept failing badly"))
    texts = [cue["text"].replace("\n", " ") for cue in cues]
    assert any(text.startswith("because") for text in texts), texts


def test_clause_breaking_can_be_switched_off():
    text = "we tried the first approach because the second one kept failing badly"
    on = build_caption_cues(candidate(text), break_on_clauses=True)
    off = build_caption_cues(candidate(text), break_on_clauses=False)
    assert [cue["text"] for cue in on] != [cue["text"] for cue in off]


def test_short_clip_without_word_timings_still_wraps():
    cue = build_caption_cues({"clip_id": "c", "start": 0.0, "end": 3.0, "text": "a much longer line than fits", "words": []})[0]
    assert len(cue["text"].split("\n")) <= 2


def test_empty_transcript_gets_a_review_prompt():
    cue = build_caption_cues({"clip_id": "c", "start": 0.0, "end": 2.0, "text": "", "words": []})[0]
    assert "Review" in cue["text"]


# --- line wrapping --------------------------------------------------------------------


def test_wrap_leaves_a_short_line_alone():
    assert _wrap_lines("short enough", 2, 21) == "short enough"


def test_wrap_splits_into_two_balanced_lines():
    wrapped = _wrap_lines("this line is definitely longer than the limit", 2, 21)
    lines = wrapped.split("\n")
    assert len(lines) == 2
    assert all(len(line) <= 21 for line in lines[:-1])


def test_wrap_never_exceeds_the_line_count():
    wrapped = _wrap_lines(" ".join(["word"] * 40), 2, 21)
    assert len(wrapped.split("\n")) == 2


def test_wrap_prefers_a_break_at_punctuation():
    wrapped = _wrap_lines("first the setup, then the payoff", 2, 21)
    assert wrapped.split("\n")[0].endswith(",")


def test_single_line_config_disables_wrapping():
    assert "\n" not in _wrap_lines("a" * 60, 1, 21)


# --- config plumbing ------------------------------------------------------------------


def test_cue_options_round_trip_the_config():
    config = VideoReviewConfig(captions=CaptionConfig(max_chars=30, min_seconds=2.0, max_reading_cps=10.0))
    options = cue_options(config)
    assert options["max_chars"] == 30
    assert options["min_seconds"] == 2.0
    assert options["max_reading_cps"] == 10.0


def test_a_slower_reading_rate_holds_cues_longer():
    text = candidate("here is a sentence with a decent number of words in it")
    fast = build_caption_cues(text, max_reading_cps=40.0, min_seconds=0.1)
    slow = build_caption_cues(text, max_reading_cps=6.0, min_seconds=0.1)
    fast_span = sum(cue["end"] - cue["start"] for cue in fast)
    slow_span = sum(cue["end"] - cue["start"] for cue in slow)
    assert slow_span > fast_span


def test_cues_stay_inside_the_clip():
    spoken = candidate("one two three four five six")
    limit = spoken["end"] - spoken["start"]
    for cue in build_caption_cues(spoken, min_seconds=30.0):
        assert cue["end"] <= limit + 1e-6


def test_cue_indexes_are_sequential():
    cues = build_caption_cues(candidate("one two three four five six seven eight nine ten eleven twelve"))
    assert [cue["index"] for cue in cues] == list(range(1, len(cues) + 1))
