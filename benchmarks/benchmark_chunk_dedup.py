"""Run python -m benchmarks.benchmark_chunk_dedup for a labelled, offline comparison."""

import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

from websieve.cli import main
from websieve.export.writers import read_shards


def passage(seed: int) -> str:
    # Distinct word sequences without a download or a corpus licence dependency.
    rng = random.Random(seed)
    vocabulary = [
        "river",
        "north",
        "trees",
        "wind",
        "rain",
        "water",
        "soil",
        "air",
        "land",
        "east",
        "west",
        "lake",
        "bird",
        "sea",
        "hill",
        "forest",
    ]
    return " ".join(rng.choices(vocabulary, k=500)) + "."


def compare(root: Path) -> None:
    src = root / "input.jsonl"
    with src.open("w", encoding="utf-8") as stream:
        for i in range(100):
            # Ten boilerplate families, each with one original, four exact
            # copies and five lightly edited copies. Every article is unique.
            notice = passage(i % 10)
            if i >= 50:
                words = notice.split()
                words[(i - 50) * 10] = "stream"
                notice = " ".join(words)
            text = f"# Article\n\n{passage(i + 10)}\n\n# Notice\n\n{notice}"
            print(json.dumps({"url": f"https://example.org/{i}", "text": text}), file=stream)

    for level in ("document", "chunk"):
        out = root / level
        args = ["build", str(src), "-o", str(out), "--chunk", "4096", "--dedup-level", level]
        if main(args):
            raise RuntimeError(f"build failed for {level}")
        actual = [(r["url"], r["chunk_index"]) for r in read_shards(out)]
        expected = {(f"https://example.org/{i}", 0) for i in range(100)}
        expected.update((f"https://example.org/{i}", 1) for i in range(10))
        matched = len(expected.intersection(actual))
        print(
            f"{level}: {len(actual) - matched} extra copies, {len(expected) - matched} missing originals"
        )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        compare(Path(directory))
