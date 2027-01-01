import io
import json
import sys

import pytest

from websieve.cli import main


def prose(n):
    return " ".join(["example"] * n) + "."


def diagnose(monkeypatch, capsys, texts, *args):
    rows = (json.dumps({"url": str(i), "text": text}) for i, text in enumerate(texts))
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(rows)))
    assert main(["doctor", "-", "--json", *args]) == 0
    return json.loads(capsys.readouterr().out)


def test_delta_is_for_changing_one_threshold_in_the_whole_sample(monkeypatch, capsys):
    # The fourth doc would still fail punctuation after lowering the word minimum.
    texts = [prose(60), prose(20), prose(20), prose(20).rstrip(".")]
    result = diagnose(monkeypatch, capsys, texts)
    assert result["sampled"] == 4
    assert result["keep_rate"] == 0.25
    rules = {r["name"]: r for r in result["rules"]}
    assert len(rules) == 9
    count = rules["word_count"]
    assert count["distribution"] == {"min": 20, "median": 20, "max": 60}
    assert count["threshold"] == 50
    assert count["suggested_threshold"] == 20
    assert count["failed"] == 3
    assert count["keep_rate_delta"] == 0.5
    assert rules["terminal_punctuation_ratio"]["keep_rate_delta"] == 0


def test_seed_repeats_the_same_reservoir(monkeypatch, capsys):
    texts = [prose(i) for i in range(10, 90)]
    first = diagnose(monkeypatch, capsys, texts, "--sample", "8", "--seed", "42")
    assert first["sampled"] == 8
    assert first == diagnose(monkeypatch, capsys, texts, "--sample", "8", "--seed", "42")
    assert first != diagnose(monkeypatch, capsys, texts, "--sample", "8", "--seed", "7")


def test_script_specific_rules_and_floors_are_not_pooled(monkeypatch, capsys):
    han = "深度学习模型需要大量的训练数据才能达到良好的效果和泛化能力。" * 6
    hangul = "기계 학습 모델 연구 방법 분석 결과 설명 자료 참고. " * 6
    report = diagnose(monkeypatch, capsys, [han, hangul, prose(60)])
    groups = {(r["name"], r["threshold"]): r for r in report["rules"]}
    assert groups["char_count", 80]["count"] == 1
    assert groups["word_count", 50]["count"] == 2
    assert groups["mean_word_length", 1.8]["count"] == 1
    assert groups["mean_word_length", 3.0]["count"] == 1


def test_upper_bound_failure_cannot_be_fixed_by_lowering_the_floor(monkeypatch, capsys):
    long_words = " ".join(["extraordinary"] * 60) + "."
    report = diagnose(monkeypatch, capsys, [long_words])
    mean = next(r for r in report["rules"] if r["name"] == "mean_word_length")
    assert mean["failed"] == 1
    assert mean["suggested_threshold"] == mean["threshold"] == 3.0
    assert mean["keep_rate_delta"] == 0


def test_long_words_stay_in_their_script_group_when_tuning_minimum(monkeypatch, capsys):
    texts = [
        " ".join([word] * 60) + "."
        for word in ("extraordinary", "go", "example", "가나다라마바사아자차카타파하", "가")
    ]
    report = diagnose(monkeypatch, capsys, texts)
    means = [r for r in report["rules"] if r["name"] == "mean_word_length"]
    assert len(means) == 2
    by_floor = {r["threshold"]: r for r in means}
    for floor, count, proposal in [(3.0, 3, 2.0), (1.8, 2, 1.0)]:
        row = by_floor[floor]
        assert row["count"] == count
        assert row["failed"] == 2
        assert row["distribution"]["max"] > 10
        assert row["suggested_threshold"] == proposal
        assert row["recovered"] == 1
        assert row["keep_rate_delta"] == 0.2


def test_uses_the_conservative_observed_median_for_a_floor(monkeypatch, capsys):
    report = diagnose(monkeypatch, capsys, [prose(n) for n in (5, 15, 20, 25, 80)])
    count = next(r for r in report["rules"] if r["name"] == "word_count")
    assert count["suggested_threshold"] == 20
    assert count["recovered"] == 2
    assert count["keep_rate_delta"] == 0.4


@pytest.mark.parametrize(
    "words,expected,recovered",
    [
        (61, 0.1148, 1),
        # 7/62 exceeds 0.1129 even though that is its rounded Rule.value.
        (62, 0.10, 0),
    ],
)
def test_replays_ratio_suggestions_instead_of_trusting_rounded_values(
    monkeypatch, capsys, words, expected, recovered
):
    report = diagnose(monkeypatch, capsys, ["# " * 7 + prose(words)])
    symbols = next(r for r in report["rules"] if r["name"] == "symbol_to_word_ratio")
    assert symbols["suggested_threshold"] == expected
    assert symbols["recovered"] == recovered


def test_han_uses_character_counts_and_marks_word_rules_inapplicable(monkeypatch, capsys):
    text = "深度学习模型需要大量的训练数据才能达到良好的效果和泛化能力。"
    report = diagnose(monkeypatch, capsys, [text])
    rules = {r["name"]: r for r in report["rules"]}
    assert rules["word_count"]["distribution"] is None
    assert rules["char_count"]["suggested_threshold"] == len(text) - 1
    assert rules["char_count"]["keep_rate_delta"] == 1


def test_doctor_extracts_html_and_leaves_files_alone(tmp_path, capsys):
    path = tmp_path / "input.jsonl"
    row = json.dumps({"url": "x", "html": f"<article><p>{prose(60)}</p></article>"})
    path.write_text(row, encoding="utf-8")
    assert main(["doctor", str(path)]) == 0
    out = capsys.readouterr().out
    assert "100.0%" in out and "word_count" in out and "60" in out
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == row


def test_empty_input_and_invalid_sample(monkeypatch, capsys):
    result = diagnose(monkeypatch, capsys, [])
    assert result["sampled"] == 0
    assert result["keep_rate"] is None
    assert all(r["distribution"] is None for r in result["rules"])
    with pytest.raises(SystemExit, match="2"):
        main(["doctor", "-", "--sample", "0"])
