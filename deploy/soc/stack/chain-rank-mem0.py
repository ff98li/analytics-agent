#!/usr/bin/env python3
"""Ranking script of line M for release chain9: Mem0 (`mem0ai`), protocol chain9-rank/v1.

One file, standard library only at import time; the library is imported inside the
ranking step, after the request was read and checked.  This file speaks the protocol of
BRIEF.md section 4 and does what section 8.2 asks:

- one in-memory Qdrant collection per call, one `Memory` per call, everything local;
- one `add(..., infer=False)` per item, one `search(top_k=len(items), threshold=0.0)` per
  query, the library's own hybrid score (dense cosine and BM25) as shipped;
- every item of the request appears exactly once in every ranking, or the call fails with
  a `RANK_FAILED` line on standard error (no partial answer, no null, no fallback).

The option `scoring` selects what the answer ranks by (release chain9 variant, 2026-11-29):
absent is Mem0's own combined score, `hybrid` the same ranking with the backend key, and
`semantic` the embedding part `score_details["semantic_score"]` alone.  `semantic` is not
Mem0's own ranking: the adds, the searches, the BM25 check and the completeness check run
exactly as today, only what is returned changes.

The threshold: mem0ai 2.2.1 validates `threshold` in `[0.0, 1.0]` (mem0/memory/main.py,
`_validate_search_params`), so the brief's `-1.0` cannot be passed; 0.0 is the smallest
value the library accepts and is what the lead approved on 2026-11-29.  The semantic
score is still gated by that value, so an item whose raw cosine is below 0.0 is dropped
by the library; the missing item is then reported as a failed call.

The BM25 check reads two private attributes of `mem0.vector_stores.qdrant.Qdrant`
(`_has_bm25_slot`, `_get_bm25_encoder`), so it is only valid for mem0ai 2.2.1.  The script
therefore checks the installed mem0ai version at start-up and refuses any other version.

Standard output carries the answer JSON and nothing else.  Whatever the library prints
during the ranking step is redirected to standard error.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import sys
from pathlib import Path

PROTOCOL_VERSION = "chain9-rank/v1"
MEM0_VERSION = "2.2.1"
MAX_ITEMS = 100
MAX_QUERIES = 100
KNOWN_OPTIONS = frozenset({"model_dir", "scoring"})
SCORING_VALUES = ("hybrid", "semantic")
USER_ID = "chain9-pool"
COLLECTION_NAME = "chain9"
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_REPO = "Qdrant/bge-small-en-v1.5-onnx-Q"
EMBEDDING_DIMS = 384
# mem0ai 2.2.1 rejects anything below 0.0; see the module docstring.
THRESHOLD = 0.0
CLOSED_LLM_BASE_URL = "http://127.0.0.1:9/v1"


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


# -- the request (section 4.2) ---------------------------------------------------------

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
    scoring = options.get("scoring")
    if scoring is not None and scoring not in SCORING_VALUES:
        _fail("OPTIONS_SCORING")
    model_dir = options.get("model_dir")
    if not isinstance(model_dir, str) or not model_dir:
        _fail("OPTIONS_MODEL_DIR")
    return {"items": items, "queries": queries, "model_dir": model_dir,
            "scoring": scoring}


# -- the model directory and the library version (pre-flight) --------------------------

def find_onnx(model_dir: str) -> str:
    """The one ONNX weight file under the fastembed cache directory."""

    path = Path(model_dir)
    if not path.is_dir():
        _fail("MODEL_DIR_MISSING")
    try:
        if not any(path.iterdir()):
            _fail("MODEL_DIR_EMPTY")
    except OSError:
        _fail("MODEL_DIR_UNREADABLE")
    candidates = sorted(entry for entry in path.rglob("*.onnx") if entry.is_file())
    if len(candidates) != 1:
        _fail("MODEL_DIR_ONNX")
    return str(candidates[0])


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_library_version() -> str:
    """Only mem0ai 2.2.1 has the internal attributes this script relies on."""

    try:
        found = importlib.metadata.version("mem0ai")
    except importlib.metadata.PackageNotFoundError:
        _fail("MEM0_VERSION:absent")
    if found != MEM0_VERSION:
        _fail("MEM0_VERSION:" + found)
    return found


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "absent"


def _finite_number(value: object) -> float | None:
    """A finite number; a 401-digit integer is not one (float() would raise)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


# -- the ranking step (section 8.2) ----------------------------------------------------

CONFIG = {
    "vector_store": {
        "provider": "qdrant",
        "config": {
            "collection_name": COLLECTION_NAME,
            "embedding_model_dims": EMBEDDING_DIMS,
            "path": ":memory:",
        },
    },
    "embedder": {
        "provider": "fastembed",
        "config": {"model": EMBEDDING_MODEL, "embedding_dims": EMBEDDING_DIMS},
    },
    "llm": {"provider": "vllm", "config": {"vllm_base_url": CLOSED_LLM_BASE_URL}},
    "history_db_path": ":memory:",
}


def _check_bm25(memory: object) -> None:
    """Fail unless the Qdrant store really uses its BM25 half (mem0ai 2.2.1 only)."""

    store = getattr(memory, "vector_store", None)
    if store is None or not getattr(store, "_has_bm25_slot", False):
        _fail("BM25_INACTIVE")
    encoder_of_store = getattr(store, "_get_bm25_encoder", None)
    if encoder_of_store is None:
        _fail("BM25_INACTIVE")
    try:
        encoder = encoder_of_store()
    except Exception:  # noqa: BLE001 - a load failure is a failed call, not a crash
        _fail("BM25_INACTIVE")
    if encoder is None or type(encoder).__name__ != "SparseTextEmbedding":
        _fail("BM25_INACTIVE")


def _add_item(memory: object, item_id: str, text: str) -> None:
    try:
        result = memory.add(text, user_id=USER_ID, metadata={"episode_id": item_id},
                            infer=False)
    except Exception as exc:  # noqa: BLE001 - reported as a failed call
        _fail("ADD:" + type(exc).__name__)
    if not isinstance(result, dict):
        _fail("ADD_RESULT")
    stored = result.get("results")
    if not isinstance(stored, list) or len(stored) != 1:
        _fail("ADD_RESULT")
    entry = stored[0]
    if not isinstance(entry, dict) or entry.get("memory") != text:
        _fail("ADD_RESULT")


def _ranking_of(query_id: str, item_ids: tuple[str, ...], result: object) -> tuple[
        list[dict], bool]:
    """One query's per-item records, checked; the second value says an entity boost was
    seen.  Every record keeps the parts: Mem0's combined score and the two parts it is
    made of."""

    if not isinstance(result, dict) or not isinstance(result.get("results"), list):
        _fail("SEARCH_SHAPE:" + _safe_text(query_id))
    by_id: dict[str, dict] = {}
    entity_boost = False
    for hit in result["results"]:
        if not isinstance(hit, dict):
            _fail("SEARCH_SHAPE:" + _safe_text(query_id))
        metadata = hit.get("metadata")
        episode_id = metadata.get("episode_id") if isinstance(metadata, dict) else None
        if not isinstance(episode_id, str) or episode_id not in item_ids:
            _fail("SEARCH_UNKNOWN:" + _safe_text(query_id))
        if episode_id in by_id:
            _fail("SEARCH_DUPLICATE:" + _safe_text(query_id))
        score = _finite_number(hit.get("score"))
        if score is None:
            _fail("SEARCH_SCORE:" + _safe_text(query_id))
        details = hit.get("score_details")
        if not isinstance(details, dict):
            _fail("SEARCH_DETAILS:" + _safe_text(query_id))
        semantic = _finite_number(details.get("semantic_score"))
        bm25 = _finite_number(details.get("bm25_score"))
        if semantic is None or bm25 is None:
            _fail("SEARCH_DETAILS:" + _safe_text(query_id))
        entity = _finite_number(details.get("entity_boost")) or 0.0
        if entity != 0.0:
            entity_boost = True
        by_id[episode_id] = {"id": episode_id, "score": score,
                             "detail": {"semantic": semantic, "bm25": bm25}}
    missing = [item_id for item_id in item_ids if item_id not in by_id]
    if missing:
        # The lead's ruling of 2026-11-29: name the query and how many items are missing.
        _fail(f"RESULTS_MISSING query={_safe_text(query_id)} missing={len(missing)}")
    ranking = sorted(by_id.values(), key=lambda entry: (-entry["score"], entry["id"]))
    return ranking, entity_boost


def _order_ranking(ranking: list[dict], scoring: str | None) -> list[dict]:
    """The answer entries and their order for the chosen scoring: descending score,
    then ascending id.  Absent and `hybrid` keep Mem0's own ranking; `semantic` ranks
    by the embedding part and keeps the other two parts in the detail."""

    if scoring != "semantic":
        return ranking
    semantic = [{"id": entry["id"], "score": entry["detail"]["semantic"],
                 "detail": {"semantic": entry["detail"]["semantic"],
                            "bm25": entry["detail"]["bm25"],
                            "combined": entry["score"]}}
                for entry in ranking]
    semantic.sort(key=lambda entry: (-entry["score"], entry["id"]))
    return semantic


def _run_ranking(memory: object, request: dict) -> tuple[dict, bool]:
    for item_id, text in request["items"]:
        _add_item(memory, item_id, text)
    _check_bm25(memory)
    item_ids = tuple(item_id for item_id, _ in request["items"])
    rankings: dict[str, list[dict]] = {}
    entity_boost = False
    for query_id, text in request["queries"]:
        try:
            result = memory.search(
                text, top_k=len(item_ids), filters={"user_id": USER_ID},
                threshold=THRESHOLD, explain=True)
        except Exception as exc:  # noqa: BLE001 - reported as a failed call
            _fail("SEARCH:" + type(exc).__name__)
        entries, seen_entity = _ranking_of(query_id, item_ids, result)
        rankings[query_id] = _order_ranking(entries, request["scoring"])
        entity_boost = entity_boost or seen_entity
    return rankings, entity_boost


def _backend(onnx_sha256: str, entity_boost: bool,
             scoring: str | None = None) -> dict:
    backend = {
        "name": "mem0",
        "library": "mem0ai " + _package_version("mem0ai"),
        "qdrant_client": _package_version("qdrant-client"),
        "fastembed": _package_version("fastembed"),
        "onnxruntime": _package_version("onnxruntime"),
        "numpy": _package_version("numpy"),
        "embedding_model": EMBEDDING_MODEL,
        "embedding_repo": EMBEDDING_REPO,
        "embedding_file_sha256": onnx_sha256,
        "dims": EMBEDDING_DIMS,
        "distance": "cosine",
        "bm25": True,
        "entities": bool(entity_boost),
        "threshold": THRESHOLD,
        "store": "qdrant-local-memory",
    }
    if scoring is not None:
        backend["scoring"] = scoring
    return backend


def rank_with_library(request: dict, onnx_sha256: str) -> dict:
    """Import the library, rank, and return the answer; all library output goes to stderr."""

    os.environ["FASTEMBED_CACHE_PATH"] = request["model_dir"]
    try:
        from mem0 import Memory  # noqa: PLC0415 - imported after the request was checked
    except Exception as exc:  # noqa: BLE001 - reported as a failed call
        _fail("LIBRARY_IMPORT:" + type(exc).__name__)
    try:
        memory = Memory.from_config(CONFIG)
    except Exception as exc:  # noqa: BLE001 - reported as a failed call
        _fail("LIBRARY:" + type(exc).__name__)
    return rank_with_memory(memory, request, onnx_sha256)


def rank_with_memory(memory: object, request: dict, onnx_sha256: str) -> dict:
    """The answer for a checked request and a ready library object.

    The tests call this with stand-in library objects, so the answer for the option
    absent can be pinned byte for byte without the real library."""

    rankings, entity_boost = _run_ranking(memory, request)
    return {"version": PROTOCOL_VERSION,
            "backend": _backend(onnx_sha256, entity_boost, request["scoring"]),
            "rankings": rankings}


# -- main ------------------------------------------------------------------------------

def _answer(request: dict) -> dict:
    onnx_path = find_onnx(request["model_dir"])
    check_library_version()
    onnx_sha256 = sha256_file(onnx_path)
    # The library's own printing must not reach the answer stream (section 4.3).
    saved_stdout = os.dup(1)
    sys.stdout.flush()
    try:
        os.dup2(2, 1)
        try:
            return rank_with_library(request, onnx_sha256)
        finally:
            sys.stdout.flush()
            os.dup2(saved_stdout, 1)
    finally:
        os.close(saved_stdout)


def main() -> int:
    try:
        request = parse_request(sys.stdin.buffer.read())
        answer = _answer(request)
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
