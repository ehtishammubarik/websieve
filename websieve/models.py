"""Core data model.

A single ``Document`` carries a crawled page through every stage of the pipeline.
Stages never mutate in place; each returns a new document with additional fields
populated, so a run can be replayed from any intermediate shard.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

# Containers inside containers a record may hold. Not a recursion limit found
# by trial: `dataclasses.asdict` gives out near 480 levels on Python 3.11 and
# 3.12 and the JSON encoder and decoder each have their own ceiling, so the
# bound is set far below all of them and far above anything a crawler writes.
MAX_NESTING = 100


class _TooDeep(Exception):
    """Raised by the field walk so `from_dict` can name the field."""


def _unpaired_surrogate(value: Any, depth: int = 0) -> str | None:
    """Return the first lone surrogate anywhere in a decoded JSON value.

    `json.loads` accepts `"\\ud83d"` and returns a code point that is half of
    a pair: not a character, and not encodable. Containers are walked because
    `meta` is carried through untouched and reaches the writer, which encodes
    it. Nothing here raises on a type it does not know, since a library caller
    may put anything in `meta`.

    The walk is also where nesting is bounded, because it is the one place
    every carried value is visited before a stage touches it. A record a few
    hundred levels deep loaded, passed every stage, and then raised
    RecursionError from `to_dict` at the shard writer, after part of the
    dataset was on disk. See #79.
    """
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            return value[exc.start]
        return None
    if not isinstance(value, (dict, list, tuple)):
        return None
    if depth >= MAX_NESTING:
        raise _TooDeep
    if isinstance(value, dict):
        for key, item in value.items():
            found = _unpaired_surrogate(key, depth + 1) or _unpaired_surrogate(item, depth + 1)
            if found:
                return found
    else:
        for item in value:
            found = _unpaired_surrogate(item, depth + 1)
            if found:
                return found
    return None


@dataclass(slots=True)
class Document:
    """One crawled page, at whatever stage of processing it has reached.

    Attributes:
        url: Canonical URL the content came from.
        text: Extracted plain text. Empty until the clean stage runs.
        html: Raw HTML. Dropped after extraction to keep shards small.
        title: Page title if one was found.
        language: ISO 639-1 code, populated by the quality stage.
        crawled_at: ISO 8601 UTC timestamp.
        quality: Per-rule results from the quality stage.
        signatures: Hashes used by the dedup stage.
        embedding: Vector, populated only if the embed stage runs.
        meta: Anything a caller wants to carry through untouched.
    """

    url: str
    text: str = ""
    html: str | None = None
    title: str | None = None
    language: str | None = None
    crawled_at: str | None = None
    quality: dict[str, Any] = field(default_factory=dict)
    signatures: dict[str, Any] = field(default_factory=dict)
    embedding: list[float] | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def doc_id(self) -> str:
        """Stable identifier derived from the URL.

        Deliberately URL-based rather than content-based: the same page
        re-crawled later must keep its identity so callers can diff snapshots.
        Content identity is handled separately in ``signatures``.
        """
        return hashlib.sha256(self.url.encode("utf-8")).hexdigest()[:16]

    def to_dict(self, *, drop_html: bool = True) -> dict[str, Any]:
        d = asdict(self)
        if drop_html:
            d.pop("html", None)
        d["doc_id"] = self.doc_id
        return d

    def to_json(self, *, drop_html: bool = True) -> str:
        return json.dumps(self.to_dict(drop_html=drop_html), ensure_ascii=False)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Document:
        # A JSONL line can parse cleanly and still not be a record: `[1,2,3]`,
        # `"x"`, `42`, `true`, and `null` are all valid JSON. Without this
        # check the next line raises AttributeError from inside a
        # comprehension, naming `.items` rather than the actual problem, and
        # callers cannot distinguish it from a genuine bug in here.
        if not isinstance(d, dict):
            raise TypeError(f"expected a JSON object, got {type(d).__name__}")
        known = set(cls.__dataclass_fields__)
        kwargs = {k: v for k, v in d.items() if k in known}
        # An object can still carry the wrong type in a field every stage
        # touches. Left alone it surfaces as AttributeError or TypeError from
        # inside hashing, extraction or normalization, which names neither the
        # field nor the line and, being uncaught, ends the run. Only these
        # three are checked because only these three are operated on; the rest
        # are carried through as given. See #62.
        if "url" in kwargs and not isinstance(kwargs["url"], str):
            raise TypeError(f"field 'url' must be a string, got {type(kwargs['url']).__name__}")
        for name in ("text", "html"):
            value = kwargs.get(name)
            if value is not None and not isinstance(value, str):
                raise TypeError(
                    f"field {name!r} must be a string or null, got {type(value).__name__}"
                )
        # Text cut at a UTF-16 code unit boundary reaches here as a lone
        # surrogate: valid JSON, ASCII on the wire, and unusable. Hashing it
        # raises, and in a field no stage hashes it survives to the shard
        # writer and raises there, after part of the dataset is on disk. It is
        # refused rather than replaced, for the reason an undecodable byte is:
        # U+FFFD would be text the crawler never produced. See #72.
        for name, value in kwargs.items():
            try:
                lone = _unpaired_surrogate(value)
            except _TooDeep:
                raise ValueError(
                    f"field {name!r} is nested more than {MAX_NESTING} levels deep"
                ) from None
            if lone is not None:
                raise UnicodeError(
                    f"field {name!r} contains an unpaired surrogate (U+{ord(lone):04X}), "
                    "which is not valid text"
                )
        # A crawler writes null for a field it did not fill. That is absence,
        # not a defect, and `text` is typed as str everywhere downstream.
        if kwargs.get("text") is None:
            kwargs.pop("text", None)
        return cls(**kwargs)

    @classmethod
    def from_json(cls, line: str) -> Document:
        return cls.from_dict(json.loads(line))
