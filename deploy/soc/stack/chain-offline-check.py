#!/usr/bin/env python3
"""Offline end-to-end check for release chain1 (RELEASE-SPEC-chain1, "运行前").

Runs Lumilake v0.1.10's own driver loop (``_run_dynamic_job``) against the
real adapter (analytics_agent.chain.adapter) over HTTP, with scripted
replies. Each trajectory's YAML first goes through the checks POST /jobs
applies at submission (``_decode_dynamic_spec``, ``_validate_dynamic_submission``,
``_render_dynamic_round0``). Only a child round's execution is simulated: the
round graph is compiled exactly as ``_submit_dynamic_child`` compiles it, each
retrieval's SQL template goes through ``str.format()`` as our FlowMesh
worker does, runs on the temporary PostgreSQL holding the four demo tables,
and comes back in the worker's shape ({"table": {"df": <pandas to_json>}}); a
statement that returns no row fails the child, as the worker does.

Five trajectories:
  scripted   the pack's two scripted steps      -> final
  bad-step   a literal no allowed input covers  -> step_invalid, nothing runs
  zero-rows  an empty window                    -> execution_failure
  row-cap    1,794 unaggregated bars            -> row_cap_exceeded
  late-zero  a good step, then an empty join    -> execution_failure in round 2

Then chain-summary.py must give those outcomes and pass --check-scripted with
the reference rows chain-reference.py makes on the same database, and must
fail criterion 4 when a reference value, statement or relation is wrong.

Usage (Lumilake v0.1.10 venv; PGPASSFILE set for the database):
    <lumilake>/.venv/bin/python deploy/soc/stack/chain-offline-check.py \
        --lumilake-src <lumilake> --agent-src <analytics-agent>/src \
        --agent-python <python with pydantic and psycopg> \
        --pack-dir <chain pack> --dsn "host=127.0.0.1 port=... dbname=... user=..."
"""

import argparse
import asyncio
import copy
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import warnings
from dataclasses import asdict
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parent
EXPECTED = {
    "scripted": "final",
    "bad-step": "step_invalid",
    "zero-rows": "execution_failure",
    "row-cap": "row_cap_exceeded",
    "late-zero": "execution_failure",
}


def report(label, ok, detail):
    print("%s %s: %s" % ("PASS" if ok else "FAIL", label, detail), flush=True)
    if not ok:
        raise SystemExit(1)


class ZeroRows(Exception):
    pass


def failure_replies(scripted_steps):
    """Three one-step variants of the scripted first step."""
    bad = copy.deepcopy(scripted_steps[0])
    bad["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    empty = copy.deepcopy(scripted_steps[0])
    window = empty["nodes"][1]["params"]["predicates"]
    window[1]["value"], window[2]["value"] = window[2]["value"], window[1]["value"]
    wide = copy.deepcopy(scripted_steps[0])
    wide["nodes"] = wide["nodes"][:2]
    wide["materialize"] = [{"name": "feb_bars", "from": wide["nodes"][1]["node_id"]}]
    # A good first step, then a final step whose income filter matches nothing.
    late = copy.deepcopy(scripted_steps[1])
    for entry in late["nodes"]:
        if entry["node_id"] == "quarterly":
            entry["params"]["predicates"] = [
                {"column": "symbol", "op": "eq", "value": "AAPL"},
                {"column": "period", "op": "in", "values": ["Q1"]},
                {"column": "period", "op": "in", "values": ["Q2"]},
            ]
        if entry["node_id"] == "joined":
            entry["params"]["how"] = "inner"
            entry["params"].pop("missing_flag", None)
    return {"bad-step": [bad], "zero-rows": [empty], "row-cap": [wide],
            "late-zero": [copy.deepcopy(scripted_steps[0]), late]}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lumilake-src", required=True)
    parser.add_argument("--agent-src", required=True)
    parser.add_argument("--agent-python", required=True)
    parser.add_argument("--pack-dir", required=True)
    parser.add_argument("--dsn", required=True)
    args = parser.parse_args()

    os.environ.setdefault("S3_ARCHIVE_PREFIX", "offline-check-archive")
    os.environ.setdefault("LUMILAKE_SKIP_DOTENV_CHECK", "1")
    os.environ.setdefault("LUMID_DATA_URL", "http://lumid-data.invalid")
    os.environ.setdefault("LUMID_DATA_TOKEN", "offline-check")
    sys.path.insert(0, str(Path(args.lumilake_src).resolve() / "src"))

    import pandas as pd
    from fastapi.encoders import jsonable_encoder

    from lumilake_server.dynamic import driver
    from lumilake_server.dynamic.blocks import INPUT_NODE_ID
    from lumilake_server.graphs import Graph
    from lumilake_server.hooks.security import default_principal
    from lumilake_server.routes import jobs as jobs_module
    from lumilake_server.runtime.protocol import LumilakeResponse, Priority
    from lumilake_server.runtime.runtime_graph import RuntimeGraphBuilder
    from lumilake_server.schemas.io import S3Location

    pack = Path(args.pack_dir).resolve()
    work = Path(tempfile.mkdtemp(prefix="cp5105-chain-offline."))
    root = work / "chain"
    (root / "trajectories").mkdir(parents=True)
    scripted_steps = json.loads((pack / "scripted-replies.json").read_text("utf-8"))["steps"]
    specs = [{"id": "scripted", "case_id": "chain-scripted-aapl-feb", "seed": 0,
              "mode": "scripted", "replies": str(pack / "scripted-replies.json")}]
    for name, steps in failure_replies(scripted_steps).items():
        path = work / ("replies-%s.json" % name)
        path.write_text(json.dumps({"steps": steps}), "utf-8")
        specs.append({"id": name, "case_id": "chain-scripted-aapl-feb", "seed": 0,
                      "mode": "scripted", "replies": str(path)})
    plan_file = root / "run-plan.json"
    plan_file.write_text(json.dumps({"trajectories": specs}), "utf-8")

    token = secrets.token_hex(32)
    token_file = work / "adapter.token"
    token_file.write_text(token + "\n", "utf-8")
    port_file = work / "adapter.port"
    adapter_log = open(work / "adapter.log", "w")
    adapter = subprocess.Popen(
        [args.agent_python, "-m", "analytics_agent.chain.adapter",
         "--pack-dir", str(pack), "--trajectories", str(plan_file),
         "--record-dir", str(root / "adapter"), "--token-file", str(token_file),
         "--port-file", str(port_file)],
        env=dict(os.environ, PYTHONPATH=str(Path(args.agent_src).resolve())),
        stdout=adapter_log, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(100):
            if port_file.exists() and port_file.read_text().strip():
                break
            if adapter.poll() is not None:
                break
            time.sleep(0.1)
        if not port_file.exists():
            report("adapter start", False, (work / "adapter.log").read_text())
        port = int(port_file.read_text())
        template = (STACK_DIR / "chain-trajectory.yaml").read_text("utf-8")

        def run_sql(sql):
            done = subprocess.run(
                [args.agent_python, str(STACK_DIR / "chain-sql-rows.py"), "--dsn", args.dsn],
                input=sql, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            if done.returncode != 0:
                raise RuntimeError("statement failed: %s" % done.stderr.strip()[-400:])
            return done.stdout

        executed = {}

        def execute_round(trajectory_id, graph, symbols, forwarded_inputs, round_index):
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
            retrievals = {str(node_id): node for node_id, node in runtime_graph.nodes.items()
                          if node.task_type == "data_retrieval"}
            leaf_names = [name for name in runtime_graph.output_node_map.values()
                          if name.startswith("leaf_")]
            if not leaf_names or len(leaf_names) != len(retrievals):
                report("round %d compile" % round_index, False,
                       "leaves %r, retrievals %r" % (leaf_names, sorted(retrievals)))
            outputs = {}
            for name in leaf_names:
                node = retrievals.get(name[len("leaf_"):])
                if node is None or node.data_spec.get("params"):
                    report("round %d compile" % round_index, False,
                           "leaf %r has no parameter-free retrieval: %r"
                           % (name, sorted(retrievals)))
                # The worker renders every template with str.format().
                sql = node.data_spec["template"].format()
                jsonl = work / ("%s-round-%d-%s.jsonl" % (trajectory_id, round_index, name))
                jsonl.write_text(run_sql(sql), "utf-8")
                frame = pd.read_json(jsonl, lines=True)
                if len(frame) == 0:
                    raise ZeroRows(sql)
                with warnings.catch_warnings():
                    # Newer pandas warns that to_json's epoch dates will change;
                    # the worker's pandas writes epoch milliseconds (stack1).
                    warnings.simplefilter("ignore")
                    table = frame.to_json()
                item = {"index": 0, "query": sql, "params": {},
                        "table": {"df": table}, "rows": len(frame)}
                outputs[name] = [json.dumps(item)]
                executed.setdefault(trajectory_id, []).append(
                    {"round": round_index, "leaf": name, "sql": sql, "rows": len(frame)})
            return {graph_name: outputs}

        current = {"trajectory": None}

        async def fake_submit(*, parent_job_id, graph, symbols, forwarded_inputs,
                              output_location, priority, principal, runtime_token,
                              trace_id, round_index, optimizer_type=None,
                              hardware_requirements=None, job_timeout=600.0):
            child_id = "req-%s-%d" % (current["trajectory"], round_index)
            now = jobs_module._now()
            try:
                outputs = execute_round(current["trajectory"], graph, symbols,
                                        forwarded_inputs, round_index)
                child = jobs_module.JobRecord(
                    job_id=child_id, status="completed", submitted_at=now, started_at=now,
                    finished_at=now,
                    inputs={"round_%d" % round_index: {INPUT_NODE_ID: list(symbols)}},
                    output_location={"round_%d" % round_index: output_location},
                    result=LumilakeResponse(outputs=outputs), parent_job_id=parent_job_id,
                )
            except ZeroRows:
                child = jobs_module.JobRecord(
                    job_id=child_id, status="failed", submitted_at=now, started_at=now,
                    finished_at=now,
                    inputs={"round_%d" % round_index: {INPUT_NODE_ID: list(symbols)}},
                    output_location={"round_%d" % round_index: output_location},
                    error="ExecutionError: lumid SQL query returned no rows while "
                          "require_non_empty_rows=true",
                    parent_job_id=parent_job_id,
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

        def record_payload(record):
            data = asdict(record)
            data.pop("progress", None)
            data.pop("result", None)
            return {"ok": True, "data": data}

        for spec_entry in specs:
            trajectory_id = spec_entry["id"]
            current["trajectory"] = trajectory_id
            workflow = (template.replace("__ADAPTER_PORT__", str(port))
                        .replace("__ADAPTER_TOKEN__", token)
                        .replace("__TRAJECTORY__", trajectory_id))
            name = "chain-%s" % trajectory_id
            # What POST /jobs checks before it accepts a dynamic workflow.
            spec = jobs_module._decode_dynamic_spec(workflow, 0)
            jobs_module._validate_dynamic_submission({name: {INPUT_NODE_ID: ["chain"]}})
            round0_graph, declared_location = jobs_module._render_dynamic_round0(spec)
            report("%s submission checks" % trajectory_id,
                   round0_graph is None and spec.driver.api is not None
                   and spec.driver.max_rounds == 4 and spec.library is None
                   and spec.driver.api.retries == 0
                   and declared_location == {"type": "s3", "prefix": "chain-v01/%s/" % trajectory_id},
                   "api %s, max_rounds %d, max_nodes_per_round %d, planner timeout %.0fs"
                   % (spec.driver.api.url.replace(str(port), "<port>"), spec.driver.max_rounds,
                      spec.driver.max_nodes_per_round, spec.driver.api.timeout_sec))
            parent_id = "req-%s-parent" % trajectory_id
            location = S3Location(type="s3", prefix="chain-v01/%s/" % trajectory_id)
            parent = jobs_module.JobRecord(
                job_id=parent_id, status="pending", submitted_at=jobs_module._now(),
                inputs={name: {INPUT_NODE_ID: ["chain"]}},
                output_location={name: location},
            )
            jobs_module.jobs[parent_id] = parent
            asyncio.run(jobs_module._run_dynamic_job(
                parent_id, spec, parent, ["chain"], location, Priority.MEDIUM,
                default_principal(), None, "offline-trace-%s" % uuid.uuid4().hex,
            ))
            base = root / "trajectories" / trajectory_id
            base.mkdir()

            def dump(file_name, payload):
                (base / file_name).write_text(json.dumps(jsonable_encoder(payload)), "utf-8")

            dump("parent-record.json", record_payload(parent))
            dump("parent-result.json",
                 {"ok": True, "data": {"job_id": parent_id, "result": parent.result}})
            for index, child_id in enumerate(parent.child_job_ids, start=1):
                child = jobs_module.jobs[child_id]
                dump("child-%d-record.json" % index, record_payload(child))
                dump("child-%d-result.json" % index,
                     {"ok": True, "data": {"job_id": child_id, "result": child.result}})
            plans = parent.result.outputs["round"]["plan"] if parent.result else []
            print("ran %s: parent %s, error %r, plans %s, rounds %s" % (
                trajectory_id, parent.status, parent.error,
                [p["next"] for p in plans],
                [(e["round"], e["rows"]) for e in executed.get(trajectory_id, [])]), flush=True)
    finally:
        adapter.terminate()
        adapter.wait()
        adapter_log.close()

    # Every plan the adapter emitted passes Lumilake's own plan checks.
    registry = {}
    emitted = 0
    for call_file in sorted((root / "adapter" / "scripted").glob("call-*.json")):
        reply = json.loads(call_file.read_text("utf-8"))["reply"]
        plan = driver.validate_plan_text(json.dumps(reply))
        if isinstance(plan, driver.SubgraphPlan):
            driver.validate_emitted_subgraph(plan.ops, registry, 16, None,
                                             export=plan.export, results=None)
            for op in driver.resolve_subgraph(plan.ops, None):
                registry[op["id"]] = op
            driver.build_round(plan.ops, node_registry=registry, round_index=emitted + 1,
                               goal="g", observations=[], topology=list(registry),
                               preview_width=900, model="m", max_tokens=1, temperature=0.0,
                               threshold=None, library=None, results={}, export=plan.export,
                               include_proposer=False, rows=1)
            emitted += 1
    report("validate_plan_text, validate_emitted_subgraph, build_round", emitted == 2,
           "%d subgraph plans of the scripted trajectory, ops %s" % (emitted, sorted(registry)))

    # Reference rows for the scripted relations, made the way they are made for
    # the cluster run: chain-reference.py on the same database.
    reference = work / "reference"
    made = subprocess.run(
        [args.agent_python, str(STACK_DIR / "chain-reference.py"),
         "--agent-src", str(Path(args.agent_src).resolve()), "--pack-dir", str(pack),
         "--dsn", args.dsn, "--out", str(reference)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
    )
    report("chain-reference.py", made.returncode == 0
           and "CHAIN_REFERENCE_OK s1_feb_ohlc s2_r1 s2_r2" in made.stdout,
           made.stdout.strip().splitlines()[-1] if made.stdout.strip() else "no output")
    (root / "run-state.json").write_text(
        json.dumps({entry["id"]: {"state": "finished"} for entry in specs}), "utf-8")
    summary_file = work / "summary.json"
    done = subprocess.run(
        [sys.executable, str(STACK_DIR / "chain-summary.py"), str(root), "--check-scripted",
         "--reference", str(reference), "--json", str(summary_file)],
        stdout=subprocess.PIPE, universal_newlines=True,
    )
    print(done.stdout, end="", flush=True)
    report("chain-summary.py --check-scripted", done.returncode == 0,
           done.stdout.strip().splitlines()[-1])
    summary = json.loads(summary_file.read_text("utf-8"))
    outcomes = {view["trajectory_id"]: view["outcome"] for view in summary["trajectories"]}
    problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]
                if view["problems"]}
    report("the five endings", outcomes == EXPECTED and not problems,
           "outcomes %s, problems %s" % (outcomes, problems))
    zero = next(v for v in summary["trajectories"] if v["trajectory_id"] == "zero-rows")
    report("zero rows fails the round and the parent",
           zero["parent_status"] == "failed" and zero["failed_child"]["zero_rows"]
           and zero["planner_calls"] == 1,
           "parent %s, child %s, planner calls %d"
           % (zero["parent_status"], zero["failed_child"], zero["planner_calls"]))
    bad = next(v for v in summary["trajectories"] if v["trajectory_id"] == "bad-step")
    report("an invalid step runs nothing",
           bad["plans"] == ["STOP"] and bad["children"] == []
           and bad["steps"][0]["issue_codes"][:1] == ["LITERAL_DOMAIN_UNKNOWN"],
           "plans %s, children %s, issues %s"
           % (bad["plans"], bad["children"], bad["steps"][0]["issue_codes"]))
    # Earlier rounds keep their rows when a later round fails the parent: the
    # scripted trajectory with its second step's window emptied.
    late = next(v for v in summary["trajectories"] if v["trajectory_id"] == "late-zero")
    report("rows of an earlier round survive a later failure",
           late["outcome"] == "execution_failure" and late["rows"] == {"s1_feb_ohlc": 1}
           and late["children"] == ["completed", "failed"] and not late["problems"],
           "outcome %s, rows %s, children %s, problems %s"
           % (late["outcome"], late["rows"], late["children"], late["problems"]))
    # A tampered value or a missing relation must fail criterion 4.
    for label, change in (("a value changed in the tenth decimal's place", "value"),
                          ("a reference for another statement", "sql"),
                          ("a relation missing from the reference", "missing")):
        tampered = work / ("reference-" + change)
        shutil.copytree(str(reference), str(tampered))
        if change == "value":
            path = tampered / "s1_feb_ohlc.jsonl"
            row = json.loads(path.read_text("utf-8"))
            row["return_percent"] += 2e-10
            path.write_text(json.dumps(row) + "\n", "utf-8")
        elif change == "sql":
            path = tampered / "s2_r1.sql"
            path.write_text(path.read_text("utf-8").replace("LIMIT 1001", "LIMIT 1000"), "utf-8")
        else:
            (tampered / "s2_r2.jsonl").rename(tampered / "s2_r2.jsonl.away")
        failed = subprocess.run(
            [sys.executable, str(STACK_DIR / "chain-summary.py"), str(root), "--check-scripted",
             "--reference", str(tampered)], stdout=subprocess.PIPE, universal_newlines=True)
        line = [l for l in failed.stdout.splitlines() if l.startswith("criterion 4")]
        report("criterion 4 rejects " + label,
               failed.returncode == 1 and bool(line) and "FAIL" in line[0],
               line[0][:200] if line else "no criterion 4 line")
    cap = next(v for v in summary["trajectories"] if v["trajectory_id"] == "row-cap")
    report("a relation over the row cap stops the chain",
           cap["plans"] == ["subgraph", "STOP"] and list(cap["rows"].values()) == [1001]
           and cap["adapter_stop_reason"] == "row_cap_exceeded",
           "plans %s, rows %s, adapter stop %s"
           % (cap["plans"], cap["rows"], cap["adapter_stop_reason"]))
    print("CHAIN_OFFLINE_CHECK_OK (work dir %s)" % work)


if __name__ == "__main__":
    main()
