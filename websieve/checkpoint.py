"""Checkpoint and resume for long builds.

``build`` streams a crawl through the pipeline in one process, so a run that
dies at hour eight of twelve loses every decided drop, every kept document,
and the dedup state that made those decisions correct. The only recovery
without a checkpoint is starting over, which is why this module exists.

Two invariants matter more than the file format:

- A checkpoint is only written where no document is in flight: the caller
  saves after the writer has flushed a kept document. A resumed run replays
  at most the input since the last checkpoint, replays it deterministically,
  and therefore neither loses nor duplicates a record. The tradeoff is that a
  stretch which keeps nothing delays the next checkpoint, because there is no
  safe place to take one mid-stretch.
- The checkpoint refuses to load against a different websieve version or a
  different build configuration. Dedup state saved under one hasher seed is
  silently wrong under another, and a silently wrong dedup index is how
  duplicates survive into a training corpus.

JSON rather than pickle: the state is small next to the index it carries, and
a file a user can read is a file a user can trust.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__

if TYPE_CHECKING:
    from .export.writers import JsonlShardWriter
    from .pipeline import Pipeline, PipelineConfig

CHECKPOINT_NAME = "checkpoint.json"
FORMAT_VERSION = 1


class CheckpointError(Exception):
    """The checkpoint on disk cannot be used to resume this run."""


class CheckpointManager:
    """Write paced build checkpoints into one directory.

    Attach it to a live pipeline and writer, then call ``save_if_due`` at the
    safe points described in the module docstring. Pacing counts input
    documents via ``stats.seen``, not kept documents, so the interval means
    the same thing on a corpus that is mostly dropped.
    """

    def __init__(self, checkpoint_dir: str | os.PathLike, *, every: int = 1000) -> None:
        if every < 1:
            raise ValueError("checkpoint interval must be at least 1")
        self.dir = Path(checkpoint_dir)
        self.path = self.dir / CHECKPOINT_NAME
        self.every = every
        self._pipeline: Pipeline | None = None
        self._writer: JsonlShardWriter | None = None
        self._config: PipelineConfig | None = None
        self._build_params: dict[str, Any] | None = None
        self._last_saved_seen = 0

    def attach(
        self,
        pipeline: Pipeline,
        writer: JsonlShardWriter,
        *,
        config: PipelineConfig,
        build_params: dict[str, Any],
    ) -> None:
        self._pipeline = pipeline
        self._writer = writer
        self._config = config
        self._build_params = build_params

    def mark_resumed(self, seen: int) -> None:
        """Start pacing from a restored position instead of from zero."""
        self._last_saved_seen = seen

    def save_if_due(self) -> bool:
        """Save when ``every`` input documents have passed since the last one."""
        if self._pipeline is None:
            raise RuntimeError("attach() before save_if_due()")
        if self._pipeline.stats.seen - self._last_saved_seen < self.every:
            return False
        self.save()
        return True

    def save(self) -> None:
        """Write the full run state atomically: nothing partial is ever read back."""
        pipeline, writer = self._pipeline, self._writer
        if pipeline is None or writer is None or self._config is None:
            raise RuntimeError("attach() before save()")
        state = {
            "format_version": FORMAT_VERSION,
            "websieve_version": __version__,
            "config": asdict(pipeline.config),
            "build_params": self._build_params,
            "input_offset": pipeline.stats.seen,
            "stats": pipeline.stats.state(),
            "dedup": pipeline.dedup_state(),
            "writer": writer.snapshot_state(),
        }
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self._last_saved_seen = pipeline.stats.seen

    def clear(self) -> None:
        """Delete the checkpoint after a completed run.

        A finished run has consumed its whole input; resuming from that state
        would append nothing and only confuse whoever finds the file.
        """
        self.path.unlink(missing_ok=True)


def load_checkpoint(
    path: str | os.PathLike,
    *,
    config: PipelineConfig,
    build_params: dict[str, Any],
) -> dict[str, Any]:
    """Read and validate a checkpoint file, returning the state to restore.

    Refuses rather than adapts. Every mismatch below is one a resumed run
    would paper over with silently wrong output, and the fix is always to
    rerun with the flags the interrupted run used.
    """
    p = Path(path)
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CheckpointError(f"no checkpoint at {p}") from None
    except json.JSONDecodeError as exc:
        raise CheckpointError(f"checkpoint at {p} is not valid JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise CheckpointError(f"checkpoint at {p} is not a JSON object")

    if state.get("format_version") != FORMAT_VERSION:
        raise CheckpointError(
            f"checkpoint format {state.get('format_version')!r} is not supported "
            f"by this websieve (format {FORMAT_VERSION}); start the run over"
        )
    saved_version = state.get("websieve_version")
    if saved_version != __version__:
        raise CheckpointError(
            f"checkpoint was written by websieve {saved_version!r}, this is "
            f"{__version__!r}; dedup state is not guaranteed to carry across "
            "versions, so start the run over"
        )
    if state.get("config") != asdict(config):
        raise CheckpointError(
            "checkpoint was written with a different pipeline configuration; "
            "resume with the same flags the interrupted run used"
        )
    if state.get("build_params") != build_params:
        raise CheckpointError(
            "checkpoint was written with different build flags (shard size, "
            "compression, or chunking); resume with the same flags the "
            "interrupted run used"
        )
    for key in ("input_offset", "stats", "dedup", "writer"):
        if key not in state:
            raise CheckpointError(f"checkpoint at {p} is missing {key!r}")
    return state
