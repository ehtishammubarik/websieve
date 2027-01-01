import importlib.metadata
import io
import json
import os
import subprocess
import sys

import pytest

from websieve import __version__
from websieve.cli import _ProgressReporter, main
from websieve.pipeline import PipelineStats

PROSE = (
    "Kubernetes schedules GPU workloads through the NVIDIA device plugin. "
    "The plugin advertises nvidia.com/gpu as an allocatable resource on nodes. "
    "Fragmentation becomes the dominant concern once training and inference mix. "
    "MIG partitioning splits an A100 into as many as seven separate instances. "
) * 4


def write_input(tmp_path, docs):
    p = tmp_path / "in.jsonl"
    p.write_text("\n".join(json.dumps(d) for d in docs) + "\n", encoding="utf-8")
    return str(p)


def test_build_writes_dataset_and_stats(tmp_path):
    src = write_input(
        tmp_path,
        [
            {"url": "u1", "text": PROSE},
            {"url": "u2", "text": PROSE},  # exact duplicate
            {"url": "u3", "text": "too short"},  # quality drop
        ],
    )
    out = tmp_path / "ds"
    assert main(["build", src, "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())
    assert stats["stats"]["seen"] == 3
    assert stats["stats"]["kept"] == 1
    assert stats["stats"]["dropped_by_stage"]["exact_duplicate"] == 1
    assert (out / "manifest.json").exists()


def test_build_respects_disabled_stages(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": "tiny"}])
    out = tmp_path / "ds"
    main(["build", src, "-o", str(out), "--no-quality", "--no-dedup"])
    assert json.loads((out / "stats.json").read_text())["stats"]["kept"] == 1


def test_build_chunks_only_after_document_survives_dedup(tmp_path):
    text = "# Guide\n\n" + "A useful sentence. " * 12
    src = write_input(tmp_path, [{"url": "u1", "text": text}, {"url": "u2", "text": text}])
    out = tmp_path / "ds"

    assert (
        main(
            [
                "build",
                src,
                "-o",
                str(out),
                "--chunk",
                "80",
                "--no-compress",
                "--no-quality",
            ]
        )
        == 0
    )

    records = [
        json.loads(line) for line in next(out.glob("shard-*.jsonl")).read_text().splitlines()
    ]
    assert len(records) > 1
    assert {record["doc_id"] for record in records} == {records[0]["doc_id"]}
    assert [record["chunk_index"] for record in records] == list(range(len(records)))
    assert all(record["heading_path"] == ["Guide"] for record in records)


def test_build_rejects_overlap_not_smaller_than_chunk(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])

    assert (
        main(["build", src, "-o", str(tmp_path / "ds"), "--chunk", "10", "--chunk-overlap", "10"])
        == 2
    )
    assert "--chunk-overlap must be smaller" in capsys.readouterr().err


def test_build_reports_progress_for_valid_dropped_and_malformed_records(tmp_path, capsys):
    p = tmp_path / "in.jsonl"
    good = json.dumps({"url": "u1", "text": PROSE})
    p.write_text(good + "\nNOT JSON\n" + good + "\n", encoding="utf-8")
    out = tmp_path / "ds"

    assert main(["build", str(p), "-o", str(out), "--progress-every", "1"]) == 0
    captured = capsys.readouterr()
    progress = [line for line in captured.err.splitlines() if line.endswith("docs/s")]

    assert captured.out == ""
    assert len(progress) == 3
    assert "1 seen" in progress[0] and "1 kept (100.0%)" in progress[0]
    assert "2 seen" in progress[1] and "1 kept (50.0%)" in progress[1]
    assert "3 seen" in progress[2] and "1 kept (33.3%)" in progress[2]


def test_build_progress_zero_is_silent(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"

    assert main(["build", src, "-o", str(out), "--progress-every", "0"]) == 0

    assert "docs/s" not in capsys.readouterr().err


def test_build_rejects_negative_progress_interval(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"

    with pytest.raises(SystemExit) as exc_info:
        main(["build", src, "-o", str(out), "--progress-every", "-1"])

    assert exc_info.value.code == 2


def test_progress_reporter_uses_elapsed_monotonic_time():
    ticks = iter([100.0, 102.0])
    stream = io.StringIO()
    reporter = _ProgressReporter(10, stream=stream, clock=lambda: next(ticks))

    reporter(PipelineStats(seen=10, kept=4))
    reporter(PipelineStats(seen=10, kept=4))  # the same milestone is not repeated

    assert stream.getvalue() == "     10 seen         4 kept (40.0%)   5 docs/s\n"


def test_malformed_line_is_skipped_not_fatal(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text('{"url":"u1","text":"' + PROSE + '"}\nNOT JSON\n', encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["seen"] == 2
    assert stats["malformed"] == 1
    assert stats["kept"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]


def test_clean_file_has_no_malformed(tmp_path):
    src = write_input(
        tmp_path,
        [
            {"url": "u1", "text": PROSE},
            {"url": "u2", "text": PROSE + " variant."},
            {"url": "u3", "text": PROSE + " another variant."},
        ],
    )
    out = tmp_path / "ds"
    assert main(["build", src, "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 0
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]


def test_scattered_bad_lines_are_all_counted(tmp_path):
    p = tmp_path / "in.jsonl"
    good = '{"url":"u1","text":"' + PROSE + '"}'
    p.write_text(
        good + "\nBROKEN ONE\n" + good + "\nBROKEN TWO\n" + good + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["seen"] == 5
    assert stats["malformed"] == 2
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]


def test_truncated_line_is_counted_as_malformed(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text(
        '{"url":"u1","text":"' + PROSE + '"}\n{"url":"u2","text":',
        encoding="utf-8",
    )
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["seen"] == 2
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]


def test_all_lines_malformed_still_closes(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text("BROKEN ONE\nBROKEN TWO\nBROKEN THREE\n", encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["seen"] == 3
    assert stats["malformed"] == 3
    assert stats["kept"] == 0
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    assert (out / "stats.json").exists()


def test_stats_json_records_malformed(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text('{"url":"u1","text":"' + PROSE + '"}\nNOT JSON\n', encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out)]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert "malformed" in stats


def test_build_strict_exits_nonzero_on_malformed(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text('{"url":"u1","text":"' + PROSE + '"}\nNOT JSON\n', encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out), "--strict"]) == 1
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 1


def test_build_strict_passes_when_no_malformed(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    assert main(["build", src, "-o", str(out), "--strict"]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 0


def test_build_max_malformed_within_budget_returns_zero(tmp_path):
    p = tmp_path / "in.jsonl"
    good = '{"url":"u1","text":"' + PROSE + '"}'
    p.write_text(good + "\nBAD ONE\n" + good + "\nBAD TWO\n", encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out), "--max-malformed", "5"]) == 0
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 2


def test_build_max_malformed_exceeded_returns_nonzero(tmp_path):
    p = tmp_path / "in.jsonl"
    good = '{"url":"u1","text":"' + PROSE + '"}'
    p.write_text(
        good + "\nBAD ONE\n" + good + "\nBAD TWO\n" + good + "\nBAD THREE\n",
        encoding="utf-8",
    )
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out), "--max-malformed", "2"]) == 1
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 3


def test_build_max_malformed_zero_rejected_by_argparse(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    with pytest.raises(SystemExit) as exc_info:
        main(["build", src, "-o", str(out), "--max-malformed", "0"])
    assert exc_info.value.code == 2


def test_build_strict_and_max_malformed_are_mutually_exclusive(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    with pytest.raises(SystemExit) as exc_info:
        main(["build", src, "-o", str(out), "--strict", "--max-malformed", "3"])
    assert exc_info.value.code == 2


def test_build_strict_writes_stats_and_manifest_before_failing(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text('{"url":"u1","text":"' + PROSE + '"}\nNOT JSON\n', encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out), "--strict"]) == 1
    assert (out / "stats.json").exists()
    assert (out / "manifest.json").exists()


def test_build_strict_all_lines_malformed(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_text("BROKEN ONE\nBROKEN TWO\nBROKEN THREE\n", encoding="utf-8")
    out = tmp_path / "ds"
    assert main(["build", str(p), "-o", str(out), "--strict"]) == 1
    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 3


def test_assess_command_runs(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    assert main(["assess", src]) == 0


def test_assess_sample_limits_documents_assessed(tmp_path, capsys):
    src = write_input(
        tmp_path,
        [{"url": f"u{i}", "text": PROSE} for i in range(20)],
    )
    with open(src, "a", encoding="utf-8") as fh:
        fh.write("NOT JSON\n")
    assert main(["assess", src, "--sample", "5"]) == 0
    err = capsys.readouterr().err
    assert "warning: skipping line 21" in err
    assert "documents   5  (sampled from stream)" in err
    assert "would pass  5" in err


def test_assess_sample_seed_makes_results_reproducible(tmp_path, capsys):
    docs = [
        {"url": f"pass-{i}", "text": PROSE}
        if i % 2 == 0
        else {"url": f"fail-{i}", "text": "too short"}
        for i in range(40)
    ]
    src = write_input(tmp_path, docs)

    assert main(["assess", src, "--sample", "10", "--seed", "123"]) == 0
    first = capsys.readouterr().err
    assert main(["assess", src, "--sample", "10", "--seed", "123"]) == 0
    second = capsys.readouterr().err

    assert first == second
    assert "documents   10  (sampled from stream)" in first


def test_assess_without_sample_counts_all_documents(tmp_path, capsys):
    src = write_input(
        tmp_path,
        [{"url": f"u{i}", "text": PROSE} for i in range(20)],
    )
    assert main(["assess", src]) == 0
    err = capsys.readouterr().err
    assert "documents   20\n" in err
    assert "(sampled from stream)" not in err


def test_dedup_command_reports_duplicates(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}, {"url": "u2", "text": PROSE}])
    assert main(["dedup", src]) == 0
    assert "DUPLICATE_OF" in capsys.readouterr().out


# `dedup` compared documents with no text (issue #81). Every one of them got
# the same sentinel signature, so a crawl with failed extractions produced a
# report full of pairs that share nothing, where `build` says "empty".
EMPTY_DOCS = [
    {"url": "e1", "text": ""},
    {"url": "e2", "html": "<html><body></body></html>"},
    {"url": "e3", "text": " \n\t "},
]


def test_dedup_does_not_pair_documents_that_have_no_text(tmp_path, capsys):
    src = write_input(tmp_path, EMPTY_DOCS)

    assert main(["dedup", src]) == 0

    captured = capsys.readouterr()
    assert "DUPLICATE_OF" not in captured.out
    assert "3 documents, 0 near-duplicates" in captured.err
    assert "3 had no text after extraction and were not compared" in captured.err


def test_dedup_still_pairs_real_duplicates_around_empty_documents(tmp_path, capsys):
    docs = [
        EMPTY_DOCS[0],
        {"url": "u1", "text": PROSE},
        EMPTY_DOCS[1],
        {"url": "u2", "text": PROSE},
    ]
    src = write_input(tmp_path, docs)

    assert main(["dedup", src, "-v"]) == 0

    captured = capsys.readouterr()
    assert captured.out.count("DUPLICATE_OF") == 1
    assert "u2\tDUPLICATE_OF\tu1\t1.0000" in captured.out
    assert "e1\tEMPTY" in captured.out and "e2\tEMPTY" in captured.out
    assert "u1\tUNIQUE" in captured.out
    assert "4 documents, 1 near-duplicates" in captured.err
    assert "2 had no text" in captured.err


def test_dedup_and_build_agree_on_which_documents_are_empty(tmp_path, capsys):
    """The count `dedup` sets aside must be the count `build` calls empty."""
    src = write_input(tmp_path, [*EMPTY_DOCS, {"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"

    assert main(["build", src, "-o", str(out)]) == 0
    capsys.readouterr()
    assert main(["dedup", src]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["dropped_by_stage"]["empty"] == 3
    assert "3 had no text" in capsys.readouterr().err


def test_dedup_says_nothing_about_empty_documents_when_there_are_none(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])

    assert main(["dedup", src]) == 0

    assert "no text" not in capsys.readouterr().err


def test_extract_command_json_output(tmp_path, capsys):
    page = tmp_path / "p.html"
    page.write_text(f"<html><head><title>T</title></head><body><p>{PROSE}</p></body></html>")
    assert main(["extract", str(page), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["title"] == "T" and "Kubernetes" in out["text"]


def test_module_is_executable(tmp_path):
    r = subprocess.run(
        [sys.executable, "-m", "websieve.cli", "--help"], capture_output=True, text=True
    )
    assert r.returncode == 0 and "websieve" in r.stdout


def test_stdin_input(tmp_path):
    out = tmp_path / "ds"
    r = subprocess.run(
        [sys.executable, "-m", "websieve.cli", "build", "-", "-o", str(out)],
        input=json.dumps({"url": "u1", "text": PROSE}) + "\n",
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert json.loads((out / "stats.json").read_text())["stats"]["kept"] == 1


def test_stdin_progress_needs_no_known_total(tmp_path):
    out = tmp_path / "ds"
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "websieve.cli",
            "build",
            "-",
            "-o",
            str(out),
            "--progress-every",
            "1",
        ],
        input=json.dumps({"url": "u1", "text": PROSE}) + "\n",
        capture_output=True,
        text=True,
    )

    assert r.returncode == 0
    assert r.stdout == ""
    assert "1 seen" in r.stderr and "1 kept (100.0%)" in r.stderr
    assert "docs/s" in r.stderr


HTML_DOC = {
    "url": "https://example.com/a",
    "html": "<html><head><title>T</title></head><body><nav><a href='/'>Home</a></nav>"
    f"<article><p>{PROSE}</p></article><footer>Privacy</footer></body></html>",
}


def test_assess_extracts_html_before_judging(tmp_path, capsys):
    # Regression: assess used to read doc.text directly, which is empty for
    # HTML-only input, so it claimed every document failed word_count while
    # build on the same file kept them.
    src = write_input(tmp_path, [HTML_DOC])
    main(["assess", src])
    assert "would pass  1" in capsys.readouterr().err


def test_assess_and_build_agree_on_the_same_file(tmp_path, capsys):
    docs = [HTML_DOC, {"url": "https://example.com/nav", "text": "Home About Contact"}]
    src = write_input(tmp_path, docs)
    main(["assess", src])
    would_pass = int(capsys.readouterr().err.split("would pass")[1].split()[0])

    out = tmp_path / "ds"
    main(["build", src, "-o", str(out), "--no-dedup"])
    kept = json.loads((out / "stats.json").read_text())["stats"]["kept"]
    assert would_pass == kept


def test_dedup_extracts_html_before_hashing(tmp_path, capsys):
    # The same article as raw HTML and as plain text must be seen as duplicates.
    from websieve.clean.boilerplate import extract as _x
    from websieve.clean.normalize import normalize as _n

    plain = _n(_x(HTML_DOC["html"])[0])
    src = write_input(tmp_path, [HTML_DOC, {"url": "https://example.com/b", "text": plain}])
    main(["dedup", src])
    assert "DUPLICATE_OF" in capsys.readouterr().out


def test_version_matches_installed_metadata():
    """websieve.__version__ must match the installed package metadata."""
    installed = importlib.metadata.version("websieve")
    assert __version__ == installed


def test_version_flag_works(capsys):
    """websieve --version prints the version and exits cleanly."""
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("websieve")
    assert __version__ in out


def test_build_subcommand_version_flag_works(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["build", "--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert __version__ in out


def test_assess_subcommand_version_flag_works(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["assess", "--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert __version__ in out


def test_dedup_subcommand_version_flag_works(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["dedup", "--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert __version__ in out


def test_extract_subcommand_version_flag_works(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["extract", "--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert __version__ in out


def test_stats_json_records_websieve_version(tmp_path):
    """build output stats.json must include websieve_version."""
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    main(["build", src, "-o", str(out)])
    report = json.loads((out / "stats.json").read_text())
    assert report["websieve_version"] == __version__


def test_manifest_json_records_websieve_version(tmp_path):
    """build output manifest.json must include websieve_version."""
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    main(["build", src, "-o", str(out)])
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["websieve_version"] == __version__


def test_importing_websieve_survives_missing_distribution_metadata(monkeypatch):
    """A source checkout that was never installed must still import.
    `importlib.metadata.version` raises `PackageNotFoundError` when no
    distribution is installed, which happens for a plain clone, a vendored
    copy, or a PYTHONPATH import. Without the guard in `websieve/__init__.py`
    that exception escapes at import time and takes down every module below it,
    which is a steep price for a version string.
    """
    import importlib

    import websieve

    def _raise(_name):
        raise importlib.metadata.PackageNotFoundError("websieve")

    monkeypatch.setattr(importlib.metadata, "version", _raise)
    reloaded = importlib.reload(websieve)
    try:
        assert reloaded.__version__ == "0+unknown"
    finally:
        # Other tests compare __version__ against the real installed metadata,
        # so the sentinel must not outlive this test.
        monkeypatch.undo()
        importlib.reload(websieve)


# --------------------------------------------------------------------------
# Non-object JSON lines (issue #28)
#
# `[1,2,3]`, `"x"`, `42`, `true`, and `null` are all valid JSON and none of
# them is a record. Before the guard in Document.from_dict they raised
# AttributeError from inside a comprehension, which _read_docs did not catch,
# so one bad line from a writer hiccup killed an hours-long run.
# --------------------------------------------------------------------------

NON_OBJECT_LINES = ["[1,2,3]", '"just a string"', "42", "true", "null"]


@pytest.mark.parametrize("bad", NON_OBJECT_LINES)
def test_a_non_object_line_is_skipped_not_fatal(tmp_path, bad, capsys):
    src = tmp_path / "shapes.jsonl"
    src.write_text(f"{json.dumps({'url': 'u1', 'text': PROSE})}\n{bad}\n", encoding="utf-8")
    out = tmp_path / "out"

    assert main(["build", str(src), "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    assert "warning: skipping line 2" in capsys.readouterr().err


@pytest.mark.parametrize("bad", NON_OBJECT_LINES)
def test_from_dict_names_what_it_got_instead_of_raising_attributeerror(bad):
    """The error a caller sees must describe the input, not the implementation.

    `AttributeError: 'list' object has no attribute 'items'` names a detail of
    the comprehension inside from_dict. It tells someone holding a bad corpus
    nothing about their corpus, and it changes if from_dict is refactored,
    which is why _read_docs must not depend on it.
    """
    from websieve.models import Document

    with pytest.raises(TypeError, match="expected a JSON object"):
        Document.from_dict(json.loads(bad))


@pytest.mark.parametrize("cmd", ["assess", "dedup"])
def test_assess_and_dedup_survive_a_non_object_line(tmp_path, cmd):
    """All three commands share _read_docs, so all three had the crash."""
    src = tmp_path / "shapes.jsonl"
    src.write_text(f"{json.dumps({'url': 'u1', 'text': PROSE})}\n[1,2,3]\n", encoding="utf-8")
    assert main([cmd, str(src)]) == 0


def test_every_non_object_shape_counts_toward_malformed(tmp_path):
    """All five in one file, so the counter cannot be right for one shape and
    wrong for another."""
    src = tmp_path / "shapes.jsonl"
    lines = [json.dumps({"url": "u1", "text": PROSE}), *NON_OBJECT_LINES]
    src.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / "out"

    assert main(["build", str(src), "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == len(NON_OBJECT_LINES)
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]


def test_strict_fails_on_a_non_object_line(tmp_path):
    """The opt-in gate from #23 has to cover this shape too, or a pipeline
    using --strict still ships a truncated corpus silently."""
    src = tmp_path / "shapes.jsonl"
    src.write_text(f"{json.dumps({'url': 'u1', 'text': PROSE})}\n[1,2,3]\n", encoding="utf-8")
    out = tmp_path / "out"

    assert main(["build", str(src), "-o", str(out), "--no-compress", "--strict"]) == 1
    assert (out / "stats.json").exists()


# --------------------------------------------------------------------------
# Objects with wrongly typed fields (issue #62)
#
# The #28 guard stops at "is it an object". An object whose url, text or html
# is a number or a list passed it and then raised from inside hashing,
# normalization or extraction, uncaught, which ended the run exactly as the
# non-object lines used to.
# --------------------------------------------------------------------------

WRONG_TYPE_RECORDS = [
    ({"url": 5, "text": PROSE}, "field 'url' must be a string, got int"),
    ({"url": None, "text": PROSE}, "field 'url' must be a string, got NoneType"),
    ({"url": "u2", "text": 7}, "field 'text' must be a string or null, got int"),
    ({"url": "u2", "text": ["a", "b"]}, "field 'text' must be a string or null, got list"),
    ({"url": "u2", "html": 5}, "field 'html' must be a string or null, got int"),
    ({"url": "u2", "html": {"body": "x"}}, "field 'html' must be a string or null, got dict"),
]


@pytest.mark.parametrize(("bad", "message"), WRONG_TYPE_RECORDS)
def test_a_wrongly_typed_record_is_counted_as_malformed_not_fatal(tmp_path, bad, message, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}, bad])
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 1
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    assert f"warning: skipping line 2: {message}" in capsys.readouterr().err


@pytest.mark.parametrize(("bad", "message"), WRONG_TYPE_RECORDS)
@pytest.mark.parametrize("cmd", ["assess", "dedup"])
def test_assess_and_dedup_survive_a_wrongly_typed_record(tmp_path, cmd, bad, message, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}, bad])

    assert main([cmd, src]) == 0
    assert message in capsys.readouterr().err


def test_strict_fails_on_a_wrongly_typed_record(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}, {"url": "u2", "text": 7}])

    assert main(["build", src, "-o", str(tmp_path / "out"), "--strict"]) == 1


def test_null_text_and_html_are_absence_not_malformed(tmp_path):
    """A crawler writes null for a field it did not fill; that must keep loading."""
    html = f"<html><body><article><p>{PROSE}</p></article></body></html>"
    src = write_input(
        tmp_path,
        [
            {"url": "u1", "text": None, "html": html},
            {"url": "u2", "text": PROSE + " Second.", "html": None},
            {"url": "u3", "text": None, "html": None},
        ],
    )
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress", "--no-dedup"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 0
    assert stats["kept"] == 2
    assert stats["dropped_by_stage"]["empty"] == 1


# --------------------------------------------------------------------------
# Unpaired surrogate escapes (issue #72)
#
# `"\ud83d"` is ASCII and valid JSON, so the raw-line check from #67 passes it,
# and json.loads hands back half of a surrogate pair. Hashing raised on it in
# `text` and `url`; in `title` and `meta` it passed every stage and the shard
# writer raised instead, with part of the dataset already on disk.
# --------------------------------------------------------------------------


def surrogate_line(field):
    """One JSONL line, written by hand: json.dumps would escape it the same
    way, but the point is the bytes a crawler puts on the wire."""
    body = json.dumps(PROSE + " Second.")
    return {
        "text": '{"url": "u2", "text": "cut here \\ud83d"}',
        "url": f'{{"url": "https://example.com/\\udc00", "text": {body}}}',
        "title": f'{{"url": "u2", "title": "half \\ud83d", "text": {body}}}',
        "meta": f'{{"url": "u2", "text": {body}, "meta": {{"tags": ["ok", "\\udfff"]}}}}',
    }[field]


def write_with_a_surrogate(tmp_path, field):
    src = tmp_path / "surrogate.jsonl"
    good = json.dumps({"url": "u1", "text": PROSE})
    src.write_text(f"{good}\n{surrogate_line(field)}\n", encoding="ascii")
    return str(src)


SURROGATE_FIELDS = [("text", "D83D"), ("url", "DC00"), ("title", "D83D"), ("meta", "DFFF")]


@pytest.mark.parametrize(("field", "code"), SURROGATE_FIELDS)
def test_an_unpaired_surrogate_is_counted_as_malformed_not_fatal(tmp_path, field, code, capsys):
    src = write_with_a_surrogate(tmp_path, field)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 1
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    assert (
        f"warning: skipping line 2: field {field!r} contains an unpaired surrogate (U+{code})"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize(("field", "code"), SURROGATE_FIELDS)
@pytest.mark.parametrize("cmd", ["assess", "dedup"])
def test_assess_and_dedup_skip_an_unpaired_surrogate(tmp_path, cmd, field, code, capsys):
    """assess used to score the record while build died on it; the two must
    agree about the same file."""
    assert main([cmd, write_with_a_surrogate(tmp_path, field)]) == 0
    assert f"field {field!r} contains an unpaired surrogate" in capsys.readouterr().err


def test_strict_fails_on_an_unpaired_surrogate(tmp_path):
    src = write_with_a_surrogate(tmp_path, "text")

    assert main(["build", src, "-o", str(tmp_path / "out"), "--strict"]) == 1


def test_a_paired_surrogate_escape_is_one_character_and_is_kept(tmp_path):
    """The check must not catch the escape for a real character: a high and a
    low surrogate escape together are how an ASCII-only encoder writes U+1F600."""
    src = tmp_path / "paired.jsonl"
    body = '"\\ud83d\\ude00 ' + json.dumps(PROSE)[1:]
    src.write_text(f'{{"url": "u1", "text": {body}}}\n', encoding="ascii")
    out = tmp_path / "out"

    assert main(["build", src.as_posix(), "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert (stats["kept"], stats["malformed"]) == (1, 0)
    (record,) = [json.loads(line) for line in (out / "shard-00000.jsonl").open(encoding="utf-8")]
    assert record["text"].startswith("\U0001f600 Kubernetes")


# --------------------------------------------------------------------------
# Deeply nested records (issue #79)
#
# Three different things raised RecursionError depending on the depth and the
# interpreter, and none was caught. The worst was the middle range: on Python
# 3.11 and 3.12 a record 500 to 980 levels deep loaded, passed every stage,
# and raised from `to_dict` at the shard writer.
# --------------------------------------------------------------------------


def nested_line(depth, field="meta"):
    """A record whose field holds `depth` containers, one inside the next.

    Written by hand: json.dumps would hit the same limit these tests are about.
    """
    body = json.dumps(PROSE + " Second.")
    value = "[" * depth + "]" * depth
    return f'{{"url": "u2", "text": {body}, "{field}": {value}}}'


def write_with_nesting(tmp_path, depth, field="meta"):
    src = tmp_path / "nested.jsonl"
    good = json.dumps({"url": "u1", "text": PROSE})
    src.write_text(f"{good}\n{nested_line(depth, field)}\n", encoding="ascii")
    return str(src)


# 101 is the first depth refused. 600 is the range that reached the writer on
# 3.11 and 3.12, 1_500 is where the field walk itself overflowed, and 100_000
# is past what json.loads will decode on any supported interpreter.
@pytest.mark.parametrize("depth", [101, 600, 1_500, 100_000])
def test_a_deeply_nested_record_is_counted_as_malformed_not_fatal(tmp_path, depth, capsys):
    src = write_with_nesting(tmp_path, depth)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 1
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    err = capsys.readouterr().err
    assert "warning: skipping line 2: " in err
    assert "nested" in err
    assert "recursion" not in err.lower()


def test_the_nesting_warning_names_the_field_and_the_bound(tmp_path, capsys):
    src = write_with_nesting(tmp_path, 101, field="quality")

    assert main(["assess", src]) == 0

    assert (
        "warning: skipping line 2: field 'quality' is nested more than 100 levels deep"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("depth", [600, 100_000])
@pytest.mark.parametrize("cmd", ["assess", "dedup"])
def test_assess_and_dedup_skip_a_deeply_nested_record(tmp_path, cmd, depth, capsys):
    assert main([cmd, write_with_nesting(tmp_path, depth)]) == 0
    assert "warning: skipping line 2: " in capsys.readouterr().err


def test_strict_fails_on_a_deeply_nested_record(tmp_path):
    src = write_with_nesting(tmp_path, 600)

    assert main(["build", src, "-o", str(tmp_path / "out"), "--strict"]) == 1


def test_nesting_at_the_bound_is_kept_and_written_intact(tmp_path):
    """The bound must not cost a record it does not need to: 100 levels loads,
    and comes back out of the shard as it went in."""
    src = write_with_nesting(tmp_path, 100)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress", "--no-dedup"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["malformed"] == 0
    records = [json.loads(line) for line in (out / "shard-00000.jsonl").open(encoding="utf-8")]
    nested = next(r["meta"] for r in records if r["url"] == "u2")
    levels = 0
    while isinstance(nested, list) and nested:
        nested, levels = nested[0], levels + 1
    assert levels + 1 == 100


# --------------------------------------------------------------------------
# Usage errors are messages, not tracebacks (issue #65)
#
# A missing input, a --bands that does not divide --num-perm, and a zero
# --shard-size each raised from deep inside the run. For `build` that was
# after the output directory existed, so the writer's exit path left a valid
# manifest for a dataset of zero records behind a typo.
# --------------------------------------------------------------------------


def test_build_with_a_missing_input_creates_no_dataset(tmp_path, capsys):
    out = tmp_path / "out"
    missing = tmp_path / "nope.jsonl"

    assert main(["build", str(missing), "-o", str(out)]) == 2

    assert not out.exists()
    err = capsys.readouterr().err
    assert f"error: input not found: {missing}" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("cmd", [["assess"], ["dedup"], ["extract"]])
def test_other_commands_report_a_missing_input(tmp_path, cmd, capsys):
    missing = tmp_path / "nope"

    assert main([*cmd, str(missing)]) == 2
    assert f"error: input not found: {missing}" in capsys.readouterr().err


def test_a_directory_as_input_is_named_as_such(tmp_path, capsys):
    out = tmp_path / "out"

    assert main(["build", str(tmp_path), "-o", str(out)]) == 2

    assert not out.exists()
    assert "error: input is a directory" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", [["build", "-o", "OUT"], ["dedup"]])
def test_bands_that_do_not_divide_num_perm_are_rejected_up_front(tmp_path, cmd, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"
    argv = [str(out) if a == "OUT" else a for a in cmd]

    assert main([argv[0], src, *argv[1:], "--bands", "30"]) == 2

    assert not out.exists()
    assert "error: --bands (30) must divide --num-perm (128)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "flag",
    [
        ["--shard-size", "0"],
        ["--num-perm", "0"],
        ["--bands", "0"],
        ["--threshold", "0"],
        ["--threshold", "1.5"],
        ["--threshold", "-1"],
    ],
)
def test_out_of_range_build_flags_are_rejected_by_argparse(tmp_path, flag, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"

    with pytest.raises(SystemExit) as exc:
        main(["build", src, "-o", str(out), *flag])

    assert exc.value.code == 2
    assert not out.exists()
    assert flag[0] in capsys.readouterr().err


def test_boundary_values_that_are_valid_still_run(tmp_path):
    """threshold 1.0, one band, and one record per shard are all legitimate."""
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"

    argv = ["build", src, "-o", str(out), "--threshold", "1", "--bands", "1", "--shard-size", "1"]
    assert main(argv) == 0
    assert json.loads((out / "manifest.json").read_text())["total_records"] == 1


# --------------------------------------------------------------------------
# An output path that is a file (issue #74)
#
# #65 covered the input path. `-o` pointed at a file, most often the input
# itself, still raised FileExistsError from inside Path.mkdir.
# --------------------------------------------------------------------------


def test_output_that_is_the_input_file_is_refused_and_left_alone(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    before = (tmp_path / "in.jsonl").read_bytes()

    assert main(["build", src, "-o", src]) == 2

    err = capsys.readouterr().err
    assert f"error: output exists and is not a directory: {src}" in err
    assert "Traceback" not in err
    assert (tmp_path / "in.jsonl").read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in.jsonl"]


def test_output_below_a_file_names_the_file_in_the_way(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    notes = tmp_path / "notes.txt"
    notes.write_text("not a directory", encoding="utf-8")
    out = notes / "deep" / "ds"

    assert main(["build", src, "-o", str(out)]) == 2

    err = capsys.readouterr().err
    assert f"error: output cannot be created, {notes} is not a directory: {out}" in err
    assert notes.read_text(encoding="utf-8") == "not a directory"


def test_new_nested_and_existing_output_directories_still_work(tmp_path):
    """The check must only refuse a file. Rebuilding into a directory that is
    already there, and creating several levels at once, are both normal."""
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    nested = tmp_path / "a" / "b" / "ds"

    assert main(["build", src, "-o", str(nested)]) == 0
    assert main(["build", src, "-o", str(nested)]) == 0
    assert json.loads((nested / "manifest.json").read_text())["total_records"] == 1


def test_a_relative_output_path_is_checked_too(tmp_path, monkeypatch, capsys):
    """Path("ds").parents stops at ".", which exists; a bare name must not be
    mistaken for a blocked path, and a bare file name must still be caught."""
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    monkeypatch.chdir(tmp_path)

    assert main(["build", src, "-o", "in.jsonl"]) == 2
    assert "error: output exists and is not a directory: in.jsonl" in capsys.readouterr().err
    assert main(["build", src, "-o", "ds"]) == 0
    assert (tmp_path / "ds" / "manifest.json").exists()


# --------------------------------------------------------------------------
# Lines that are not valid UTF-8 (issue #67)
#
# Strict decoding raised from the file iterator, outside the try that counts a
# bad line, so one mis-encoded page ended the run with a traceback and build
# left a manifest for the part already written.
# --------------------------------------------------------------------------


def write_with_a_latin1_line(tmp_path):
    """Three records; the second holds a Latin-1 e-acute, which is not UTF-8."""
    good = [json.dumps({"url": u, "text": PROSE + f" {u}."}).encode() for u in ("u1", "u3")]
    bad = b'{"url": "u2", "text": "caf\xe9 ' + PROSE.encode() + b'"}'
    p = tmp_path / "in.jsonl"
    p.write_bytes(good[0] + b"\n" + bad + b"\n" + good[1] + b"\n")
    return str(p)


def test_an_undecodable_line_is_counted_as_malformed_not_fatal(tmp_path, capsys):
    src = write_with_a_latin1_line(tmp_path)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress", "--no-dedup"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 2
    assert stats["malformed"] == 1
    assert stats["seen"] == stats["kept"] + stats["dropped"] + stats["malformed"]
    err = capsys.readouterr().err
    assert "warning: skipping line 2: not valid UTF-8: byte 0xe9 at character 27" in err


def test_the_record_after_an_undecodable_line_is_still_written(tmp_path):
    src = write_with_a_latin1_line(tmp_path)
    out = tmp_path / "out"

    main(["build", src, "-o", str(out), "--no-compress", "--no-dedup"])

    urls = [
        json.loads(line)["url"]
        for line in (out / "shard-00000.jsonl").read_text().split("\n")
        if line
    ]
    assert urls == ["u1", "u3"]


@pytest.mark.parametrize("cmd", ["assess", "dedup"])
def test_assess_and_dedup_survive_an_undecodable_line(tmp_path, cmd, capsys):
    src = write_with_a_latin1_line(tmp_path)

    assert main([cmd, src]) == 0
    assert "skipping line 2: not valid UTF-8" in capsys.readouterr().err


def test_strict_fails_on_an_undecodable_line(tmp_path):
    src = write_with_a_latin1_line(tmp_path)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--strict"]) == 1
    assert (out / "stats.json").exists()


def test_an_undecodable_line_on_stdin_is_counted_too(tmp_path):
    src = write_with_a_latin1_line(tmp_path)
    out = tmp_path / "ds"
    with open(src, "rb") as fh:
        r = subprocess.run(
            [sys.executable, "-m", "websieve.cli", "build", "-", "-o", str(out), "--no-dedup"],
            stdin=fh,
            capture_output=True,
            env={**os.environ, "PYTHONUTF8": "1"},
        )

    assert r.returncode == 0
    assert b"skipping line 2: not valid UTF-8" in r.stderr
    assert json.loads((out / "stats.json").read_text())["stats"]["malformed"] == 1


def test_valid_non_ascii_text_is_untouched(tmp_path):
    """The check must reject bytes that are not UTF-8, never text that is."""
    text = PROSE + " Zürich, 東京, Kraków and an emoji 🙂 are all valid UTF-8."
    p = tmp_path / "in.jsonl"
    p.write_text(
        json.dumps({"url": "u1", "text": text}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    out = tmp_path / "out"

    assert main(["build", str(p), "-o", str(out), "--no-compress", "--no-quality"]) == 0

    record = json.loads((out / "shard-00000.jsonl").read_text(encoding="utf-8"))
    assert "Zürich, 東京, Kraków" in record["text"] and "🙂" in record["text"]
    assert json.loads((out / "stats.json").read_text())["stats"]["malformed"] == 0


# --------------------------------------------------------------------------
# A byte order mark at the start of the input (issue #69)
#
# Windows tools write one when asked for UTF-8. It is not whitespace, so the
# first record failed to parse and was counted as malformed.
# --------------------------------------------------------------------------

BOM = b"\xef\xbb\xbf"


def write_with_bom(tmp_path, docs, *, newline=b"\n"):
    p = tmp_path / "in.jsonl"
    p.write_bytes(BOM + newline.join(json.dumps(d).encode() for d in docs) + newline)
    return str(p)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_a_leading_bom_does_not_cost_the_first_record(tmp_path, newline, capsys):
    docs = [{"url": "u1", "text": PROSE}, {"url": "u2", "text": PROSE + " Second."}]
    src = write_with_bom(tmp_path, docs, newline=newline)
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-compress", "--no-dedup", "--strict"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 2
    assert stats["malformed"] == 0
    assert "skipping line" not in capsys.readouterr().err
    first = json.loads((out / "shard-00000.jsonl").read_text().split("\n")[0])
    assert first["url"] == "u1"


def test_assess_counts_the_record_behind_a_bom(tmp_path, capsys):
    src = write_with_bom(tmp_path, [{"url": "u1", "text": PROSE}])

    assert main(["assess", src]) == 0
    assert "documents   1" in capsys.readouterr().err


def test_a_leading_bom_on_stdin_is_ignored_too(tmp_path):
    src = write_with_bom(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "ds"
    with open(src, "rb") as fh:
        r = subprocess.run(
            [sys.executable, "-m", "websieve.cli", "build", "-", "-o", str(out)],
            stdin=fh,
            capture_output=True,
            env={**os.environ, "PYTHONUTF8": "1"},
        )

    assert r.returncode == 0
    assert json.loads((out / "stats.json").read_text())["stats"]["kept"] == 1


def test_a_bom_after_the_first_line_is_still_malformed(tmp_path, capsys):
    """Only a leading mark is a mark. Mid-file it is data, and not JSON."""
    good = json.dumps({"url": "u1", "text": PROSE}).encode()
    bad = BOM + json.dumps({"url": "u2", "text": PROSE + " Second."}).encode()
    p = tmp_path / "in.jsonl"
    p.write_bytes(good + b"\n" + bad + b"\n")
    out = tmp_path / "out"

    assert main(["build", str(p), "-o", str(out), "--no-compress"]) == 0

    stats = json.loads((out / "stats.json").read_text())["stats"]
    assert stats["kept"] == 1 and stats["malformed"] == 1
    assert "warning: skipping line 2" in capsys.readouterr().err


def test_a_file_that_is_only_a_bom_is_empty_not_malformed(tmp_path):
    p = tmp_path / "in.jsonl"
    p.write_bytes(BOM)
    out = tmp_path / "out"

    assert main(["build", str(p), "-o", str(out), "--strict"]) == 0
    assert json.loads((out / "stats.json").read_text())["stats"]["seen"] == 0


# --------------------------------------------------------------------------
# Stale shards from an earlier build (issue #76)
#
# A rebuild into the same directory with fewer shards left the old high
# numbered ones beside a manifest that no longer listed them, silently.
# --------------------------------------------------------------------------


def distinct_docs(n):
    return [{"url": f"u{i}", "text": f"Document number {i} opens here. {PROSE}"} for i in range(n)]


def test_build_warns_about_shards_left_by_a_larger_earlier_build(tmp_path, capsys):
    out = tmp_path / "ds"
    flags = ["-o", str(out), "--shard-size", "1", "--no-dedup"]
    big = write_input(tmp_path, distinct_docs(5))
    assert main(["build", big, *flags]) == 0
    assert "not part of this build" not in capsys.readouterr().err

    small = write_input(tmp_path, distinct_docs(1))
    assert main(["build", small, *flags]) == 0

    err = capsys.readouterr().err
    assert f"warning: 4 shard file(s) in {out} are not part of this build" in err
    assert "shard-00001.jsonl.gz, shard-00002.jsonl.gz, shard-00003.jsonl.gz, ..." in err
    assert json.loads((out / "manifest.json").read_text())["shard_count"] == 1
    assert len(list(out.glob("shard-*.jsonl.gz"))) == 5, "the warning must not delete anything"


def test_build_into_the_same_directory_twice_does_not_warn(tmp_path, capsys):
    src = write_input(tmp_path, distinct_docs(3))
    out = tmp_path / "ds"

    for _ in range(2):
        assert main(["build", src, "-o", str(out), "--shard-size", "1", "--no-dedup"]) == 0

    assert "not part of this build" not in capsys.readouterr().err
