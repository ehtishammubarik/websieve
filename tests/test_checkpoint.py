"""Checkpoint and resume: a killed run must produce the corpus a full run would.

The tests here exercise the guarantee the feature exists for — kill a build
mid-stream, resume it, and compare the output against an uninterrupted run of
the same input — plus the refusals that keep a mismatched checkpoint from
silently corrupting a corpus.
"""

import json

import pytest

from websieve import __version__
from websieve.checkpoint import (
    FORMAT_VERSION,
    CheckpointError,
    CheckpointManager,
    load_checkpoint,
)
from websieve.cli import main
from websieve.export.writers import JsonlShardWriter, read_shards
from websieve.pipeline import Pipeline, PipelineConfig

PROSE = (
    "Kubernetes schedules GPU workloads through the NVIDIA device plugin. "
    "The plugin advertises nvidia.com/gpu as an allocatable resource on nodes. "
    "Fragmentation becomes the dominant concern once training and inference mix. "
    "MIG partitioning splits an A100 into as many as seven separate instances. "
) * 4
PROSE_SHORT = PROSE.replace(
    "MIG partitioning splits an A100 into as many as seven separate instances. ", "", 1
)
# Near PROSE enough to land above the 0.80 threshold, but a different exact hash.
PROSE_NEAR = PROSE.replace("schedules", "coordinates", 1)


def doc_text(i: int) -> str:
    return (
        f"Report {i} on shard scheduling in distributed training clusters. "
        f"The scheduler in report {i} balances GPU memory across nodes. "
        f"Checkpointing in report {i} saves optimizer state every few minutes. "
        f"Recovery in report {i} restarts workers from the latest checkpoint. "
    ) * 3


def build_input_docs():
    """A mixed stream: unique texts, exact duplicates, a near-duplicate pair,
    an empty body — the drop paths a checkpoint has to carry state for."""
    docs = []
    for i in range(10):
        docs.append({"url": f"https://example.com/{i}", "text": doc_text(i)})
        if i % 3 == 1:
            docs.append({"url": f"https://example.com/{i}-dupe", "text": doc_text(i)})
    docs.append({"url": "https://example.com/near-a", "text": PROSE})
    docs.append({"url": "https://example.com/near-b", "text": PROSE_SHORT})
    docs.append({"url": "https://example.com/empty", "text": ""})
    # crawled_at in the input keeps the pipeline fully deterministic; the
    # pipeline would otherwise stamp wall-clock times that can never match
    # between two runs.
    for k, doc in enumerate(docs):
        doc["crawled_at"] = f"2026-01-{k + 1:02d}T00:00:00+00:00"
    return docs


def write_raw_input(tmp_path):
    """Write the stream with blank and malformed lines interleaved, the way a
    real crawl arrives: a resume has to skip them without recounting them."""
    lines = []
    for k, doc in enumerate(build_input_docs()):
        lines.append(json.dumps(doc))
        if k % 3 == 1:
            lines.append("")
        if k % 5 == 2:
            lines.append("{not json")
    p = tmp_path / "in.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def crash_after(tmp_path, monkeypatch, after):
    """Run a build whose writer dies after ``after`` writes from startup, as
    an OOM kill would. Counting from construction rather than from ``total``
    keeps the kill point meaningful on a resumed run too. The context manager
    still flushes the partial shard, which is what a real crash leaves."""

    class SimulatedCrash(RuntimeError):
        pass

    class CrashingWriter(JsonlShardWriter):
        _writes = 0

        def write(self, record):
            if self._writes >= after:
                raise SimulatedCrash("simulated mid-run crash")
            self._writes += 1
            super().write(record)

    monkeypatch.setattr("websieve.cli.JsonlShardWriter", CrashingWriter)


def run_crashed_build(tmp_path, monkeypatch, src, *, every, crash_at, tag="a", extra=()):
    """Start a build that dies after ``crash_at`` writes, into its own output
    and checkpoint directories under ``tmp_path``."""
    out = tmp_path / f"ds-{tag}"
    ckpt = tmp_path / f"ckpt-{tag}"
    argv = [
        "build",
        src,
        "-o",
        str(out),
        "--checkpoint-dir",
        str(ckpt),
        "--checkpoint-every",
        str(every),
        *extra,
    ]
    crash_after(tmp_path, monkeypatch, crash_at)
    with pytest.raises(RuntimeError, match="simulated"):
        main(argv)
    monkeypatch.undo()
    return src, out, ckpt


def test_resumed_run_matches_uninterrupted_run(tmp_path, monkeypatch):
    src = write_raw_input(tmp_path)
    full_out = tmp_path / "full"
    assert main(["build", src, "-o", str(full_out)]) == 0
    full_stats = json.loads((full_out / "stats.json").read_text())

    src2, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6)
    ckpt_file = ckpt / "checkpoint.json"
    assert ckpt_file.exists()
    saved = json.loads(ckpt_file.read_text())
    assert saved["format_version"] == FORMAT_VERSION
    assert saved["websieve_version"] == __version__
    assert saved["input_offset"] > 0

    assert main(["build", src2, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 0

    assert list(read_shards(out)) == list(read_shards(full_out))
    resumed_stats = json.loads((out / "stats.json").read_text())
    assert resumed_stats["stats"] == full_stats["stats"]
    resumed_manifest = resumed_stats["manifest"]
    full_manifest = full_stats["manifest"]
    assert resumed_manifest["total_records"] == full_manifest["total_records"]
    assert resumed_manifest["shard_count"] == full_manifest["shard_count"]
    assert [s["records"] for s in resumed_manifest["shards"]] == [
        s["records"] for s in full_manifest["shards"]
    ]


def test_resume_after_second_crash_still_matches(tmp_path, monkeypatch):
    """A resume that crashes again checkpoints from its restored position, so
    resuming twice must still equal one uninterrupted run."""
    src = write_raw_input(tmp_path)
    full_out = tmp_path / "full"
    assert main(["build", src, "-o", str(full_out)]) == 0

    src2, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6, tag="a")
    # The first resume also dies, three writes in, and checkpoints again.
    crash_after(tmp_path, monkeypatch, 3)
    with pytest.raises(RuntimeError, match="simulated"):
        main(["build", src2, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"])
    monkeypatch.undo()
    # The second resume finishes the corpus.
    assert main(["build", src2, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 0

    assert list(read_shards(out)) == list(read_shards(full_out))


def test_no_checkpoint_flag_writes_nothing(tmp_path):
    src = write_raw_input(tmp_path)
    out = tmp_path / "ds"
    assert main(["build", src, "-o", str(out)]) == 0
    assert list(out.rglob("checkpoint.json")) == []


def test_completed_run_deletes_its_checkpoint(tmp_path):
    src = write_raw_input(tmp_path)
    out = tmp_path / "ds"
    ckpt = tmp_path / "ckpt"
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt)]) == 0
    assert not (ckpt / "checkpoint.json").exists()


def test_crash_before_first_checkpoint_cannot_resume(tmp_path, monkeypatch, capsys):
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=1000, crash_at=6)
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 1
    assert "no checkpoint" in capsys.readouterr().err


def test_resume_refuses_foreign_version(tmp_path, monkeypatch, capsys):
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6)
    monkeypatch.setattr("websieve.checkpoint.__version__", "9.9.9")
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 1
    err = capsys.readouterr().err
    assert "written by websieve" in err
    monkeypatch.undo()
    # With the real version the same checkpoint resumes cleanly.
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 0


def test_resume_refuses_changed_pipeline_config(tmp_path, monkeypatch, capsys):
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6)
    assert (
        main(
            [
                "build",
                src,
                "-o",
                str(out),
                "--checkpoint-dir",
                str(ckpt),
                "--resume",
                "--num-perm",
                "64",
            ]
        )
        == 1
    )
    assert "different pipeline configuration" in capsys.readouterr().err


def test_resume_refuses_changed_build_flags(tmp_path, monkeypatch, capsys):
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6)
    assert (
        main(
            [
                "build",
                src,
                "-o",
                str(out),
                "--checkpoint-dir",
                str(ckpt),
                "--resume",
                "--shard-size",
                "500",
            ]
        )
        == 1
    )
    assert "different build flags" in capsys.readouterr().err


def test_resume_refuses_corrupt_checkpoint(tmp_path, monkeypatch, capsys):
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(tmp_path, monkeypatch, src, every=3, crash_at=6)
    ckpt_file = ckpt / "checkpoint.json"
    original = ckpt_file.read_text()
    ckpt_file.write_text("{not json", encoding="utf-8")
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 1
    assert "not valid JSON" in capsys.readouterr().err

    state = json.loads(original)
    del state["dedup"]
    ckpt_file.write_text(json.dumps(state), encoding="utf-8")
    assert main(["build", src, "-o", str(out), "--checkpoint-dir", str(ckpt), "--resume"]) == 1
    assert "missing 'dedup'" in capsys.readouterr().err


def test_resume_refuses_deleted_output_shards(tmp_path, monkeypatch, capsys):
    """Closed shards hold records the resumed run never re-emits; if the
    output directory lost them, resuming would ship an incomplete corpus as
    if it were whole."""
    src = write_raw_input(tmp_path)
    src, out, ckpt = run_crashed_build(
        tmp_path, monkeypatch, src, every=3, crash_at=6, extra=("--shard-size", "2")
    )
    for shard in sorted(out.glob("shard-*.jsonl.gz"))[:-1]:
        shard.unlink()
    assert (
        main(
            [
                "build",
                src,
                "-o",
                str(out),
                "--checkpoint-dir",
                str(ckpt),
                "--resume",
                "--shard-size",
                "2",
            ]
        )
        == 1
    )
    assert "does not match this checkpoint" in capsys.readouterr().err


def test_checkpoint_every_requires_checkpoint_dir(tmp_path, capsys):
    src = write_raw_input(tmp_path)
    assert main(["build", src, "-o", str(tmp_path / "unused"), "--checkpoint-every", "5"]) == 2
    assert "--checkpoint-every requires --checkpoint-dir" in capsys.readouterr().err


def test_resume_without_path_or_checkpoint_dir_is_an_error(tmp_path, capsys):
    src = write_raw_input(tmp_path)
    assert main(["build", src, "-o", str(tmp_path / "unused"), "--resume"]) == 2
    assert "--resume without a path needs --checkpoint-dir" in capsys.readouterr().err


# -- library-level state roundtrips ------------------------------------------


def feed(pipeline, texts):
    from websieve.models import Document

    return list(pipeline.process(Document(url=f"u{i}", text=t) for i, t in enumerate(texts)))


def test_dedup_state_roundtrip_is_functional():
    """The restored index must drop the same documents the live one would,
    not merely contain the same numbers."""
    texts = [doc_text(1), PROSE, PROSE_SHORT, doc_text(2), ""]
    p1 = Pipeline(PipelineConfig())
    kept1 = feed(p1, texts)
    assert len(kept1) == 3  # doc_text(1), PROSE, doc_text(2); PROSE_SHORT is a near-dup
    state = {"stats": p1.stats.state(), "dedup": p1.dedup_state()}

    p2 = Pipeline(PipelineConfig())
    p2.stats.restore(state["stats"])
    p2.restore_dedup_state(state["dedup"])

    kept2 = feed(p2, [doc_text(1), PROSE, doc_text(1), PROSE_NEAR])
    assert kept2 == []
    # The restored counters carried p1's near-duplicate drop; the replayed
    # PROSE is an exact duplicate because the exact stage runs first, and
    # PROSE_NEAR is the case that exercises the restored LSH.
    assert p2.stats.dropped_exact_dup == 3
    assert p2.stats.dropped_near_dup == 2
    assert p2.stats.seen == p1.stats.seen + 4


def test_lsh_import_rejects_inconsistent_state():
    p = Pipeline(PipelineConfig())
    with pytest.raises(ValueError, match="outside"):
        p.restore_dedup_state({"exact": [], "lsh": {"signatures": [], "buckets": [[99, [1], []]]}})


def test_lsh_import_rejects_wrong_signature_length():
    p = Pipeline(PipelineConfig(num_perm=16, bands=4))
    with pytest.raises(ValueError, match="num_perm"):
        p.restore_dedup_state(
            {
                "exact": [],
                "lsh": {"signatures": [["k", [1, 2, 3]]], "buckets": []},
            }
        )


def test_checkpoint_manager_paces_on_input_documents(tmp_path):
    p = Pipeline(PipelineConfig())
    feed(p, [doc_text(i) for i in range(7)])
    mgr = CheckpointManager(tmp_path, every=10)
    mgr.attach(p, JsonlShardWriter(tmp_path / "unused"), config=p.config, build_params={})
    assert mgr.save_if_due() is False
    feed(p, [doc_text(i) for i in range(7, 10)])
    assert mgr.save_if_due() is True
    assert (tmp_path / "checkpoint.json").exists()
    assert json.loads((tmp_path / "checkpoint.json").read_text())["input_offset"] == 10


def test_load_checkpoint_raises_for_missing_file(tmp_path):
    with pytest.raises(CheckpointError, match="no checkpoint"):
        load_checkpoint(tmp_path / "absent.json", config=PipelineConfig(), build_params={})


# -- writer state -------------------------------------------------------------


def write_n(writer, n):
    for i in range(n):
        writer.write({"i": i})


def test_writer_resume_truncates_and_replays_plain(tmp_path):
    out = tmp_path / "ds"
    with JsonlShardWriter(out, shard_size=3, compress=False) as w:
        write_n(w, 5)  # shard 0 closed with 3, shard 1 holds 2
        state = w.snapshot_state()
        write_n(w, 3)  # writes that would be lost by the crash
    assert sorted(p.name for p in out.glob("shard-*.jsonl"))[-1] == "shard-00002.jsonl"

    fresh = JsonlShardWriter(out, shard_size=3, compress=False)
    fresh.resume_from(state)
    with fresh:
        write_n(fresh, 3)

    # The replayed records are the stream's first three again; only the
    # uninterrupted run writes i=5..7 there.
    assert [r["i"] for r in read_shards(out)] == [0, 1, 2, 3, 4, 0, 1, 2]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["total_records"] == 8
    assert [s["records"] for s in manifest["shards"]] == [3, 3, 2]


def test_writer_resume_truncates_gzip(tmp_path):
    out = tmp_path / "ds"
    with JsonlShardWriter(out, shard_size=4, compress=True) as w:
        write_n(w, 6)
        state = w.snapshot_state()
        write_n(w, 5)

    fresh = JsonlShardWriter(out, shard_size=4, compress=True)
    fresh.resume_from(state)
    with fresh:
        write_n(fresh, 2)
        fresh.close()

    assert [r["i"] for r in read_shards(out)] == [0, 1, 2, 3, 4, 5, 0, 1]


def test_writer_resume_rejects_missing_closed_shard(tmp_path):
    out = tmp_path / "ds"
    with JsonlShardWriter(out, shard_size=2, compress=False) as w:
        write_n(w, 4)
        state = w.snapshot_state()
    (out / "shard-00000.jsonl").unlink()
    with pytest.raises(ValueError, match="does not match this checkpoint"):
        JsonlShardWriter(out, shard_size=2, compress=False).resume_from(state)


def test_writer_resume_rejects_inconsistent_totals(tmp_path):
    with pytest.raises(ValueError, match="inconsistent"):
        JsonlShardWriter(tmp_path, shard_size=3, compress=False).resume_from(
            {
                "index": 1,
                "in_shard": 2,
                "total": 9,
                "shards": [{"path": "shard-00000.jsonl", "records": 3, "bytes": 10}],
            }
        )


def test_writer_resume_rejects_a_used_writer(tmp_path):
    out = tmp_path / "ds"
    w = JsonlShardWriter(out, shard_size=3, compress=False)
    with w:
        write_n(w, 1)
        with pytest.raises(ValueError, match="no output yet"):
            w.resume_from({"index": 0, "in_shard": 0, "total": 0, "shards": []})
