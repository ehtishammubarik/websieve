# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`build --dataset-card` writes a HuggingFace dataset card** ([#13], [#71]).
  `README.md` is written beside the shards with YAML frontmatter and the counts
  the run produced: kept and read totals, drops by stage, malformed lines, the
  quality rule histogram, the shard layout and the build settings. What the
  tool cannot know (licence, crawl dates, sources) is a `TODO(human)`
  placeholder, never a guess, and the Known limitations section is always
  present: switching a stage off adds a line to it and nothing removes one. An
  existing `README.md` is kept, with a warning that it may describe an earlier
  build. Opt-in; without the flag `build` writes what it wrote before. The
  frontmatter parses with `huggingface_hub` but has not been validated by the
  Hub itself.

### Fixed

- **A record with a wrongly typed field no longer kills the run** ([#62], [#63]).
  `{"url": "u", "text": 7}` is a JSON object, so it passed the [#33] guard, and
  then raised from inside hashing, normalization or extraction with a traceback
  naming neither the field nor the line. `url` must now be a string, and `text`
  and `html` a string or null; anything else is warned about, counted as
  malformed, and skipped, the same as any other bad line. `null` still means
  absent and still loads.
- **A mistyped path or flag is an error message, not a traceback** ([#65],
  [#66]). `build` with an input path that does not exist raised
  `FileNotFoundError` after creating the output directory, and left a
  well-formed `manifest.json` for a dataset of zero records behind a typo. A
  `--bands` that does not divide `--num-perm` and a zero `--shard-size` raised
  from inside the run the same way. All are now refused before anything is
  created, with exit code 2. `--threshold` must be in (0, 1].
- **A line that is not valid UTF-8 is counted as malformed instead of ending
  the run** ([#67], [#68]). The input was decoded strictly, so one mis-encoded
  page raised `UnicodeDecodeError` from the file iterator, outside the code that
  counts a bad line. `build`, `assess` and `dedup` died with a traceback naming
  a buffer offset, and `build` left a `manifest.json` for the part already
  written with no `stats.json` beside it. Such a line is now warned about with
  its line number and the offending byte, counted in `malformed`, and skipped,
  so `--strict` and `--max-malformed` apply to it. The bytes are not replaced
  or guessed at: nothing enters the dataset that the crawler did not produce.
- **A UTF-8 byte order mark no longer costs the first record** ([#69], [#70]).
  Windows PowerShell 5, Excel and Notepad write `EF BB BF` at the start of a
  UTF-8 file. The mark is not whitespace, so the first line failed to parse and
  its record was counted as malformed and skipped, which also made `--strict`
  fail a file with nothing wrong in it. A leading mark is now ignored, for a
  file and for stdin alike. A U+FEFF on any later line is data and is still
  reported.
- **An unpaired surrogate escape is counted as malformed instead of ending the
  run** ([#72], [#73]). `"\ud83d"` with no second half is what a crawler emits
  when text was cut at a UTF-16 code unit boundary. The line is ASCII and valid
  JSON, so it passed the [#67] check, and then raised from hashing when it was
  in `text` or `url`. In `title` or `meta` it passed every stage and the shard
  writer raised instead, leaving a `manifest.json` with no `stats.json`.
  `assess` scored the same record without complaint, so the two commands
  disagreed about one file. Such a record is now warned about with its line
  number and field, counted in `malformed`, and skipped. It is not replaced
  with U+FFFD. A correctly paired escape still loads as the character it
  encodes.
- **A deeply nested record is counted as malformed instead of ending the run**
  ([#79], [#82]). A record whose `meta` was nested a few hundred levels deep
  raised `RecursionError`. On Python 3.11 and 3.12, between about 500 and 980
  levels, it raised from `Document.to_dict` at the shard writer, after the
  record had passed every stage, leaving a `manifest.json` with no
  `stats.json`. Deeper still it raised from the check added in [#73] or from
  `json.loads`. A field nested more than 100 levels is now warned about with
  its line number and field, counted in `malformed`, and skipped. A record
  between 101 and about 480 levels used to build and no longer does.
- **A range rule that fails at the top reports the upper bound** ([#80],
  [#83]). `word_count`, `mean_word_length` and `char_count` always reported
  their lower bound as the threshold, so a document dropped for being too long
  was recorded as 100,001 words against a threshold of 50. Above the range the
  result now carries the upper bound. A pass and a failure below the range
  still carry the lower one, and which documents pass is unchanged.
- **`dedup` no longer reports documents with no text as near-duplicates**
  ([#81], [#84]). Every record that was empty after extraction was listed as a
  near-duplicate of the first such record at similarity 1.0000, because text
  with no shingles gets one fixed signature. `build` on the same file counted
  them as empty. `dedup` now leaves them out of the comparison and says how
  many there were; `-v` lists each as `EMPTY`. `build` is unchanged. Text that
  has characters but no word tokens is still open in [#81].
- **Near-dedup no longer loses track of a page whose URL appears again**
  ([#85], [#88]). The LSH index kept one signature per document id, and the id
  is derived from the URL. When a URL came through twice with different text,
  the second version replaced the first in the index, and a later copy of the
  first version was checked against the wrong signature and kept. `build` and
  `dedup` both missed it. Each candidate is now verified against the signature
  that matched. Both versions of the re-crawled URL are still kept, as before,
  and no threshold changes. `len()` of an `LSHIndex` now counts signatures, not
  distinct keys.
- **A bare `<embed>` no longer costs the rest of the page** ([#86], [#89]).
  `<embed>` is a void element with no end tag, and the extractor waited for one
  before it stopped dropping. A page with `<embed src="...">`, or the usual
  `<object><embed></object>` player markup, came out as only the text above
  the player, and in `build` as a truncated or empty record. The tag now drops
  itself and nothing after it. `<noembed>` fallback text is dropped with it,
  as `<noscript>` already was; kept, it reached the text with its tags spelled
  out on newer Python releases. Text written between `<embed>` and `</embed>`
  is now kept as ordinary content, which is how a browser reads it. Pages with
  neither tag extract exactly as before.
- **Text after an `<hr>` is no longer treated as a heading** ([#87], [#90]).
  The extractor took any two-character tag starting with `h` for a heading,
  which is `h1` to `h6` and also `hr`. A block opened by a rule was exempt
  from `min_block_chars`, so share links, bylines and captions after a rule
  were kept, and a real paragraph there was scored at half weight. Text after
  `<hr>` is now handled as text after `<br>` always was. This can remove
  text: a page made only of short fragments separated by rules used to keep
  them and now extracts as empty, which `build` counts under `empty`.
- **An output path that is a file is an error message, not a traceback**
  ([#74], [#75]). `build -o` pointed at a file, most often the input file by
  mistake, raised `FileExistsError` from inside `Path.mkdir`, and a path
  running through a file raised `NotADirectoryError`. Both are now refused up
  front with exit code 2 and a message naming the path, the same as a missing
  input ([#65]). The file is left untouched.
- **`build` warns when shards from an earlier build are left in the output
  directory** ([#76], [#77]). Rebuilding into a directory that held a larger
  build overwrote the low numbered shards and left the rest, and a rebuild
  with or without `--no-compress` left all of them, beside a manifest that
  listed neither. `read_shards()` was unaffected; a `shard-*` glob, and the
  `data_files` pattern in a generated dataset card, read both builds as one
  dataset. The leftover files are now counted and named on stderr. Nothing is
  deleted and the exit code is unchanged: whether to refuse or clean up is
  still open in [#76]. `websieve.export.writers.unlisted_shards()` does the
  same check for library callers.

## [0.1.2] - 2026-08-30

Eleven changes since 0.1.1. The theme is the arithmetic closing: a line that
fails to parse is now counted rather than vanishing, and a run can be told to
fail on that rather than quietly training on a partial corpus.

### Added

- **Live progress while `build` runs** ([#3], [#40]). `build` was silent until it
  finished, which on an hours-long corpus is indistinguishable from a hang.
  Seen, kept, keep-rate and throughput are now throttled to stderr, and the
  library exposes the same counters through a callback so an embedding caller
  can render its own. Malformed milestones are counted without needing a known
  stream length.
- **`--strict` and `--max-malformed N`** ([#23], [#31]). The malformed counter
  added in [#27] counted but never failed. `--strict` exits non-zero if any input
  line failed to parse; `--max-malformed N` tolerates a few and fails on a flood.
  Both are opt-in and the default still counts and continues.
- **`--version`, `websieve.__version__`, and version stamping in output**
  ([#24], [#32]). The installed version is now discoverable, and it is recorded in
  `manifest.json` and `stats.json` so a dataset says which build produced it.
  Contributed by @gandzekas.
- **A reproducible benchmark** ([#6], [#38]). Throughput and memory claims were
  previously unmeasured. There is now a checksum-pinned Common Crawl benchmark
  reporting per-stage speed, dedup precision and recall, and peak RSS from a
  fresh process. This is where the roughly 10.8 MiB per 1,000 documents figure
  in the ROADMAP comes from.

### Fixed

- **A valid JSON line that is not an object no longer kills the run** ([#28],
  [#33]). `[1,2,3]`, `"x"`, `42`, `true` and `null` are all valid JSON and none is
  a record. `Document.from_dict` assumed a dict, so each raised `AttributeError`
  from inside a comprehension, which `_read_docs` did not catch: one bad line
  from a writer hiccup killed an hours-long `build`, `assess` or `dedup`. Guarded
  with `isinstance` rather than by widening the `except`, so correctness does not
  depend on which exception `from_dict` happens to raise today. They are warned,
  skipped, and counted as malformed.
- **Malformed lines are counted, so the totals close** ([#23], [#27]). A line that
  failed to parse was warned about and then vanished: not in `seen`, not in any
  drop bucket, not in `stats.json`. The artifact reported a clean corpus while
  quietly missing records, which made truncation undetectable. `malformed` is now
  a peer of `dropped`, and `seen == kept + dropped + malformed` holds.
- **Quality rules adapt to the writing system** ([#1], [#19]). Every heuristic was
  derived from English and assumed words are separated by spaces, so ordinary
  Chinese, Japanese, Thai and Korean text was rejected outright with no
  indication why. Script detection over codepoint ranges, stdlib only.
- **Extraction no longer loses content on pages of many short blocks** ([#8],
  [#39]). A single high-scoring block is capped while computing the centering
  mean only, so short linked paragraphs stay eligible without weakening the
  link-density penalty or shrinking genuine long-block scores.

### Changed

- **The Scrapy example moved out of the repository root** ([#35], [#37]). A
  `setup.py` declaring a package named `project` and a `requirements.txt` pinning
  Scrapy and psycopg2 sat beside the `pyproject.toml` of a package whose headline
  claim is zero runtime dependencies, with nothing saying they belonged to the
  example. All of it now lives under `examples/immo_crawl/` with a README. The
  example itself is unchanged and still works.

### Documentation

- **ROADMAP rebuilt from what actually merged, and a Vision section added**
  ([#34], [#36]). The roadmap promised two things that had already shipped, one of
  them labelled the biggest correctness gap. Every row now names the PR that
  delivered it, each section points at its GitHub milestone, and a stated rule
  keeps them from drifting again.
- **CONTRIBUTING now tells you to claim an issue before building it** ([#29],
  [#30]). Two people built `--version` four hours apart and one had their work
  closed. Also documents that GitHub holds first-time-contributor workflows at
  `action_required`, so "no checks reported" is not a pass.

### Note on this release

0.2.0 is deliberately not this release. The 0.2 milestone means usable on a real
corpus and seven of its items are still open, so numbering this 0.2.0 would make
the ROADMAP false. See the [0.2 milestone](https://github.com/ehtishammubarik/websieve/milestone/1).

[#1]: https://github.com/ehtishammubarik/websieve/issues/1
[#3]: https://github.com/ehtishammubarik/websieve/issues/3
[#6]: https://github.com/ehtishammubarik/websieve/issues/6
[#8]: https://github.com/ehtishammubarik/websieve/issues/8
[#19]: https://github.com/ehtishammubarik/websieve/pull/19
[#23]: https://github.com/ehtishammubarik/websieve/issues/23
[#24]: https://github.com/ehtishammubarik/websieve/issues/24
[#27]: https://github.com/ehtishammubarik/websieve/pull/27
[#28]: https://github.com/ehtishammubarik/websieve/issues/28
[#29]: https://github.com/ehtishammubarik/websieve/issues/29
[#30]: https://github.com/ehtishammubarik/websieve/pull/30
[#31]: https://github.com/ehtishammubarik/websieve/pull/31
[#32]: https://github.com/ehtishammubarik/websieve/pull/32
[#33]: https://github.com/ehtishammubarik/websieve/pull/33
[#34]: https://github.com/ehtishammubarik/websieve/issues/34
[#35]: https://github.com/ehtishammubarik/websieve/issues/35
[#36]: https://github.com/ehtishammubarik/websieve/pull/36
[#37]: https://github.com/ehtishammubarik/websieve/pull/37
[#38]: https://github.com/ehtishammubarik/websieve/pull/38
[#39]: https://github.com/ehtishammubarik/websieve/pull/39
[#40]: https://github.com/ehtishammubarik/websieve/pull/40
[#13]: https://github.com/ehtishammubarik/websieve/issues/13
[#62]: https://github.com/ehtishammubarik/websieve/issues/62
[#63]: https://github.com/ehtishammubarik/websieve/pull/63
[#65]: https://github.com/ehtishammubarik/websieve/issues/65
[#66]: https://github.com/ehtishammubarik/websieve/pull/66
[#67]: https://github.com/ehtishammubarik/websieve/issues/67
[#68]: https://github.com/ehtishammubarik/websieve/pull/68
[#69]: https://github.com/ehtishammubarik/websieve/issues/69
[#70]: https://github.com/ehtishammubarik/websieve/pull/70
[#71]: https://github.com/ehtishammubarik/websieve/pull/71
[#72]: https://github.com/ehtishammubarik/websieve/issues/72
[#73]: https://github.com/ehtishammubarik/websieve/pull/73
[#74]: https://github.com/ehtishammubarik/websieve/issues/74
[#75]: https://github.com/ehtishammubarik/websieve/pull/75
[#76]: https://github.com/ehtishammubarik/websieve/issues/76
[#77]: https://github.com/ehtishammubarik/websieve/pull/77
[#79]: https://github.com/ehtishammubarik/websieve/issues/79
[#80]: https://github.com/ehtishammubarik/websieve/issues/80
[#81]: https://github.com/ehtishammubarik/websieve/issues/81
[#82]: https://github.com/ehtishammubarik/websieve/pull/82
[#83]: https://github.com/ehtishammubarik/websieve/pull/83
[#84]: https://github.com/ehtishammubarik/websieve/pull/84
[#85]: https://github.com/ehtishammubarik/websieve/issues/85
[#86]: https://github.com/ehtishammubarik/websieve/issues/86
[#87]: https://github.com/ehtishammubarik/websieve/issues/87
[#88]: https://github.com/ehtishammubarik/websieve/pull/88
[#89]: https://github.com/ehtishammubarik/websieve/pull/89
[#90]: https://github.com/ehtishammubarik/websieve/pull/90

## [0.1.1] - 2026-07-28

### Added

- `websieve assess --sample N` reads the whole input stream but evaluates a
  reservoir sample of N documents, so calibrating thresholds against a large
  crawl no longer requires a full pass. Output is marked `(sampled from
  stream)` so a sampled count cannot be mistaken for a total.
  Contributed by [@pollychen-lab](https://github.com/pollychen-lab) in
  [#10](https://github.com/ehtishammubarik/websieve/pull/10), closing
  [#4](https://github.com/ehtishammubarik/websieve/issues/4).
- `--seed` for `--sample`, defaulting to a fixed value so repeated runs are
  reproducible by default. Without it, identical invocations varied by 11
  points on a fixed corpus, which would have made the measure-change-measure
  workflow in `docs/tuning.md` report sampling noise as a real effect.

### Fixed

- `assess` and `dedup` now extract HTML before judging the text. Both read
  `Document.text` directly, which is empty for HTML-only input until extraction
  runs, so `assess` reported that every document failed `word_count` while
  `build` on the same file kept them. Two commands disagreeing about the same
  corpus is worse than either being wrong alone.

### Changed

- Release pipeline now tests the built artifact rather than only the source
  tree. The wheel and sdist are each installed into a clean environment, the
  source tree is deleted so a local import is impossible, and the suite runs
  against the installed package. Publishing goes to TestPyPI first and is
  verified there before PyPI, because PyPI versions can never be reused.
- `.github/scripts/verify_artifact.py` inspects wheel and sdist contents
  directly: no tests or keys packaged, no credential-shaped strings, zero
  runtime dependencies read from wheel metadata, and every source module
  present in the wheel.
- `scripts/verify-published.sh` verifies a published release in Docker on stock
  `python:3.x-slim` images, testing what `pip install websieve` actually
  delivers rather than an artifact CI just built.

## [0.1.0] - 2026-07-28

Initial release under the `websieve` name.

Crawl-to-dataset pipeline: boilerplate extraction, Unicode normalization, nine
Gopher and C4 quality heuristics with per-rule attribution, exact and MinHash
near-duplicate detection, GPU-aware adaptive batching, and sharded output with
verifiable manifests. The core has no runtime dependencies, enforced by CI.

[0.1.1]: https://github.com/ehtishammubarik/websieve/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/ehtishammubarik/websieve/releases/tag/v0.1.0
