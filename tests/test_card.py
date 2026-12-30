import itertools
import json

import pytest

from websieve.cli import main
from websieve.export.card import TODO, render_dataset_card, size_category

PROSE = (
    "Kubernetes schedules GPU workloads through the NVIDIA device plugin. "
    "The plugin advertises nvidia.com/gpu as an allocatable resource on nodes. "
    "Fragmentation becomes the dominant concern once training and inference mix. "
    "MIG partitioning splits an A100 into as many as seven separate instances. "
) * 4

STATS = {
    "seen": 50_000,
    "kept": 18_342,
    "dropped": 31_646,
    "malformed": 12,
    "keep_rate": 0.3668,
    "dropped_by_stage": {
        "empty": 240,
        "exact_duplicate": 9_884,
        "quality": 14_022,
        "near_duplicate": 7_500,
    },
    "quality_failures": {"word_count": 9_001, "stop_words": 6_400},
}

MANIFEST = {
    "format": "jsonl.gz",
    "total_records": 18_342,
    "shard_count": 2,
    "shard_size": 10_000,
    "shards": [
        {"path": "shard-00000.jsonl.gz", "records": 10_000, "bytes": 1},
        {"path": "shard-00001.jsonl.gz", "records": 8_342, "bytes": 1},
    ],
}

LIMITATIONS = [
    "## Known limitations",
    "**No PII removal was performed.**",
    "**No licence detection was performed.**",
    "**No check for harmful, unlawful or copyrighted content was performed.**",
    "**Filtering is heuristic.**",
    "Review before publishing.",
]


def card(**kwargs):
    kwargs.setdefault("version", "9.9.9")
    return render_dataset_card(
        kwargs.pop("stats", STATS), kwargs.pop("manifest", MANIFEST), **kwargs
    )


def frontmatter(text):
    """The lines between the two `---` fences, comments removed."""
    lines = text.split("\n")
    assert lines[0] == "---"
    end = lines.index("---", 1)
    return [line for line in lines[1:end] if not line.startswith("#")]


def write_input(tmp_path, docs):
    p = tmp_path / "in.jsonl"
    p.write_text("\n".join(json.dumps(d) for d in docs) + "\n", encoding="utf-8")
    return str(p)


# -- frontmatter -----------------------------------------------------------


def test_frontmatter_is_the_huggingface_card_fields_and_nothing_else():
    assert frontmatter(card()) == [
        "license: unknown",
        "size_categories:",
        "- 10K<n<100K",
        "task_categories:",
        "- text-generation",
        "configs:",
        "- config_name: default",
        '  data_files: "shard-*.jsonl.gz"',
    ]


@pytest.mark.parametrize(
    ("records", "label"),
    [
        (0, "n<1K"),
        (999, "n<1K"),
        (1_000, "1K<n<10K"),
        (9_999, "1K<n<10K"),
        (10_000, "10K<n<100K"),
        (999_999, "100K<n<1M"),
        (1_000_000, "1M<n<10M"),
        (999_999_999_999, "100B<n<1T"),
        (1_000_000_000_000, "n>1T"),
    ],
)
def test_size_category_buckets_change_exactly_at_the_boundary(records, label):
    assert size_category(records) == label


def test_size_category_counts_records_not_documents():
    """Chunking multiplies records; the Hub's bucket is about what is in the files."""
    manifest = {**MANIFEST, "total_records": 250_000}
    assert "- 100K<n<1M" in frontmatter(card(manifest=manifest, settings={"chunk": 512}))


def test_data_files_follows_the_format_and_prefix_actually_written():
    manifest = {
        **MANIFEST,
        "format": "jsonl",
        "shards": [{"path": "part-00000.jsonl", "records": 18_342, "bytes": 1}],
    }
    assert '  data_files: "part-*.jsonl"' in frontmatter(card(manifest=manifest))


# -- what the tool cannot know ---------------------------------------------


def test_the_licence_is_never_guessed():
    text = card()
    assert "license: unknown" in frontmatter(text)
    assert f"# {TODO}: set the licence" in text


def test_everything_the_tool_cannot_know_is_a_marked_placeholder():
    text = card()
    for line in (
        f"# {TODO}: dataset name",
        f"- Crawl dates: {TODO}",
        f"- Sources and how they were selected: {TODO}",
        f"- Crawler, and whether it honoured robots.txt and site terms: {TODO}",
    ):
        assert line in text


def test_crawled_at_is_not_presented_as_evidence_of_the_crawl_date():
    assert "it is not evidence of when a page was" in card()


# -- the limitations section -----------------------------------------------


@pytest.mark.parametrize(
    ("run_quality", "run_near_dedup", "chunk"),
    list(itertools.product([True, False], [True, False], [None, 512])),
)
def test_limitations_are_present_whole_under_every_setting(run_quality, run_near_dedup, chunk):
    text = card(
        settings={"run_quality": run_quality, "run_near_dedup": run_near_dedup, "chunk": chunk}
    )
    for line in LIMITATIONS:
        assert line in text
    assert text.index("## Known limitations") > text.index("## Provenance")


def test_limitations_are_present_with_no_settings_and_an_empty_build():
    empty_stats = {"seen": 0, "kept": 0, "malformed": 0, "dropped_by_stage": {}}
    empty_manifest = {"format": "jsonl.gz", "total_records": 0, "shard_count": 0, "shards": []}
    text = card(stats=empty_stats, manifest=empty_manifest)
    for line in LIMITATIONS:
        assert line in text
    assert "0 documents kept from 0 read. The input was empty." in text


def test_switching_a_stage_off_adds_a_limitation_and_removes_none():
    base = card(settings={"run_quality": True, "run_near_dedup": True})
    off = card(settings={"run_quality": False, "run_near_dedup": False})

    assert "switched off" not in base
    assert "**Quality filtering was switched off for this build.**" in off
    assert "**Near-duplicate removal was switched off for this build.**" in off
    assert len(off.split("## Known limitations")[1]) > len(base.split("## Known limitations")[1])


# -- composition -----------------------------------------------------------


def test_composition_reports_the_counts_it_was_given():
    text = card()
    assert "18,342 documents kept from 50,000 read (36.7%)." in text
    assert "| empty after extraction | 240 |" in text
    assert "| exact duplicate | 9,884 |" in text
    assert "| quality | 14,022 |" in text
    assert "| near duplicate | 7,500 |" in text
    assert "could not be parsed and were skipped: 12." in text
    assert "| `word_count` | 9,001 |" in text
    assert "websieve](https://github.com/ehtishammubarik/websieve) 9.9.9." in text


def test_a_chunked_build_says_records_are_not_documents():
    manifest = {**MANIFEST, "total_records": 61_000}
    text = card(manifest=manifest, settings={"chunk": 512})
    assert "Kept documents were split into 61,000 chunk records" in text
    assert "split into" not in card()


def test_settings_are_recorded_and_unset_ones_left_out():
    text = card(settings={"exact_level": "normalized", "chunk": None, "bands": 32})
    assert "| `exact_level` | `normalized` |" in text
    assert "| `bands` | `32` |" in text
    assert "`chunk`" not in text


# -- the build flag --------------------------------------------------------


def test_build_writes_no_card_unless_asked(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out)]) == 0
    assert not (out / "README.md").exists()


def test_build_card_matches_stats_json(tmp_path, capsys):
    docs = [
        {"url": "u1", "text": PROSE},
        {"url": "u2", "text": PROSE},
        {"url": "u3", "text": PROSE + " A third and different document."},
        {"url": "u4", "text": "too short"},
    ]
    src = write_input(tmp_path, docs)
    with open(src, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--no-dedup", "--dataset-card"]) == 0

    report = json.loads((out / "stats.json").read_text())
    stats = report["stats"]
    text = (out / "README.md").read_text(encoding="utf-8")
    assert f"{stats['kept']} documents kept from {stats['seen']} read" in text
    assert f"| exact duplicate | {stats['dropped_by_stage']['exact_duplicate']} |" in text
    assert f"| quality | {stats['dropped_by_stage']['quality']} |" in text
    assert f"could not be parsed and were skipped: {stats['malformed']}." in text
    assert stats["dropped_by_stage"]["exact_duplicate"] == 1 and stats["malformed"] == 1
    assert f"websieve) {report['websieve_version']}." in text
    assert '  data_files: "shard-*.jsonl.gz"' in text
    assert "| `run_near_dedup` | `False` |" in text
    assert "**Near-duplicate removal was switched off for this build.**" in text
    assert "wrote dataset card to" in capsys.readouterr().err


def test_build_card_for_plain_and_chunked_output(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"

    args = ["build", src, "-o", str(out), "--no-compress", "--chunk", "200", "--dataset-card"]
    assert main(args) == 0

    manifest = json.loads((out / "manifest.json").read_text())
    text = (out / "README.md").read_text(encoding="utf-8")
    assert manifest["total_records"] > 1
    assert '  data_files: "shard-*.jsonl"' in text
    assert f"split into {manifest['total_records']} chunk records" in text
    assert "| `chunk` | `200` |" in text


def test_an_existing_readme_is_kept_and_the_user_is_told(tmp_path, capsys):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    out = tmp_path / "out"
    out.mkdir()
    (out / "README.md").write_text("license: cc-by-4.0, filled in by hand\n", encoding="utf-8")

    assert main(["build", src, "-o", str(out), "--dataset-card"]) == 0

    assert (out / "README.md").read_text(encoding="utf-8") == (
        "license: cc-by-4.0, filled in by hand\n"
    )
    err = capsys.readouterr().err
    assert "already exists and was not overwritten" in err
    assert "wrote dataset card" not in err


def test_the_card_is_written_before_a_strict_failure(tmp_path):
    src = write_input(tmp_path, [{"url": "u1", "text": PROSE}])
    with open(src, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    out = tmp_path / "out"

    assert main(["build", src, "-o", str(out), "--strict", "--dataset-card"]) == 1
    assert "skipped: 1." in (out / "README.md").read_text(encoding="utf-8")
