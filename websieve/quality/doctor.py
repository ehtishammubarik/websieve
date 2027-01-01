"""Estimate the effect of changing one quality threshold on a fixed sample."""

from collections import defaultdict
from collections.abc import Iterable
from statistics import median, median_high, median_low

from . import heuristics as h
from .language import profile

# For two-sided rules, tune the floor and leave the upper bound in place.
_PARAMETERS = {
    h.word_count: "lo",
    h.mean_word_length: "lo",
    h.symbol_to_word_ratio: "max_ratio",
    h.alpha_word_ratio: "min_ratio",
    h.bullet_line_ratio: "max_ratio",
    h.ellipsis_line_ratio: "max_ratio",
    h.terminal_punctuation_ratio: "min_ratio",
    h.repetition_ratio: "max_ratio",
    h.boilerplate_markers: "max_hits",
    h.char_count: "lo",
    h.symbol_to_char_ratio: "max_ratio",
}
_RANGE_RULES = {check.__name__ for check, parameter in _PARAMETERS.items() if parameter == "lo"}


def _suggest(check, parameter, current, candidates):
    """Try the middle observed failure, breaking ties toward the current setting."""
    floor = parameter in ("lo", "min_ratio")
    values = [v for v, _ in candidates if (v < current if floor else v > current)]
    if not values:
        return current, 0

    # This is a heuristic, not an optimum. Pick a real observation so integer
    # thresholds stay integral and a single extreme value needn't set the limit.
    proposed = median_high(values) if floor else median_low(values)
    # Rule.value can be rounded. Only credit documents that really pass.
    recovered = sum(check(text, **{parameter: proposed}).passed for _, text in candidates)
    return (proposed, recovered) if recovered else (current, 0)


def diagnose(texts: Iterable[str]) -> dict:
    """Report quality pass rates for prepared texts, before deduplication."""
    values = defaultdict(list)
    failures = defaultdict(int)
    candidates = defaultdict(list)
    sampled = passed = 0
    for text in texts:
        checks = h.select_rules(profile(text))
        report = h.assess(text, rules=checks)
        sampled += 1
        passed += report.passed
        # Changing one rule can only recover a document that failed it alone.
        single_failure = len(report.failures) == 1
        for check, rule in zip(checks, report.rules, strict=True):
            threshold = rule.threshold
            if not rule.passed and rule.name in _RANGE_RULES:
                # An overlong text reports the ceiling. An empty input gives
                # the selected rule's floor, including the lower Hangul floor.
                threshold = check("").threshold
            key = (rule.name, threshold)
            values[key].append(rule.value)
            if not rule.passed:
                failures[key] += 1
                if single_failure:
                    candidates[key].append((rule.value, text))

    rows = []
    for check, parameter in _PARAMETERS.items():
        name = check.__name__
        thresholds = [limit for rule, limit in values if rule == name]
        if not thresholds and check in h.DEFAULT_RULES:
            # Show all nine defaults, even when a script replaces some of them.
            thresholds = [check("").threshold]
        for threshold in thresholds:
            key = (name, threshold)
            samples = values[key]
            suggested, recovered = _suggest(check, parameter, threshold, candidates[key])
            rows.append(
                {
                    "name": name,
                    "parameter": parameter,
                    "threshold": threshold,
                    "count": len(samples),
                    "failed": failures[key],
                    "distribution": (
                        {"min": min(samples), "median": median(samples), "max": max(samples)}
                        if samples
                        else None
                    ),
                    "suggested_threshold": suggested,
                    "recovered": recovered,
                    "keep_rate_delta": recovered / sampled if sampled else None,
                }
            )
    return {
        "sampled": sampled,
        "passed": passed,
        "keep_rate": passed / sampled if sampled else None,
        "rules": rows,
    }
