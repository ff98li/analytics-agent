#!/usr/bin/env python3
"""Offline checks for the stack-v0110 dynamic smoke (RELEASE-SPEC-stack1).

Runs the real Lumilake v0.1.10 driver loop (``_run_dynamic_job``) against the
real fake-planner.py over HTTP. Only a child round's execution is simulated:
the round graph is compiled exactly as ``_submit_dynamic_child`` compiles it,
its retrieval SQL runs in SQLite on the seed rows below, and the rows come
back in our FlowMesh fork's shape ({"table": {"df": <pandas to_json>}}). The
checks the spec names are then run explicitly:

1. dyn-two-round.yaml passes ``load_spec`` and ``validate_library``.
2. The three planner replies pass ``validate_plan_text`` (subgraph, subgraph,
   STOP) and both plans pass ``validate_emitted_subgraph``.
3. The round-2 SQL compiled from the round-1 result contains
   WHERE symbol = 'AAPL'.
4. dynamic-check.py passes on the evidence this run leaves in the smoke's
   layout, and fails when round 2 returns NVDA rows or when the planner's
   second request lacks round 1's observation.

Usage (Lumilake v0.1.10 tree with its venv):
    <lumilake>/.venv/bin/python deploy/soc/stack/dynamic-offline-check.py \
        --lumilake-src <lumilake>
"""

import argparse
import asyncio
import copy
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parent

# AAPL and NVDA rows of lumilake_demo, copied from seed-demo-data.sql.
SEED_PROFILE = [
    ("AAPL", 3200000000000),
    ("NVDA", 2900000000000),
]
SEED_INCOME = [
    ("AAPL", "2025-10-01", 94930000000, 14740000000),
    ("AAPL", "2026-01-01", 124300000000, 36330000000),
    ("AAPL", "2026-04-01", 95400000000, 18000000000),
    ("AAPL", "2026-07-01", 100200000000, 21000000000),
    ("NVDA", "2025-10-01", 35082000000, 19309000000),
    ("NVDA", "2026-01-01", 39331000000, 22091000000),
    ("NVDA", "2026-04-01", 44200000000, 23600000000),
    ("NVDA", "2026-07-01", 48000000000, 26000000000),
]


def report(label, ok, detail):
    print("%s %s: %s" % ("PASS" if ok else "FAIL", label, detail), flush=True)
    if not ok:
        raise SystemExit(1)


def seed_database():
    db = sqlite3.connect(":memory:")
    db.execute("ATTACH DATABASE ':memory:' AS lumilake_demo")
    db.execute('CREATE TABLE lumilake_demo.instrument_profile (symbol TEXT, "marketCap" INTEGER)')
    db.execute(
        "CREATE TABLE lumilake_demo.financial_income_statement "
        '(symbol TEXT, date TEXT, revenue INTEGER, "netIncome" INTEGER)'
    )
    db.executemany("INSERT INTO lumilake_demo.instrument_profile VALUES (?, ?)", SEED_PROFILE)
    db.executemany(
        "INSERT INTO lumilake_demo.financial_income_statement VALUES (?, ?, ?, ?)", SEED_INCOME
    )
    return db


def start_planner(work, token_file):
    port_file = work / "planner.port"
    log_dir = work / "evidence" / "planner"
    process = subprocess.Popen(
        [sys.executable, str(STACK_DIR / "fake-planner.py"),
         "--port-file", str(port_file), "--log-dir", str(log_dir),
         "--token-file", str(token_file)],
        stdout=subprocess.DEVNULL, stderr=open(work / "fake-planner.log", "w"),
    )
    for _ in range(50):
        if port_file.exists() and port_file.read_text().strip():
            return process, int(port_file.read_text())
        if process.poll() is not None:
            break
        time.sleep(0.1)
    process.kill()
    report("fake planner start", False, (work / "fake-planner.log").read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lumilake-src", required=True, help="Lumilake v0.1.10 tree")
    args = parser.parse_args()

    # Lumilake reads its settings at import time.
    os.environ.setdefault("S3_ARCHIVE_PREFIX", "offline-check-archive")
    os.environ.setdefault("LUMILAKE_SKIP_DOTENV_CHECK", "1")
    os.environ.setdefault("LUMID_DATA_URL", "http://lumid-data.invalid")
    os.environ.setdefault("LUMID_DATA_TOKEN", "offline-check")
    sys.path.insert(0, str(Path(args.lumilake_src).resolve() / "src"))

    import pandas as pd
    from fastapi.encoders import jsonable_encoder

    from lumilake_server.dynamic import driver
    from lumilake_server.dynamic.blocks import INPUT_NODE_ID
    from lumilake_server.dynamic.spec import load_spec
    from lumilake_server.graphs import Graph
    from lumilake_server.hooks.security import default_principal
    from lumilake_server.routes import jobs as jobs_module
    from lumilake_server.runtime.protocol import LumilakeResponse, Priority
    from lumilake_server.runtime.runtime_graph import RuntimeGraphBuilder
    from lumilake_server.schemas.io import S3Location

    work = Path(tempfile.mkdtemp(prefix="cp5105-dyn-offline."))
    evidence = work / "evidence"
    (evidence / "planner").mkdir(parents=True)
    token = secrets.token_hex(32)
    token_file = work / "planner.token"
    token_file.write_text(token + "\n")
    planner, port = start_planner(work, token_file)
    try:
        # 1. The spec loads.
        rendered = work / "workflow.yaml"
        rendered.write_text(
            (STACK_DIR / "dyn-two-round.yaml").read_text()
            .replace("__PLANNER_PORT__", str(port)).replace("__PLANNER_TOKEN__", token)
        )
        spec = load_spec(rendered)
        driver.validate_library(spec.library)
        report("load_spec", spec.driver.api is not None and spec.driver.max_rounds == 3
               and spec.driver.api.authorization == "Bearer " + token,
               "dynamic spec %r, api %s, max_rounds %d"
               % (spec.name, spec.driver.api.url, spec.driver.max_rounds))

        # Simulated child execution, compiled as _submit_dynamic_child compiles it.
        db = seed_database()
        executed = []

        def execute_round(graph, symbols, forwarded_inputs, round_index):
            graph_name = "round_%d" % round_index
            inputs = {INPUT_NODE_ID: list(symbols)}
            inputs.update(forwarded_inputs)
            (batch,) = jobs_module._chunk_inputs(inputs, 1)
            graph_specs = {}
            jobs_module._dispatch_workflow_to_graph_specs(
                workflow_format="native", workflow_payload=graph, batch_inputs=batch,
                graph_name=graph_name, graph_specs=graph_specs, idx=0,
            )
            ((_, graph_spec),) = graph_specs.items()
            compiled = Graph.from_json(graph_spec["graph"]).compile(**graph_spec["inputs"])
            runtime_graph = RuntimeGraphBuilder().build(compiled)
            retrievals = [n for n in runtime_graph.nodes.values() if n.task_type == "data_retrieval"]
            if len(retrievals) != 1 or retrievals[0].data_spec["params"]:
                report("round %d compile" % round_index, False,
                       "expected one retrieval with every param inlined: %r"
                       % [n.data_spec for n in retrievals])
            sql = retrievals[0].data_spec["template"]
            cursor = db.execute(sql)
            columns = [column[0] for column in cursor.description]
            jsonl = work / ("round-%d.jsonl" % round_index)
            jsonl.write_text(
                "".join(json.dumps(dict(zip(columns, row))) + "\n" for row in cursor.fetchall())
            )
            frame = pd.read_json(jsonl, lines=True)
            item = {"index": 0, "query": sql, "params": {},
                    "table": {"df": frame.to_json()}, "rows": len(frame)}
            leaf_names = [
                name for name in runtime_graph.output_node_map.values() if name.startswith("leaf_")
            ]
            if len(leaf_names) != 1:
                report("round %d outputs" % round_index, False, "leaf outputs %r" % leaf_names)
            executed.append({"round": round_index, "sql": sql, "item": item})
            return {graph_name: {leaf_names[0]: [json.dumps(item)]}}

        async def fake_submit(*, parent_job_id, graph, symbols, forwarded_inputs,
                              output_location, priority, principal, runtime_token,
                              trace_id, round_index, optimizer_type=None,
                              hardware_requirements=None, job_timeout=600.0):
            outputs = execute_round(graph, symbols, forwarded_inputs, round_index)
            child_id = "req-offline-%d" % round_index
            now = jobs_module._now()
            child = jobs_module.JobRecord(
                job_id=child_id, status="completed", submitted_at=now, started_at=now,
                finished_at=now, inputs={"round_%d" % round_index: {INPUT_NODE_ID: list(symbols)}},
                output_location={"round_%d" % round_index: output_location},
                result=LumilakeResponse(outputs=outputs), parent_job_id=parent_job_id,
            )
            async with jobs_module.jobs_lock:
                jobs_module.jobs[child_id] = child
                jobs_module.jobs[parent_job_id].child_job_ids.append(child_id)
            return child_id

        class NoStorage:
            def save(self, record):
                return None

        async def no_hooks(*_args, **_kwargs):
            return None

        jobs_module._submit_dynamic_child = fake_submit
        jobs_module._job_storage = NoStorage()
        jobs_module._fire_parent_terminal_hooks = no_hooks

        parent_id = "req-offline-parent"
        location = S3Location(type="s3", prefix="dyn-stack1/")
        parent = jobs_module.JobRecord(
            job_id=parent_id, status="pending", submitted_at=jobs_module._now(),
            inputs={"dyn-stack1": {INPUT_NODE_ID: ["NVDA"]}},
            output_location={"dyn-stack1": location},
        )
        jobs_module.jobs[parent_id] = parent
        asyncio.run(jobs_module._run_dynamic_job(
            parent_id, spec, parent, ["NVDA"], location, Priority.MEDIUM,
            default_principal(), None, "offline-trace-%s" % uuid.uuid4().hex,
        ))
        plans = parent.result.outputs["round"]["plan"] if parent.result else []
        report("driver loop", parent.status == "completed"
               and [p["next"] for p in plans] == ["subgraph", "subgraph", "STOP"],
               "parent %s, error %r, plans %s"
               % (parent.status, parent.error, [p["next"] for p in plans]))
    finally:
        planner.terminate()
        planner.wait()

    # 2. The three replies and both plans, checked explicitly.
    requests = [json.loads(p.read_text()) for p in sorted((evidence / "planner").glob("request-*.json"))]
    replies = [driver.validate_plan_text(json.dumps(r["reply"])) for r in requests]
    kinds = [type(r).__name__ for r in replies]
    report("validate_plan_text", kinds == ["SubgraphPlan", "SubgraphPlan", "StopPlan"],
           "replies %s; planner saw nodes %s" % (kinds, [r["available_nodes"] for r in requests]))
    registry = {}
    driver.validate_emitted_subgraph(replies[0].ops, registry, spec.driver.max_nodes_per_round,
                                     spec.library, export=replies[0].export, results={})
    for op in driver.resolve_subgraph(replies[0].ops, spec.library):
        registry[op["id"]] = op
    round_1_item = executed[0]["item"]
    driver.validate_emitted_subgraph(replies[1].ops, registry, spec.driver.max_nodes_per_round,
                                     spec.library, export=replies[1].export,
                                     results={"n_largest": [round_1_item]})
    report("validate_emitted_subgraph", True, "plan 1 %s; plan 2 %s"
           % ([op["ref"] for op in replies[0].ops], [op["ref"] for op in replies[1].ops]))

    # 3. Round-2 SQL from the round-1 result in our FlowMesh shape.
    round_2_sql = executed[1]["sql"]
    report("round-2 SQL", "WHERE symbol = 'AAPL'" in round_2_sql,
           "round 1 table %s; round 2 SQL: %s"
           % (round_1_item["table"], " ".join(round_2_sql.split())))
    report("planner request 2 observation", "AAPL" in json.dumps(requests[1]["request"])
           and "AAPL" not in json.dumps(requests[0]["request"]),
           "request 2 user message: %r" % requests[1]["request"]["messages"][1]["content"][:300])

    # 4. dynamic-check.py on evidence in the smoke's layout.
    def dump(name, payload):
        (evidence / name).write_text(json.dumps(jsonable_encoder(payload)))

    def record_payload(record):
        data = asdict(record)
        data.pop("progress", None)
        data.pop("result", None)
        return {"ok": True, "data": data}

    dump("parent-record.json", record_payload(parent))
    dump("parent-result.json", {"ok": True, "data": {"job_id": parent_id, "result": parent.result}})
    for index, child_id in enumerate(parent.child_job_ids, start=1):
        child = jobs_module.jobs[child_id]
        dump("child-%d-record.json" % index, record_payload(child))
        dump("child-%d-result.json" % index, {"ok": True, "data": {"job_id": child_id, "result": child.result}})
    (evidence / "lumilake-window.log").write_text("")
    check = [sys.executable, str(STACK_DIR / "dynamic-check.py"), str(evidence)]
    passed = subprocess.run(check, stdout=subprocess.PIPE, universal_newlines=True)
    report("dynamic-check.py on the run's evidence", passed.returncode == 0,
           passed.stdout.strip().splitlines()[-1])

    # Round 2 answering for NVDA (the run input) instead of AAPL must fail.
    tampered = work / "tampered"
    shutil.copytree(str(evidence), str(tampered))
    child_2 = json.loads((tampered / "child-2-result.json").read_text())
    for graph_outputs in child_2["data"]["result"]["outputs"].values():
        for name, values in graph_outputs.items():
            item = json.loads(values[0])
            item["table"]["df"] = item["table"]["df"].replace("AAPL", "NVDA")
            graph_outputs[name] = [json.dumps(item)]
    (tampered / "child-2-result.json").write_text(json.dumps(child_2))
    parent_result = json.loads((tampered / "parent-result.json").read_text())
    round_2 = parent_result["data"]["result"]["outputs"]["round"]["results"][1]
    for values in round_2.values():
        values[0]["df"] = values[0]["df"].replace("AAPL", "NVDA")
    (tampered / "parent-result.json").write_text(json.dumps(parent_result))
    failed = subprocess.run(check[:2] + [str(tampered)], stdout=subprocess.PIPE, universal_newlines=True)
    report("dynamic-check.py rejects NVDA rows in round 2", failed.returncode == 1,
           [line for line in failed.stdout.splitlines() if line.startswith("criterion 5")][0])

    # Request 2 without round 1's observation must fail criterion 6.
    no_observation = work / "no-observation"
    shutil.copytree(str(evidence), str(no_observation))
    request_2 = no_observation / "planner" / "request-002.json"
    entry = json.loads(request_2.read_text())
    for message in entry["request"]["messages"]:
        if message["role"] == "user":
            message["content"] = message["content"].split("\n\n")[0] + "\n\nAAPL"
    request_2.write_text(json.dumps(entry))
    failed = subprocess.run(check[:2] + [str(no_observation)], stdout=subprocess.PIPE,
                            universal_newlines=True)
    report("dynamic-check.py rejects request 2 without the observation", failed.returncode == 1,
           [line for line in failed.stdout.splitlines() if line.startswith("criterion 6")][0])
    print("DYNAMIC_OFFLINE_CHECK_OK (work dir %s)" % work)


if __name__ == "__main__":
    main()
