"""Command line interface.

    websieve build   input.jsonl -o dataset/     full pipeline to sharded output
    websieve assess  input.jsonl                 quality report, drops nothing
    websieve doctor  input.jsonl                 suggest thresholds on a sample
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
from .chunk import semantic_chunks
from .clean.boilerplate import extract
from .dedup.minhash import deduplicate
from .export.card import render_dataset_card
from .export.writers import JsonlShardWriter, unlisted_shards
from .models import Document
from .pipeline import Pipeline, PipelineConfig, prepare
from .quality.doctor import diagnose
from .quality.heuristics import assess

if TYPE_CHECKING:
    from .pipeline import PipelineStats


def _open_input(path: str) -> TextIO:
    """Open the input so that a mis-encoded line can be skipped, not fatal.

    Strict decoding raises from the file iterator, which is outside anything
    that knows what a line is: one bad byte ended the run with a traceback
    naming a buffer offset, and `build` left a manifest for the part already
    written. `surrogateescape` defers the failure so `_decoded` can attribute
    it to a line. See #67.
    """
    if path != "-":
        return open(path, encoding="utf-8", errors="surrogateescape")
    # Only the error handler changes; the encoding stays whatever the
    # environment chose. A replaced stdin (a StringIO in a test or an embedding
    # caller) is already decoded and has nothing to reconfigure.
    reconfigure = getattr(sys.stdin, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="surrogateescape")
    return sys.stdin


def _decoded(line: str) -> str:
    """Return the line unchanged, or raise naming the byte that is not UTF-8.

    The escaped bytes cannot be left in: they parse as JSON, survive into
    `text`, and then raise from hashing several stages later. Replacing them
    would be worse, because the dataset would hold text the crawler never
    produced and nothing would say so.
    """
    try:
        line.encode("utf-8")
    except UnicodeEncodeError as exc:
        # surrogateescape maps an undecodable byte 0xNN to U+DCNN.
        byte = ord(line[exc.start]) & 0xFF
        raise UnicodeError(
            f"not valid UTF-8: byte 0x{byte:02x} at character {exc.start + 1}"
        ) from None
    return line


def _parsed(line: str) -> object:
    """Parse one line, turning the decoder's own depth limit into a bad line.

    Past a few thousand levels `json.loads` raises RecursionError before
    `Document.from_dict` can apply its bound. RecursionError is not a
    ValueError, so it went past the handler that counts a bad line and ended
    the run. The message is replaced because the interpreter's one describes
    its stack, not the record. See #79.
    """
    try:
        return json.loads(line)
    except RecursionError:
        raise ValueError("nested too deeply to parse") from None


def _read_docs(
    path: str,
    stats: PipelineStats | None = None,
    on_progress: Callable[[PipelineStats], None] | None = None,
) -> Iterator[Document]:
    fh = _open_input(path)
    try:
        for lineno, line in enumerate(fh, 1):
            if lineno == 1:
                # Windows tools write a byte order mark when asked for UTF-8.
                # It is not whitespace, so strip() leaves it, and json.loads
                # then rejects a first record with nothing wrong in it. Only
                # the first line: anywhere else U+FEFF is data. See #69.
                line = line.removeprefix("\ufeff")
            line = line.strip()
            if not line:
                continue
            try:
                yield Document.from_dict(_parsed(_decoded(line)))
            except (ValueError, TypeError) as exc:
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


def _unit_interval(value: str) -> float:
    x = float(value)
    if not 0.0 < x <= 1.0:
        raise argparse.ArgumentTypeError("must be greater than 0 and at most 1")
    return x


def _usage_error(args: argparse.Namespace) -> str | None:
    """Why this invocation cannot run, or None if it can.

    Checked before any command starts because `build` creates its output
    directory and writes a manifest on the way out. A mistyped input path used
    to leave behind a well-formed manifest for a dataset of zero records, which
    anything checking for the file rather than the exit code reads as a
    dataset. The flag checks are here for the other half of the same reason:
    the constructors that enforce them raise after that directory exists.
    The output path is checked for a plainer reason: `-o` pointed at a file,
    most often the input file, raised from inside `Path.mkdir`. See #74.
    """
    path = args.input
    if path != "-":
        if not Path(path).exists():
            return f"input not found: {path}"
        if Path(path).is_dir():
            return f"input is a directory, expected a file: {path}"
    output = getattr(args, "output", None)
    if output is not None:
        # mkdir(parents=True) raises on the first existing thing in the way
        # that is not a directory. The nearest existing ancestor decides it;
        # anything above that one is a directory by construction.
        out = Path(output)
        blocker = next((p for p in (out, *out.parents) if p.exists()), None)
        if blocker is not None and not blocker.is_dir():
            if blocker == out:
                return f"output exists and is not a directory: {output}"
            return f"output cannot be created, {blocker} is not a directory: {output}"
    num_perm, bands = getattr(args, "num_perm", None), getattr(args, "bands", None)
    if num_perm is not None and bands is not None and num_perm % bands != 0:
        return f"--bands ({bands}) must divide --num-perm ({num_perm})"
    return None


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


def cmd_build(args: argparse.Namespace) -> int:
    if args.chunk is not None and args.chunk_overlap >= args.chunk:
        print("error: --chunk-overlap must be smaller than --chunk", file=sys.stderr)
        return 2
    config = PipelineConfig(
        exact_level=args.exact_level,
        near_dup_threshold=args.threshold,
        num_perm=args.num_perm,
        bands=args.bands,
        run_quality=not args.no_quality,
        run_near_dedup=not args.no_dedup,
    )
    pipeline = Pipeline(config)
    progress = _ProgressReporter(args.progress_every)

    with JsonlShardWriter(
        args.output, shard_size=args.shard_size, compress=not args.no_compress
    ) as writer:
        docs = _read_docs(args.input, pipeline.stats, progress)
        for doc in pipeline.process(docs, on_progress=progress):
            if args.chunk is None:
                writer.write(doc.to_dict())
                continue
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
        manifest = writer.close()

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
    stale = unlisted_shards(args.output, manifest)
    if stale:
        shown = ", ".join(stale[:3]) + (", ..." if len(stale) > 3 else "")
        print(
            f"warning: {len(stale)} shard file(s) in {args.output} are not part of this "
            f"build and are not in manifest.json: {shown}. They are from an earlier "
            "build; anything that globs the directory will read them. Remove them, "
            "or build into an empty directory.",
            file=sys.stderr,
        )
    if args.dataset_card:
        _write_dataset_card(args, stats.to_dict(), manifest)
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


def _write_dataset_card(args: argparse.Namespace, stats: dict, manifest: dict) -> None:
    """Write README.md beside the shards, unless one is already there.

    An existing README is left alone because the card is meant to be edited:
    the licence and the provenance are filled in by hand, and a rebuild that
    silently reset them to placeholders would undo the only part of the card a
    person wrote. The cost is that the kept card can describe an older build,
    so that is said on stderr rather than left to be discovered.
    """
    path = Path(args.output) / "README.md"
    if path.exists():
        print(
            f"warning: {path} already exists and was not overwritten; its numbers "
            "may describe an earlier build. Remove it to generate a new card.",
            file=sys.stderr,
        )
        return
    settings = {
        "exact_level": args.exact_level,
        "run_quality": not args.no_quality,
        "run_near_dedup": not args.no_dedup,
        "near_dup_threshold": args.threshold,
        "num_perm": args.num_perm,
        "bands": args.bands,
        "chunk": args.chunk,
        "chunk_overlap": args.chunk_overlap if args.chunk is not None else None,
    }
    card = render_dataset_card(stats, manifest, version=__version__, settings=settings)
    path.write_text(card, encoding="utf-8")
    print(f"wrote dataset card to {path}; it has fields to fill in by hand", file=sys.stderr)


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


def cmd_doctor(args: argparse.Namespace) -> int:
    sample = _sample_docs(_read_docs(args.input), args.sample, random.Random(args.seed))
    report = diagnose(prepare(doc).text for doc in sample)
    if args.json:
        print(json.dumps(report))
        return 0

    if not sample:
        print("No documents sampled.")
        return 0
    print(f"Quality pass rate  {report['passed']}/{report['sampled']} ({report['keep_rate']:.1%})")
    print("Suggested changes, one at a time. No settings changed.")
    for row in report["rules"]:
        label = f"{row['name']} {row['parameter']}={row['threshold']}"
        dist = row["distribution"]
        if dist is None:
            print(f"{label}  not applicable to this sample")
            continue
        print(
            f"{label}  {row['failed']}/{row['count']} failed, "
            f"min/median/max {dist['min']}/{dist['median']}/{dist['max']}, "
            f"suggest {row['suggested_threshold']} "
            f"(+{row['recovered']} docs, {row['keep_rate_delta'] * 100:+.1f} pp)"
        )
    return 0


def cmd_dedup(args: argparse.Namespace) -> int:
    pairs: list[tuple[str, str]] = []
    empty = 0
    for doc in _read_docs(args.input):
        text = prepare(doc).text
        if not text:
            # Text with no shingles gets one fixed sentinel signature, so every
            # empty document compared as identical to the first and the report
            # listed failed extractions as near-duplicates at 1.0000. `build`
            # drops these as empty before dedup sees them; the two commands
            # must describe the same corpus the same way. See #81.
            empty += 1
            if args.verbose:
                print(f"{doc.url}\tEMPTY")
            continue
        pairs.append((doc.url, text))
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
        f"\n{len(pairs) + empty} documents, {dupes} near-duplicates at threshold {args.threshold}",
        file=sys.stderr,
    )
    if empty:
        print(
            f"{empty} had no text after extraction and were not compared; "
            "build counts these as empty",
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
            type=_unit_interval,
            default=0.80,
            help="Jaccard similarity above which documents are duplicates",
        )
        sp.add_argument(
            "--num-perm",
            type=_positive_int,
            default=128,
            help="MinHash permutations; higher is more accurate and slower",
        )
        sp.add_argument(
            "--bands", type=_positive_int, default=32, help="LSH bands; must divide --num-perm"
        )

    b = sub.add_parser("build", help="run the full pipeline to a sharded dataset")
    b.add_argument("input", help="JSONL file, or - for stdin")
    b.add_argument("-o", "--output", required=True, help="output directory")
    b.add_argument("--shard-size", type=_positive_int, default=10_000)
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
        "--dataset-card",
        action="store_true",
        help="write README.md in the HuggingFace dataset-card format beside the shards",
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

    doctor = sub.add_parser("doctor", help="suggest quality thresholds without changing settings")
    doctor.add_argument("input", help="JSONL file, or - for stdin")
    doctor.add_argument(
        "--sample",
        type=_positive_int,
        default=1000,
        metavar="N",
        help="sample up to N documents from the full stream (default 1000)",
    )
    doctor.add_argument("--seed", type=int, default=0, help="sampling seed (default 0)")
    doctor.add_argument("--json", action="store_true", help="emit JSON instead of text")
    doctor.set_defaults(func=cmd_doctor)
    _add_version(doctor)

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
    problem = _usage_error(args)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except BrokenPipeError:  # pragma: no cover - shell behaviour
        return 0
    except KeyboardInterrupt:  # pragma: no cover
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
