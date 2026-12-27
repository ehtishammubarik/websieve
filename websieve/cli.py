"""Command line interface.

    websieve build   input.jsonl -o dataset/     full pipeline to sharded output
    websieve assess  input.jsonl                 quality report, drops nothing
    websieve dedup   input.jsonl                 duplicate clusters only
    websieve extract page.html                   HTML to text, one file

Input is JSONL with at minimum a ``url`` field and one of ``text`` or ``html``.
Reads stdin when the path is ``-``, so it composes with a crawler:

    scrapy crawl spider -o - -t jsonlines | websieve build - -o dataset/
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from . import __version__
from .checkpoint import CHECKPOINT_NAME, CheckpointError, CheckpointManager, load_checkpoint
from .chunk import semantic_chunks
from .clean.boilerplate import extract
from .dedup.minhash import deduplicate
from .export.writers import JsonlShardWriter
from .models import Document
from .pipeline import Pipeline, PipelineConfig, prepare
from .quality.heuristics import assess

if TYPE_CHECKING:
    from .pipeline import PipelineStats


def _open_input(path: str) -> TextIO:
    return sys.stdin if path == "-" else open(path, encoding="utf-8")


def _read_docs(
    path: str,
    stats: PipelineStats | None = None,
    on_progress: Callable[[PipelineStats], None] | None = None,
    resume_from: int = 0,
) -> Iterator[Document]:
    """Stream documents, skipping the first ``resume_from`` non-blank lines.

    The skipped lines were already parsed, counted, or warned about by the
    interrupted run that wrote the checkpoint; re-warning for them here would
    make the resumed run disagree with the crashed one about the same input.
    """
    fh = _open_input(path)
    try:
        records = 0
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line:
                continue
            records += 1
            if records <= resume_from:
                continue
            try:
                yield Document.from_dict(json.loads(line))
            except (json.JSONDecodeError, TypeError) as exc:
                if stats is not None:
                    stats.seen += 1
                    stats.malformed += 1
                    if on_progress is not None:
                        on_progress(stats)
                print(f"warning: skipping line {lineno}: {exc}", file=sys.stderr)
    finally:
        if fh is not sys.stdin:
            fh.close()


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _nonnegative_int(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be at least 0")
    return n


class _ProgressReporter:
    """Throttle live pipeline counters and render them to a caller-owned stream."""

    def __init__(
        self,
        every: int,
        *,
        stream: TextIO | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.every = every
        self.stream = stream or sys.stderr
        self.clock = clock
        self.started_at = clock()
        self.last_reported = 0

    def __call__(self, stats: PipelineStats) -> None:
        if (
            self.every == 0
            or stats.seen == 0
            or stats.seen % self.every
            or stats.seen == self.last_reported
        ):
            return
        elapsed = max(self.clock() - self.started_at, 1e-9)
        rate = stats.seen / elapsed
        print(
            f"{stats.seen:>7} seen   {stats.kept:>7} kept "
            f"({stats.keep_rate:.1%})   {rate:.0f} docs/s",
            file=self.stream,
        )
        self.last_reported = stats.seen


def _sample_docs(docs: Iterator[Document], n: int, rng: random.Random) -> list[Document]:
    sample: list[Document] = []
    for seen, doc in enumerate(docs, 1):
        if len(sample) < n:
            sample.append(doc)
            continue
        idx = rng.randrange(seen)
        if idx < n:
            sample[idx] = doc
    return sample


# ---------------------------------------------------------------------------


def _resolve_checkpoint_path(value: str, checkpoint_dir: str | None) -> Path:
    """``--resume PATH`` as given, or the run's own checkpoint when given bare.

    A bare filename joins ``--checkpoint-dir`` because that is where the
    interrupted run wrote it, and that is the spelling ``--resume`` with no
    value means.
    """
    if value == "":
        if checkpoint_dir is None:
            raise ValueError("--resume without a path needs --checkpoint-dir")
        return Path(checkpoint_dir) / CHECKPOINT_NAME
    path = Path(value)
    if checkpoint_dir is not None and not path.is_absolute() and len(path.parts) == 1:
        return Path(checkpoint_dir) / path
    return path


def cmd_build(args: argparse.Namespace) -> int:
    if args.chunk is not None and args.chunk_overlap >= args.chunk:
        print("error: --chunk-overlap must be smaller than --chunk", file=sys.stderr)
        return 2
    if args.checkpoint_dir is None and args.checkpoint_every is not None:
        print("error: --checkpoint-every requires --checkpoint-dir", file=sys.stderr)
        return 2
    config = PipelineConfig(
        exact_level=args.exact_level,
        near_dup_threshold=args.threshold,
        num_perm=args.num_perm,
        bands=args.bands,
        run_quality=not args.no_quality,
        run_near_dedup=not args.no_dedup,
    )
    build_params = {
        "shard_size": args.shard_size,
        "compress": not args.no_compress,
        "chunk": args.chunk,
        "chunk_overlap": args.chunk_overlap,
    }
    pipeline = Pipeline(config)
    progress = _ProgressReporter(args.progress_every)
    resumed = None
    if args.resume is not None:
        try:
            ckpt_path = _resolve_checkpoint_path(args.resume, args.checkpoint_dir)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not ckpt_path.exists():
            print(
                f"error: no checkpoint at {ckpt_path}; resume needs a build "
                "that ran with --checkpoint-dir and stopped early",
                file=sys.stderr,
            )
            return 1
        try:
            resumed = load_checkpoint(ckpt_path, config=config, build_params=build_params)
        except CheckpointError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if resumed is not None:
        try:
            pipeline.stats.restore(resumed["stats"])
            pipeline.restore_dedup_state(resumed["dedup"])
        except (KeyError, TypeError, ValueError) as exc:
            print(f"error: checkpoint state cannot be restored: {exc}", file=sys.stderr)
            return 1
        resume_from = resumed["input_offset"]
    else:
        resume_from = 0

    writer = JsonlShardWriter(
        args.output, shard_size=args.shard_size, compress=not args.no_compress
    )
    if resumed is not None:
        try:
            writer.resume_from(resumed["writer"])
        except (KeyError, TypeError, ValueError) as exc:
            print(f"error: checkpoint writer state cannot be restored: {exc}", file=sys.stderr)
            return 1

    checkpoint = None
    if args.checkpoint_dir is not None:
        checkpoint = CheckpointManager(args.checkpoint_dir, every=args.checkpoint_every or 1000)
        checkpoint.attach(pipeline, writer, config=config, build_params=build_params)
        if resumed is not None:
            checkpoint.mark_resumed(pipeline.stats.seen)

    with writer:
        docs = _read_docs(args.input, pipeline.stats, progress, resume_from=resume_from)
        for doc in pipeline.process(docs, on_progress=progress):
            if args.chunk is None:
                writer.write(doc.to_dict())
            else:
                for index, chunk in enumerate(
                    semantic_chunks(doc.text, max_chars=args.chunk, overlap=args.chunk_overlap)
                ):
                    record = doc.to_dict()
                    record.update(
                        text=chunk.text,
                        chunk_index=index,
                        heading_path=list(chunk.heading_path),
                    )
                    writer.write(record)
            if checkpoint is not None:
                checkpoint.save_if_due()
        manifest = writer.close()

    if checkpoint is not None:
        checkpoint.clear()

    stats = pipeline.stats
    report = {"stats": stats.to_dict(), "manifest": manifest, "websieve_version": __version__}
    (Path(args.output) / "stats.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )

    print(stats.render(), file=sys.stderr)
    print(
        f"\nwrote {manifest['total_records']} records "
        f"in {manifest['shard_count']} shard(s) to {args.output}",
        file=sys.stderr,
    )
    if args.strict and stats.malformed > 0:
        print(
            f"error: --strict set but {stats.malformed} malformed line(s) "
            "encountered; see stats.json",
            file=sys.stderr,
        )
        return 1
    if args.max_malformed is not None and stats.malformed > args.max_malformed:
        print(
            f"error: {stats.malformed} malformed lines exceed --max-malformed "
            f"{args.max_malformed}; see stats.json",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_assess(args: argparse.Namespace) -> int:
    total = 0
    passed = 0
    failures: dict[str, int] = {}
    docs: Iterator[Document] | list[Document] = _read_docs(args.input)
    sampled = args.sample is not None

    if sampled:
        docs = _sample_docs(docs, args.sample, random.Random(args.seed))

    for doc in docs:
        total += 1
        # Must extract and normalize first: assessing raw doc.text reports that
        # every HTML-only document fails, and contradicts what build does.
        report = assess(prepare(doc).text)
        if report.passed:
            passed += 1
        for name in report.failures:
            failures[name] = failures.get(name, 0) + 1
        if args.verbose and not report.passed:
            print(f"{doc.url}\t{','.join(report.failures)}")

    sample_note = "  (sampled from stream)" if sampled else ""
    print(f"documents   {total}{sample_note}", file=sys.stderr)
    print(
        f"would pass  {passed}  ({passed / total:.1%})" if total else "would pass  0",
        file=sys.stderr,
    )
    if failures:
        print("rule failures:", file=sys.stderr)
        for name, n in sorted(failures.items(), key=lambda kv: -kv[1]):
            print(f"  {name:28} {n}", file=sys.stderr)
    return 0


def cmd_dedup(args: argparse.Namespace) -> int:
    pairs = [(d.url, prepare(d).text) for d in _read_docs(args.input)]
    dupes = 0
    for key, is_dup, matched, sim in deduplicate(
        pairs, threshold=args.threshold, num_perm=args.num_perm, bands=args.bands
    ):
        if is_dup:
            dupes += 1
            print(f"{key}\tDUPLICATE_OF\t{matched}\t{sim:.4f}")
        elif args.verbose:
            print(f"{key}\tUNIQUE")
    print(
        f"\n{len(pairs)} documents, {dupes} near-duplicates at threshold {args.threshold}",
        file=sys.stderr,
    )
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    html = (
        sys.stdin.read()
        if args.input == "-"
        else Path(args.input).read_text(encoding="utf-8", errors="replace")
    )
    text, title = extract(html, min_block_chars=args.min_block_chars)
    if args.json:
        print(json.dumps({"title": title, "text": text}, ensure_ascii=False))
    else:
        if title:
            print(f"# {title}\n")
        print(text)
    return 0


# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    def _add_version(subp: argparse.ArgumentParser) -> None:
        subp.add_argument(
            "--version",
            action="version",
            version=f"%(prog)s {__version__}",
        )

    p = argparse.ArgumentParser(
        prog="websieve",
        description="Turn a web crawl into an ML-ready dataset.",
    )
    _add_version(p)
    sub = p.add_subparsers(dest="command", required=True)

    def add_dedup_opts(sp):
        sp.add_argument(
            "--threshold",
            type=float,
            default=0.80,
            help="Jaccard similarity above which documents are duplicates",
        )
        sp.add_argument(
            "--num-perm",
            type=int,
            default=128,
            help="MinHash permutations; higher is more accurate and slower",
        )
        sp.add_argument("--bands", type=int, default=32, help="LSH bands; must divide --num-perm")

    b = sub.add_parser("build", help="run the full pipeline to a sharded dataset")
    b.add_argument("input", help="JSONL file, or - for stdin")
    b.add_argument("-o", "--output", required=True, help="output directory")
    b.add_argument("--shard-size", type=int, default=10_000)
    b.add_argument(
        "--exact-level", default="normalized", choices=["raw", "normalized", "structural"]
    )
    b.add_argument("--no-quality", action="store_true", help="skip quality filtering")
    b.add_argument("--no-dedup", action="store_true", help="skip near-duplicate removal")
    b.add_argument("--no-compress", action="store_true", help="write plain JSONL")
    b.add_argument(
        "--chunk",
        type=_positive_int,
        metavar="CHARS",
        help="split kept documents into semantic chunks of approximately this size",
    )
    b.add_argument(
        "--chunk-overlap",
        type=_nonnegative_int,
        default=0,
        metavar="CHARS",
        help="repeat up to this much prose between adjacent chunks (default: 0)",
    )
    b.add_argument(
        "--progress-every",
        type=_nonnegative_int,
        metavar="N",
        default=10_000,
        help="report progress to stderr every N input records; 0 disables",
    )
    b.add_argument(
        "--checkpoint-dir",
        metavar="DIR",
        default=None,
        help="write periodic checkpoints to DIR so an interrupted build can resume",
    )
    b.add_argument(
        "--checkpoint-every",
        type=_positive_int,
        metavar="N",
        default=None,
        help="checkpoint every N input documents (default: 1000; requires --checkpoint-dir)",
    )
    b.add_argument(
        "--resume",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="resume an interrupted build from its checkpoint; without a path, "
        "resumes <checkpoint-dir>/checkpoint.json",
    )
    strict_group = b.add_mutually_exclusive_group()
    strict_group.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero if any input line failed to parse",
    )
    strict_group.add_argument(
        "--max-malformed",
        type=_positive_int,
        metavar="N",
        default=None,
        help="exit non-zero if more than N input lines failed to parse",
    )
    add_dedup_opts(b)
    b.set_defaults(func=cmd_build)
    _add_version(b)

    a = sub.add_parser("assess", help="quality report without dropping anything")
    a.add_argument("input", help="JSONL file, or - for stdin")
    a.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print each failing document and its failed rules",
    )
    a.add_argument(
        "--sample",
        type=_positive_int,
        metavar="N",
        help="assess a reservoir sample of N documents after reading the full stream",
    )
    a.add_argument(
        "--seed",
        type=int,
        default=0,
        help="seed for --sample so repeated assess runs are reproducible",
    )
    a.set_defaults(func=cmd_assess)
    _add_version(a)

    d = sub.add_parser("dedup", help="report near-duplicate clusters")
    d.add_argument("input", help="JSONL file, or - for stdin")
    d.add_argument("-v", "--verbose", action="store_true")
    add_dedup_opts(d)
    d.set_defaults(func=cmd_dedup)
    _add_version(d)

    e = sub.add_parser("extract", help="HTML to main-content text")
    e.add_argument("input", help="HTML file, or - for stdin")
    e.add_argument("--min-block-chars", type=int, default=25)
    e.add_argument("--json", action="store_true", help="emit JSON instead of text")
    e.set_defaults(func=cmd_extract)
    _add_version(e)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:  # pragma: no cover - shell behaviour
        return 0
    except KeyboardInterrupt:  # pragma: no cover
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
