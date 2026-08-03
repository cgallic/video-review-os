from video_review_os.production_analysis import (
    parse_black_ranges,
    parse_freeze_ranges,
    parse_loudnorm,
    parse_scene_cuts,
)


def test_parse_loudnorm_metrics():
    stderr = """
    [Parsed_loudnorm_0] {
      "input_i" : "-16.41",
      "input_tp" : "-1.02",
      "input_lra" : "4.30",
      "input_thresh" : "-26.10"
    }


def test_parse_loudnorm_converts_infinite_silence_metrics_to_null():
    stderr = """
    {"input_i":"-inf","input_tp":"-inf","input_lra":"0.00","input_thresh":"-70.00"}
    """
    assert parse_loudnorm(stderr) == {
        "input_i": None,
        "input_tp": None,
        "input_lra": 0.0,
        "input_thresh": -70.0,
    }
    """
    assert parse_loudnorm(stderr) == {
        "input_i": -16.41,
        "input_tp": -1.02,
        "input_lra": 4.3,
        "input_thresh": -26.1,
    }


def test_parse_timestamped_video_findings():
    assert parse_black_ranges("black_start:1.2 black_end:2.4 black_duration:1.2") == [
        {"start": 1.2, "end": 2.4}
    ]
    assert parse_freeze_ranges("freeze_start: 5.0\nfreeze_duration: 3.0\nfreeze_end: 8.0") == [
        {"start": 5.0, "end": 8.0}
    ]
    assert parse_scene_cuts("showinfo pts_time:1.5\nshowinfo pts_time:9.25") == [1.5, 9.25]
