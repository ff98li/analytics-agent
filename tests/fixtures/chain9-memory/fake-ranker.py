#!/usr/bin/env python3
"""The ranking process the chain9 memory tests start: chain9-rank/v1, standard
library only, no network.  It is a test helper, not a real ranking library.

Behaviour comes from the request's ``options`` (all values are strings):

  mode=ok (default)
       exit3           print RANK_FAILED and exit 3
       sleep           sleep ``sleep`` seconds, then answer
       not-json        print a line that is not JSON
       huge            print more than one MiB
       missing-id      drop one item id from every ranking
       duplicate-id    list one item id twice in every ranking
       nan             one score is NaN
       bad-score       one score is a string
       wrong-version   answer with another protocol version
       wrong-query-id  answer one other query id
       bad-shape       rankings is a list, not an object
       bad-backend     backend is a list, not an object
       big-score       one score is a 401-digit integer
       surrogate-backend  one backend string is a lone surrogate
       detail-null     every entry's detail is null
       chatter         print a line on standard error, then answer
  scores=<query>:<item>:<score>,<item>:<score>,...  fixed scores; a two-part
          token <item>:<score> applies to every query; others are 0.5
  null=<item>,<item>   answer null for those items
  detail=1             add {"semantic": score, "bm25": score / 2} to every entry
  env=1                backend.env lists the variable names the process sees
  sleep=<seconds>      seconds for mode=sleep (default 2)
  backend=<json>       replace the backend object

The answer lists each ranking in reverse item order, which the caller must sort.
"""

import json
import os
import re
import sys
import time


def _number(text):
    """An exact integer for an integer literal, a float otherwise."""

    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    return float(text)


def _scores(text):
    fixed = {}
    for token in filter(None, text.split(",")):
        parts = token.split(":")
        if len(parts) == 3:
            fixed[(parts[0], parts[1])] = _number(parts[2])
        elif len(parts) == 2:
            fixed[(None, parts[0])] = _number(parts[1])
        else:
            raise SystemExit("bad scores token")
    return fixed


def main():
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    options = request.get("options") or {}
    mode = options.get("mode", "ok")
    if mode == "exit3":
        sys.stderr.write("RANK_FAILED provoked by the test\n")
        return 3
    if mode == "sleep":
        time.sleep(float(options.get("sleep", "2")))
    if mode == "not-json":
        sys.stdout.write("this is not JSON\n")
        return 0
    if mode == "huge":
        sys.stdout.write("x" * (1024 * 1024 + 1))
        return 0
    fixed = _scores(options.get("scores", ""))
    nulls = set(filter(None, options.get("null", "").split(",")))
    add_detail = options.get("detail", "") == "1"
    items = request["items"]
    queries = request["queries"]
    rankings = {}
    for query in queries:
        entries = []
        for item in reversed(items):
            item_id = item["id"]
            score = fixed.get((query["id"], item_id))
            if score is None:
                score = fixed.get((None, item_id), 0.5)
            entry = {"id": item_id, "score": None if item_id in nulls else score}
            if add_detail and entry["score"] is not None:
                entry["detail"] = {"semantic": score, "bm25": score / 2.0}
            entries.append(entry)
        rankings[query["id"]] = entries
    if mode == "missing-id":
        for entries in rankings.values():
            entries.pop()
    elif mode == "duplicate-id":
        for entries in rankings.values():
            entries.append(dict(entries[0]))
    elif mode == "nan":
        for entries in rankings.values():
            entries[0]["score"] = float("nan")
    elif mode == "bad-score":
        for entries in rankings.values():
            entries[0]["score"] = "high"
    elif mode == "big-score":
        for entries in rankings.values():
            entries[0]["score"] = 10 ** 400
    elif mode == "detail-null":
        for entries in rankings.values():
            for entry in entries:
                entry["detail"] = None
    if mode == "wrong-query-id":
        first = next(iter(rankings))
        rankings["another-query"] = rankings.pop(first)
    backend = {"name": "fake", "library": "fake-ranker 1", "vectorizer": "fake",
               "dims": 1, "distance": "cosine"}
    if options.get("env", "") == "1":
        names = sorted(name for name in os.environ
                       if name[:1].isalpha() and all(c.isalnum() or c == "_" for c in name))
        backend["env"] = " ".join(names)
    if options.get("backend"):
        backend = json.loads(options["backend"])
    answer = {"version": "chain9-rank/v1", "backend": backend, "rankings": rankings}
    if mode == "wrong-version":
        answer["version"] = "chain9-rank/v0"
    elif mode == "bad-shape":
        answer["rankings"] = list(rankings.values())
    elif mode == "bad-backend":
        answer["backend"] = ["not", "an", "object"]
    elif mode == "surrogate-backend":
        answer["backend"] = {"name": "\ud800"}
    if mode == "chatter":
        sys.stderr.write("chatter from the fake ranker\n")
    sys.stdout.write(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
