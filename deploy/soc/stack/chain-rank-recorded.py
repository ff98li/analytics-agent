#!/usr/bin/env python3
"""Ranking script of the release chain9 variant: answer `chain9-rank/v1` from a
recorded ranking, for exactly the same items and the same query texts.

The recorded file (version `chain9-recorded-ranking/v1`, made on the Air by
`make-recorded-ranking.py`) holds the items' id and text sha256 and one ranking per
distinct query text sha256, and neither request text nor any path.  This script checks
the whole request as `chain-rank-mem0.py` does, then answers only when the request's
items are exactly the recorded items (the same ids, and for each the same text hash)
and every query text has a recorded ranking.  Recorded rankings that no query asks for
are ignored.  It never falls back to a score of its own and never gives a partial
answer.

Options, both required and nothing else:

  recorded         the absolute path of a recorded ranking file
  recorded_sha256  64 lower-case hex characters, the sha256 of the file's bytes

Python 3.10 or newer, standard library only, one file (the protocol starts a ranking
script with `-I`, so it imports no sibling module).

On success the answer JSON is the only line on standard output.  On any failure there
is a non-zero exit code and one line on standard error that begins ``RANK_FAILED ``
and names the reason.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path

PROTOCOL_VERSION = "chain9-rank/v1"
RECORDED_VERSION = "chain9-recorded-ranking/v1"
MAX_ITEMS = 100
MAX_QUERIES = 100
MAX_BACKEND_BYTES = 4000
MAX_DETAIL_KEYS = 8
SHA256_RE = re.compile(r"[0-9a-f]{64}")
KNOWN_OPTIONS = frozenset({"recorded", "recorded_sha256"})


class RankFailed(Exception):
    """A reason to answer the caller with `RANK_FAILED` on standard error."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _fail(reason: str) -> None:
    raise RankFailed(reason)


def _safe_text(value: str) -> str:
    """A request-controlled string made safe for the one-line failure diagnostic."""

    escaped = value.encode("unicode_escape").decode("ascii", "replace")
    if len(escaped) > 120:
        escaped = escaped[:120] + "..."
    return escaped


def _utf8(value: str) -> bool:
    """A string that has UTF-8 bytes; a lone surrogate from a JSON escape has not."""

    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _finite_number(value: object) -> float | None:
    """A finite JSON number; a 401-digit integer is not one (float() would raise)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the request (BRIEF.md section 4.2) ------------------------------------------------

def _entries(value: object, limit: int, label: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        _fail(f"{label}_SHAPE")
    if not 1 <= len(value) <= limit:
        _fail(f"{label}_COUNT")
    entries: list[tuple[str, str]] = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"id", "text"}:
            _fail(f"{label}_SHAPE")
        entry_id = entry["id"]
        text = entry["text"]
        if not isinstance(entry_id, str) or not entry_id or not isinstance(text, str):
            _fail(f"{label}_SHAPE")
        if not _utf8(entry_id) or not _utf8(text):
            _fail("REQUEST_UTF8")
        entries.append((entry_id, text))
    return tuple(entries)


def parse_request(raw: bytes) -> dict:
    """Read and check one `chain9-rank/v1` request; RankFailed on anything else."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _fail("REQUEST_UTF8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        _fail("REQUEST_JSON")
    if not isinstance(value, dict):
        _fail("REQUEST_SHAPE")
    if set(value) != {"version", "items", "queries", "options"}:
        _fail("REQUEST_SHAPE")
    if value["version"] != PROTOCOL_VERSION:
        _fail("REQUEST_VERSION")
    items = _entries(value["items"], MAX_ITEMS, "ITEM")
    queries = _entries(value["queries"], MAX_QUERIES, "QUERY")
    item_ids = [item_id for item_id, _ in items]
    if len(set(item_ids)) != len(item_ids):
        _fail("ITEM_DUPLICATE")
    # Section 4.2: the items come in ascending id order.
    for earlier, later in zip(item_ids, item_ids[1:]):
        if not earlier < later:
            _fail("ITEM_ORDER")
    query_ids = [query_id for query_id, _ in queries]
    if len(set(query_ids)) != len(query_ids):
        _fail("QUERY_DUPLICATE")
    options = value["options"]
    if not isinstance(options, dict):
        _fail("OPTIONS_SHAPE")
    for key, option in options.items():
        if not isinstance(key, str) or not isinstance(option, str):
            _fail("OPTIONS_SHAPE")
        if key not in KNOWN_OPTIONS:
            _fail("OPTIONS_UNKNOWN:" + _safe_text(key))
    recorded = options.get("recorded")
    if not isinstance(recorded, str) or not recorded or not os.path.isabs(recorded):
        _fail("OPTIONS_RECORDED")
    recorded_sha256 = options.get("recorded_sha256")
    if not _is_sha256(recorded_sha256):
        _fail("OPTIONS_RECORDED_SHA256")
    return {"items": items, "queries": queries, "recorded": recorded,
            "recorded_sha256": recorded_sha256}


# -- the recorded file (the maker's format) --------------------------------------------

def _source_ok(value: object) -> bool:
    if isinstance(value, str):
        return _utf8(value)
    if isinstance(value, bool):
        return True
    return _finite_number(value) is not None


def _detail_ok(value: object) -> bool:
    if not isinstance(value, dict) or len(value) > MAX_DETAIL_KEYS:
        return False
    for key, number in value.items():
        if not isinstance(key, str) or not key or not _utf8(key):
            return False
        if _finite_number(number) is None:
            return False
    return True


def check_recorded(value: object) -> dict:
    """Validate the recorded file's whole shape; the parsed record on success."""

    if not isinstance(value, dict) or set(value) != {"version", "source", "items",
                                                      "rankings"}:
        _fail("RECORDED_SHAPE")
    if value["version"] != RECORDED_VERSION:
        _fail("RECORDED_VERSION")
    source = value["source"]
    if not isinstance(source, dict):
        _fail("RECORDED_SHAPE")
    for key, item in source.items():
        if not isinstance(key, str) or not key or not _utf8(key) or not _source_ok(item):
            _fail("RECORDED_SHAPE")
    raw_items = value["items"]
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_ITEMS:
        _fail("RECORDED_SHAPE")
    items: list[tuple[str, str]] = []
    for entry in raw_items:
        if not isinstance(entry, dict) or set(entry) != {"id", "text_sha256"}:
            _fail("RECORDED_SHAPE")
        item_id, item_hash = entry["id"], entry["text_sha256"]
        if not isinstance(item_id, str) or not item_id or not _utf8(item_id) \
                or not _is_sha256(item_hash):
            _fail("RECORDED_SHAPE")
        items.append((item_id, item_hash))
    item_ids = [item_id for item_id, _ in items]
    if len(set(item_ids)) != len(item_ids):
        _fail("RECORDED_SHAPE")
    if item_ids != sorted(item_ids):
        _fail("RECORDED_SHAPE")
    raw_rankings = value["rankings"]
    if not isinstance(raw_rankings, list) or not 1 <= len(raw_rankings) <= MAX_QUERIES:
        _fail("RECORDED_SHAPE")
    rankings: dict[str, tuple[tuple[str, float | int | None, dict | None], ...]] = {}
    previous = None
    for entry in raw_rankings:
        if not isinstance(entry, dict) or set(entry) != {"text_sha256", "ranking"}:
            _fail("RECORDED_SHAPE")
        text_hash = entry["text_sha256"]
        if not _is_sha256(text_hash):
            _fail("RECORDED_SHAPE")
        if text_hash in rankings:
            _fail("RECORDED_SHAPE")
        if previous is not None and not previous < text_hash:
            _fail("RECORDED_SHAPE")
        previous = text_hash
        raw_ranking = entry["ranking"]
        if not isinstance(raw_ranking, list) or len(raw_ranking) != len(items):
            _fail("RECORDED_SHAPE")
        ranking: list[tuple[str, float | int | None, dict | None]] = []
        seen: set[str] = set()
        for item in raw_ranking:
            if not isinstance(item, dict) or set(item) not in ({"id", "score"},
                                                              {"id", "score", "detail"}):
                _fail("RECORDED_SHAPE")
            item_id = item["id"]
            if not isinstance(item_id, str) or item_id not in item_ids \
                    or item_id in seen:
                _fail("RECORDED_SHAPE")
            score = item["score"]
            if score is not None and _finite_number(score) is None:
                _fail("RECORDED_SHAPE")
            detail = None
            if "detail" in item:
                detail = item["detail"]
                if not _detail_ok(detail):
                    _fail("RECORDED_SHAPE")
                detail = dict(detail)
            seen.add(item_id)
            ranking.append((item_id, score, detail))
        if seen != set(item_ids):
            _fail("RECORDED_SHAPE")
        rankings[text_hash] = tuple(ranking)
    return {"source": dict(source), "items": tuple(items), "rankings": rankings}


def load_recorded(path: str, recorded_sha256: str) -> dict:
    """Read the file, check its sha256 first, then its JSON and whole shape."""

    try:
        recorded_path = Path(path)
        if not recorded_path.is_file():
            _fail("RECORDED_MISSING")
        data = recorded_path.read_bytes()
    except OSError:
        _fail("RECORDED_MISSING")
    if hashlib.sha256(data).hexdigest() != recorded_sha256:
        _fail("RECORDED_SHA256")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail("RECORDED_JSON")
    return check_recorded(value)


# -- the answer ------------------------------------------------------------------------

def answer_for(request: dict, recorded: dict, recorded_sha256: str) -> dict:
    """The answer when the request's items and query texts are exactly the recorded ones."""

    recorded_hashes = dict(recorded["items"])
    request_hashes = {item_id: _text_sha256(text) for item_id, text in request["items"]}
    missing = sum(1 for item_id, _ in recorded["items"] if item_id not in request_hashes)
    extra = sum(1 for item_id in request_hashes if item_id not in recorded_hashes)
    changed = sum(1 for item_id, item_hash in request_hashes.items()
                  if item_id in recorded_hashes and recorded_hashes[item_id] != item_hash)
    if missing or extra or changed:
        _fail(f"ITEMS_DIFFER missing={missing} extra={extra} changed={changed}")
    rankings: dict[str, list[dict]] = {}
    for query_id, text in request["queries"]:
        recorded_ranking = recorded["rankings"].get(_text_sha256(text))
        if recorded_ranking is None:
            _fail("QUERY_NOT_RECORDED query=" + _safe_text(query_id))
        entries = []
        for item_id, score, detail in recorded_ranking:
            entry: dict = {"id": item_id, "score": score}
            if detail is not None:
                entry["detail"] = dict(detail)
            entries.append(entry)
        rankings[query_id] = entries
    backend: dict = {"name": "recorded", "recorded_sha256": recorded_sha256}
    for key, value in recorded["source"].items():
        backend["source_" + key] = value
    try:
        compact = json.dumps(backend, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False)
    except (TypeError, ValueError):
        _fail("BACKEND")
    if len(compact.encode("utf-8")) > MAX_BACKEND_BYTES:
        _fail("BACKEND")
    return {"version": PROTOCOL_VERSION, "backend": backend, "rankings": rankings}


def main() -> int:
    try:
        request = parse_request(sys.stdin.buffer.read())
        recorded = load_recorded(request["recorded"], request["recorded_sha256"])
        answer = answer_for(request, recorded, request["recorded_sha256"])
        payload = json.dumps(answer, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()
        return 0
    except RankFailed as exc:
        print("RANK_FAILED " + exc.reason, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - one line, no traceback, no paths
        print("RANK_FAILED INTERNAL:" + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
