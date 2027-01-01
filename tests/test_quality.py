import pytest

from websieve.quality import heuristics as q

PROSE = (
    "Kubernetes schedules GPU workloads through the NVIDIA device plugin. "
    "The plugin advertises nvidia.com/gpu as an allocatable resource on nodes. "
    "Fragmentation becomes the dominant concern once training and inference mix. "
    "MIG partitioning splits an A100 into as many as seven separate instances. "
) * 4


def test_clean_prose_passes_everything():
    report = q.assess(PROSE)
    assert report.passed, report.failures


def test_short_document_fails_word_count():
    assert "word_count" in q.assess("Too short.").failures


def test_repeated_lines_fail_repetition():
    assert not q.repetition_ratio("\n".join(["Buy now cheap deals"] * 30)).passed


def test_unique_lines_pass_repetition():
    lines = "\n".join(f"Line number {i} says something different." for i in range(30))
    assert q.repetition_ratio(lines).passed


def test_numeric_dump_fails_alpha_ratio():
    assert not q.alpha_word_ratio("1 2 3 4 5 6 7 8 9 10 " * 20).passed


def test_bullet_list_fails_bullet_ratio():
    assert not q.bullet_line_ratio("\n".join(["- item"] * 20)).passed


def test_teaser_text_fails_ellipsis_ratio():
    assert not q.ellipsis_line_ratio("\n".join(["Read more about this..."] * 10)).passed


def test_nav_dump_fails_terminal_punctuation():
    assert not q.terminal_punctuation_ratio("\n".join(["Home", "About", "Contact"] * 5)).passed


def test_boilerplate_markers_detected():
    text = "Privacy policy. Terms of use. All rights reserved. Cookie policy."
    assert not q.boilerplate_markers(text).passed


def test_character_soup_fails_mean_word_length():
    assert not q.mean_word_length("a b c d e f g " * 40).passed


@pytest.mark.parametrize("empty", ["", "   ", "\n\n"])
def test_empty_input_fails_rather_than_raising(empty):
    report = q.assess(empty)
    assert not report.passed
    assert len(report.failures) > 0


def test_report_serializes_with_values_and_thresholds():
    d = q.assess(PROSE).to_dict()
    assert d["passed"] is True
    assert "word_count" in d["rules"]
    assert d["rules"]["word_count"]["value"] > 0
    assert d["rules"]["word_count"]["threshold"] == 50


# A range rule reports the end of the range that failed (issue #80). It used
# to report the lower bound always, so "too long" read as a value far above
# the threshold it was said to have failed.
@pytest.mark.parametrize(
    ("rule", "too_much", "hi"),
    [
        (q.word_count, "word " * 100_001, 100_000),
        (q.mean_word_length, "abcdefghijklmnop " * 60, 10.0),
        (q.char_count, "\u5b57" * 400_001, 400_000),
    ],
    ids=["word_count", "mean_word_length", "char_count"],
)
def test_a_range_rule_failed_at_the_top_reports_the_upper_bound(rule, too_much, hi):
    result = rule(too_much)
    assert not result.passed
    assert result.threshold == hi
    assert result.value > result.threshold


@pytest.mark.parametrize(
    ("rule", "too_little", "lo"),
    [
        (q.word_count, "three short words", 50),
        (q.mean_word_length, "a b c d e f g h", 3.0),
        (q.char_count, "\u5b57" * 10, 80),
    ],
    ids=["word_count", "mean_word_length", "char_count"],
)
def test_a_range_rule_failed_at_the_bottom_still_reports_the_lower_bound(rule, too_little, lo):
    result = rule(too_little)
    assert not result.passed
    assert result.threshold == lo
    assert result.value < result.threshold


def test_a_custom_upper_bound_is_the_one_reported():
    result = q.word_count("word " * 30, lo=5, hi=20)
    assert (result.passed, result.value, result.threshold) == (False, 30, 20)


def test_the_upper_bound_reaches_the_serialized_report():
    rules = q.assess("word " * 100_001).to_dict()["rules"]
    assert rules["word_count"] == {"passed": False, "value": 100_001, "threshold": 100_000}


def test_all_rules_run_even_after_a_failure():
    # A failure must not short circuit; the breakdown is the whole point.
    report = q.assess("x")
    assert len(report.rules) == len(q.DEFAULT_RULES)


def test_rule_is_truthy_by_passed():
    assert bool(q.word_count(PROSE)) is True
    assert bool(q.word_count("tiny")) is False
