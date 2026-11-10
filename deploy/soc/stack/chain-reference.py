#!/usr/bin/env python3
"""Reference rows for the scripted trajectory of release chain1 (criterion 4).

Drives the adapter's own trajectory logic with the pack's scripted replies, so
the statements are exactly the ones the adapter will emit on the cluster, runs
each on a PostgreSQL holding the four demo tables (on the Air: the temporary
one restored from the same dump) and writes, per emitted relation,

    <op id>.sql     the statement
    <op id>.jsonl   its rows, one JSON object per row, encoded as the gateway
                    encodes them (isoformat for dates and times)

chain-summary.py --check-scripted --reference <dir> compares the cluster's
stored rows with these, after checking that the statement is the same.

Usage (a Python with the product's dependencies and psycopg; PGPASSFILE set):
    python deploy/soc/stack/chain-reference.py --agent-src <analytics-agent>/src \
        --pack-dir <chain pack> --dsn "host=127.0.0.1 port=... dbname=... user=..." --out <dir>
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path


def json_default(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def planner_request(nodes, observation):
    """A planner request in the shape Lumilake v0.1.10 sends to driver.api."""
    system = "\n".join([
        "You are the planner for a dynamic analysis workflow.", "", "GOAL: reference", "",
        "AVAILABLE NODES (existing, immutable, reference by id):",
        ", ".join(["Symbols"] + nodes),
    ])
    user = ("Emit the first subgraph that starts to advance the goal." if observation is None
            else "Here is the observation from the last round. Based on it, emit the next "
                 "subgraph, or STOP.\n\n" + observation)
    return {"model": "chain-adapter", "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": user}]}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-src", required=True)
    parser.add_argument("--pack-dir", required=True, type=Path)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.agent_src).resolve()))

    import psycopg
    from psycopg.rows import dict_row

    from analytics_agent.chain.adapter import Engine, Pack, ScriptedReplies, Trajectory

    pack = Pack.load(args.pack_dir)
    steps = json.loads((args.pack_dir / "scripted-replies.json").read_text("utf-8"))["steps"]
    trajectory = Trajectory("scripted", pack.cases["chain-scripted-aapl-feb"], 0, "scripted",
                            ScriptedReplies(steps))
    records = Path(tempfile.mkdtemp(prefix="cp5105-chain-reference."))
    engine = Engine(pack, {"scripted": trajectory}, records)
    statements = {}
    nodes, observation = [], None
    for _ in range(len(steps) + 1):
        body = planner_request(nodes, observation)
        plan = json.loads(engine.handle("scripted", body, json.dumps(body).encode("utf-8")))
        if plan.get("next") != "subgraph":
            break
        step = trajectory.steps[-1]
        for entry in step["compiled"]:
            statements[entry["op_id"]] = entry["sql"]
        nodes = nodes + step["op_ids"]
        observation = "rows=1\npreview=[]"
    if trajectory.stop_reason != "final" or len(statements) < 2:
        raise SystemExit("the scripted replies did not reach final: %s, %d statements"
                         % (trajectory.stop_reason, len(statements)))

    args.out.mkdir(parents=True, exist_ok=True)
    conninfo = psycopg.conninfo.make_conninfo(
        args.dsn,
        options="-c default_transaction_read_only=on -c timezone=UTC -c statement_timeout=15000",
    )
    with psycopg.connect(conninfo, row_factory=dict_row) as connection:
        for op_id, sql in statements.items():
            rows = connection.execute(sql).fetchall()
            (args.out / (op_id + ".sql")).write_text(sql + "\n", "utf-8")
            (args.out / (op_id + ".jsonl")).write_text(
                "".join(json.dumps(row, default=json_default) + "\n" for row in rows), "utf-8")
            print("%s: %d row(s)" % (op_id, len(rows)))
    print("CHAIN_REFERENCE_OK %s" % " ".join(sorted(statements)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
