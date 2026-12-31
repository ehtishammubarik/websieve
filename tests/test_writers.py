import gzip
from pathlib import Path

import pytest

from websieve.export.writers import JsonlShardWriter, read_shards, unlisted_shards


def records(n):
    return [{"doc_id": f"d{i}", "text": f"document {i}"} for i in range(n)]


def test_shards_split_at_the_configured_size(tmp_path):
    with JsonlShardWriter(tmp_path, shard_size=3) as w:
        w.write_all(records(7))
        m = w.close()
    assert m["shard_count"] == 3
    assert [s["records"] for s in m["shards"]] == [3, 3, 1]


def test_manifest_totals_match_records(tmp_path):
    with JsonlShardWriter(tmp_path, shard_size=4) as w:
        w.write_all(records(10))
        m = w.close()
    assert m["total_records"] == 10 == sum(s["records"] for s in m["shards"])


def test_roundtrip_preserves_order_and_content(tmp_path):
    original = records(25)
    with JsonlShardWriter(tmp_path, shard_size=6) as w:
        w.write_all(original)
    assert list(read_shards(tmp_path)) == original


def test_compressed_output_is_gzip(tmp_path):
    with JsonlShardWriter(tmp_path, shard_size=100, compress=True) as w:
        w.write_all(records(3))
    path = next(Path(tmp_path).glob("*.jsonl.gz"))
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        assert len(fh.read().strip().splitlines()) == 3


def test_uncompressed_output_is_plain(tmp_path):
    with JsonlShardWriter(tmp_path, shard_size=100, compress=False) as w:
        w.write_all(records(3))
    assert list(Path(tmp_path).glob("*.jsonl"))
    assert not list(Path(tmp_path).glob("*.gz"))


def test_unicode_survives_roundtrip(tmp_path):
    rec = [{"text": "GPU 调度 · naïve café 🚀"}]
    with JsonlShardWriter(tmp_path) as w:
        w.write_all(rec)
    assert list(read_shards(tmp_path)) == rec


def test_context_manager_flushes_partial_shard_on_exception(tmp_path):
    with pytest.raises(RuntimeError), JsonlShardWriter(tmp_path, shard_size=100) as w:
        w.write_all(records(5))
        raise RuntimeError("boom")
    # Records written before the failure must still be recoverable.
    assert len(list(read_shards(tmp_path))) == 5


def test_empty_writer_produces_valid_empty_manifest(tmp_path):
    with JsonlShardWriter(tmp_path) as w:
        m = w.close()
    assert m["total_records"] == 0 and m["shard_count"] == 0
    assert list(read_shards(tmp_path)) == []


def test_missing_manifest_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match=r"no manifest\.json"):
        list(read_shards(tmp_path))


def test_manifest_referencing_missing_shard_raises(tmp_path):
    with JsonlShardWriter(tmp_path, shard_size=2) as w:
        w.write_all(records(4))
    next(Path(tmp_path).glob("*.jsonl.gz")).unlink()
    with pytest.raises(FileNotFoundError, match="but it is missing"):
        list(read_shards(tmp_path))


def test_invalid_shard_size_raises(tmp_path):
    with pytest.raises(ValueError, match="shard_size"):
        JsonlShardWriter(tmp_path, shard_size=0)


def test_nested_output_directory_is_created(tmp_path):
    out = tmp_path / "a" / "b" / "c"
    with JsonlShardWriter(out) as w:
        w.write_all(records(2))
    assert (out / "manifest.json").exists()


# --------------------------------------------------------------------------
# Shards left behind by an earlier build (issue #76)
# --------------------------------------------------------------------------


def build(out, n, **kwargs):
    with JsonlShardWriter(out, shard_size=2, **kwargs) as w:
        w.write_all(records(n))
        return w.close()


def test_a_smaller_rebuild_leaves_shards_the_manifest_does_not_list(tmp_path):
    build(tmp_path, 10)
    manifest = build(tmp_path, 3)

    assert [s["path"] for s in manifest["shards"]] == [
        "shard-00000.jsonl.gz",
        "shard-00001.jsonl.gz",
    ]
    assert unlisted_shards(tmp_path, manifest) == [
        "shard-00002.jsonl.gz",
        "shard-00003.jsonl.gz",
        "shard-00004.jsonl.gz",
    ]
    # The reason it matters: the manifest reader is right, and a glob is not.
    assert len(list(read_shards(tmp_path))) == 3
    assert len(list(tmp_path.glob("shard-*.jsonl.gz"))) == 5


def test_a_rebuild_in_another_format_leaves_every_old_shard(tmp_path):
    build(tmp_path, 4)
    manifest = build(tmp_path, 4, compress=False)

    assert unlisted_shards(tmp_path, manifest) == ["shard-00000.jsonl.gz", "shard-00001.jsonl.gz"]


def test_a_clean_build_and_a_full_overwrite_report_nothing(tmp_path):
    assert unlisted_shards(tmp_path, build(tmp_path, 4)) == []
    assert unlisted_shards(tmp_path, build(tmp_path, 4)) == []
    assert unlisted_shards(tmp_path, build(tmp_path, 9)) == []


def test_only_this_writers_own_file_names_are_reported(tmp_path):
    """Reporting a README or a user's notes as a stale shard would teach
    people to ignore the warning."""
    manifest = build(tmp_path, 2)
    for name in ("README.md", "shard-notes.txt", "shard-1.jsonl", "other-00007.jsonl.gz"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "shard-00009.jsonl").mkdir()

    assert unlisted_shards(tmp_path, manifest) == []
    assert unlisted_shards(tmp_path, manifest, prefix="other") == ["other-00007.jsonl.gz"]


def test_nothing_is_deleted(tmp_path):
    build(tmp_path, 10)
    before = sorted(p.name for p in tmp_path.iterdir())
    unlisted_shards(tmp_path, build(tmp_path, 3))

    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_a_directory_that_does_not_exist_has_no_unlisted_shards(tmp_path):
    assert unlisted_shards(tmp_path / "absent", {"shards": []}) == []
