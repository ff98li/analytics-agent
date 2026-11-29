#!/usr/bin/env python3
"""Release chain9, line L: rank the demonstration pool with the LangGraph store.

The protocol is ``chain9-rank/v1`` (release-chain9 store lines BRIEF, section
4): the request comes as one JSON object on standard input, the answer as one
JSON object on standard output, and standard error carries only failures.

Ranking.  The sorted distinct tokens of every item text and every query text
make the vocabulary; a text's vector has 1.0 at the positions of its tokens and
0.0 elsewhere (presence, not counts).  ``InMemoryStore`` then returns the cosine
of the two vectors, which for the token sets Q of the query and I of the item
is ``|Q & I| / sqrt(|Q| * |I|)``; the script checks every score it gets back
against that closed form.  An item that shares no token with the query is
answered ``null`` (the store's score for it is meaningless here), and a query
without a token is answered null for every item without asking the store.  A
request in which no text has a token is an error.

One file: the standard library at module level, ``langgraph`` imported inside
``main`` after the request was read and checked, so this file's own functions
can be imported and tested without the library.

Options: none.  An option the script does not know is an error.

Exit codes: 0 with the answer on standard output; 1 with one line on standard
error that begins ``RANK_FAILED `` and names the reason, and nothing on
standard output.
"""

import contextlib
import json
import math
import os
import re
import sys

PROTOCOL = "chain9-rank/v1"
MAX_ITEMS = 100
MAX_QUERIES = 100
NAMESPACE = ("chain9",)
VECTORIZER = "token-presence/v1"
DISTANCE = "cosine"
STORE_NAME = "InMemoryStore"
# The store's own token rule (analytics_agent.learning.sqlite_store.tokenize).
TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)


class RequestError(Exception):
    """The input is not a valid chain9-rank/v1 request or answer; the message is
    the ``RANK_FAILED`` reason."""


def utf8_text(value):
    """A string the UTF-8 protocol can carry; a lone surrogate cannot."""

    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@contextlib.contextmanager
def library_stdout_to_stderr():
    """While the library runs, file descriptor 1 points at standard error, so a
    diagnostic it prints cannot enter the JSON answer (4.3)."""

    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        yield
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        os.dup2(saved, 1)
        os.close(saved)


# -- the request ----------------------------------------------------------------------

def tokenize(text):
    """The store's deterministic token rule (a copy; a test pins the parity)."""

    return tuple(TOKEN_RE.findall(text.casefold()))


def _text_entries(value, label, maximum, *, ordered):
    if not isinstance(value, list):
        raise RequestError(f"{label}: not a list")
    if not 1 <= len(value) <= maximum:
        raise RequestError(f"{label}: count")
    entries = []
    for position, entry in enumerate(value):
        if not isinstance(entry, dict) or set(entry) != {"id", "text"}:
            raise RequestError(f"{label}[{position}]: shape")
        item_id, text = entry["id"], entry["text"]
        if not isinstance(item_id, str) or not item_id or not isinstance(text, str):
            raise RequestError(f"{label}[{position}]: shape")
        if not utf8_text(item_id) or not utf8_text(text):
            raise RequestError(f"{label}[{position}]: not UTF-8")
        entries.append((item_id, text))
    ids = [item_id for item_id, _text in entries]
    if len(set(ids)) != len(ids):
        raise RequestError(f"{label}: duplicate id")
    if ordered and ids != sorted(ids):
        raise RequestError(f"{label}: not in id order")
    return entries


def parse_request(raw):
    """Check the whole request; returns (items, queries), each id and text."""

    if not isinstance(raw, dict):
        raise RequestError("request: not an object")
    if set(raw) != {"version", "items", "queries", "options"}:
        raise RequestError("request: keys")
    if raw["version"] != PROTOCOL:
        raise RequestError(f"request: version {raw['version']!r}")
    items = _text_entries(raw["items"], "items", MAX_ITEMS, ordered=True)
    queries = _text_entries(raw["queries"], "queries", MAX_QUERIES, ordered=False)
    options = raw["options"]
    if not isinstance(options, dict):
        raise RequestError("options: not an object")
    for key, value in options.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise RequestError("options: shape")
    if options:
        raise RequestError(f"options: unknown option {sorted(options)[0]!r}")
    return items, queries


# -- the vectorizer -------------------------------------------------------------------

def vocabulary(items, queries):
    """The sorted distinct tokens of every item text and every query text."""

    tokens = set()
    for _item_id, text in items:
        tokens.update(tokenize(text))
    for _query_id, text in queries:
        tokens.update(tokenize(text))
    return sorted(tokens)


def make_embed(dims, position):
    """The store's embedding function: a text's token-presence vector."""

    def embed(texts):
        vectors = []
        for text in texts:
            vector = [0.0] * dims
            for token in tokenize(text):
                index = position.get(token)
                if index is not None:
                    vector[index] = 1.0
            vectors.append(vector)
        return vectors

    return embed


def closed_form(query_tokens, item_tokens):
    """The cosine of two presence vectors, or None when they share no token."""

    shared = len(query_tokens & item_tokens)
    if not shared:
        return None
    return shared / math.sqrt(len(query_tokens) * len(item_tokens))


# -- the ranking ----------------------------------------------------------------------

def _backend(dims):
    from importlib import metadata

    def version(distribution):
        try:
            return metadata.version(distribution)
        except Exception:
            return "absent"

    return {
        "name": "langgraph",
        "library": f"langgraph-checkpoint {version('langgraph-checkpoint')}",
        "langchain_core": version("langchain-core"),
        "numpy": version("numpy"),
        "vectorizer": VECTORIZER,
        "dims": dims,
        "distance": DISTANCE,
        "store": STORE_NAME,
    }


def rank(items, queries, vocabulary_):
    """The answer for a checked request.  Imports the library here and only here."""

    from langgraph.store.memory import InMemoryStore

    position = {token: index for index, token in enumerate(vocabulary_)}
    dims = len(vocabulary_)
    store = InMemoryStore(index={"dims": dims, "embed": make_embed(dims, position),
                                 "fields": ["text"]})
    for item_id, text in items:
        store.put(NAMESPACE, item_id, {"text": text})
    item_tokens = [(item_id, frozenset(tokenize(text))) for item_id, text in items]
    item_ids = [item_id for item_id, _tokens in item_tokens]
    rankings = {}
    for query_id, query_text in queries:
        query_tokens = frozenset(tokenize(query_text))
        if not query_tokens:
            rankings[query_id] = [{"id": item_id, "score": None} for item_id in item_ids]
            continue
        results = store.search(NAMESPACE, query=query_text, limit=len(items))
        scores = {result.key: result.score for result in results}
        if len(results) != len(items) or set(scores) != set(item_ids):
            raise RequestError("store: the search did not return every item")
        entries = []
        for item_id, tokens in item_tokens:
            expected = closed_form(query_tokens, tokens)
            if expected is None:
                entries.append({"id": item_id, "score": None})
                continue
            score = scores[item_id]
            if isinstance(score, bool) or not isinstance(score, (int, float)) \
                    or not math.isfinite(score) or abs(score - expected) > 1e-9:
                raise RequestError(f"store: the score of {item_id} is not the cosine")
            entries.append({"id": item_id, "score": float(score)})
        rankings[query_id] = entries
    backend = _backend(dims)
    if len(json.dumps(backend, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) \
            > 4000:
        raise RequestError("backend: larger than 4000 bytes")
    return {"version": PROTOCOL, "backend": backend, "rankings": rankings}


# -- the command line -----------------------------------------------------------------

def main():
    try:
        try:
            request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        except Exception:
            raise RequestError("request: not one JSON object") from None
        items, queries = parse_request(request)
        vocabulary_ = vocabulary(items, queries)
        if not vocabulary_:
            raise RequestError("request: no text has a token")
        with library_stdout_to_stderr():
            answer = rank(items, queries, vocabulary_)
        data = json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sys.stdout.buffer.write(data)
    except RequestError as exc:
        sys.stderr.write(f"RANK_FAILED {exc}\n")
        return 1
    except Exception as exc:  # the library's own failure, one line, no traceback
        sys.stderr.write(f"RANK_FAILED {type(exc).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
