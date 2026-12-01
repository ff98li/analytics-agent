#!/usr/bin/env python3
"""Offline end-to-end check for releases chain1 and chain3 (RELEASE-SPEC, "运行前").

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

Six trajectories:
  scripted   the pack's two scripted steps      -> final
  bad-step   a literal no allowed input covers  -> step_invalid, nothing runs
  zero-rows  an empty window                    -> execution_failure
  row-cap    1,794 unaggregated bars            -> row_cap_exceeded
  late-zero  a good step, then an empty join    -> execution_failure in round 2
  rewrite    a refused first step, rewritten    -> final

The first five run on one adapter process without any rewrite flag. The sixth
(chain3) is a model trajectory on a second adapter process started as in the
model phase: --max-rewrites 4 (2 before chain5) --rewrite-start-limit 540
--rewrite-seed 67 (since chain4), --local-http-config and --serving-manifest. Its
model calls go through the product's local-http
transport to a fake model endpoint in this script, which keeps every request
body, writes one vLLM-style "Received request" line per chat request to
vllm/vllm.log, and answers in order: the scripted first step with
materialize[0].from moved so that a node is left unused (the validator
refuses it), the valid first step, the valid second step. Lumilake must see
one plan per round; the second request must be the first one's two messages,
the refused reply verbatim and the repair message, and it must carry seed 67
while the first and the third carry the trajectory's seed.

Then chain-summary.py must give those outcomes and pass --check-scripted with
the reference rows chain-reference.py makes on the same database, must pair
the three model calls with the three request-log lines and count the rewrite
as passed, and must fail criterion 4 when a reference value, statement or
relation is wrong.

Release chain8: the fake endpoint writes its request line with the fields vLLM
prints (max_tokens, and json_object=True for a JSON request), because
chain-summary.py now pairs planner lines only. With --text-finals DIR (the
chain-finals/ directory) four more trajectories, view-f1-news-lite,
view-f2-single-aapl, view-f2-pair-aapl-nvda and view-f3-income-news-lite, run on
a third adapter process started with --text-mode view --text-model
the alias above and the scripted replies of DIR, into a directory of their own.
Each must end final; its round's child must hold exactly the two leaves s1_r1
and s1_v1; the view's rows must equal the first min(20, n) rows of s1_r1 with
the cut of DESIGN.md B.3 done in Python; and chain-summary.py on these records
must show no problem and text_node.status "emitted". So the view statement
goes through Lumilake's driver, str.format() and PostgreSQL.

Release chain9: with --memory-store FILE (a pool store chain-memory.py
build-pool made) one trajectory more, memory, runs the scripted case as a model
trajectory on a fourth adapter process started with the model phase's flags
plus --memory on --memory-store FILE, with a fake endpoint and request log of
its own (see check_memory). On line L, each --memory-ranker-arg ARG is
appended to that fourth adapter's command line. Without the option the output
is unchanged.

Release chain9, Part O: with --scripted-only only the scripted trajectory runs
of the six above. The failure trajectories and the model/rewrite trajectory are
not built, the fake model endpoint is not created, and none of the checks after
the scripted phase (the plan checks, chain-reference.py, chain-summary.py, the
criterion-4 probes, --text-finals, --memory-store) run. The scripted
trajectory runs and prints its own PASS/FAIL lines as usual; after its adapter
is stopped the script prints one line
"CHAIN_OFFLINE_SCRIPTED_DONE work dir <work>" and exits 0 when no line was a
FAIL; a FAIL line ends the process with exit code 1 and no such line. The
option cannot be combined with --text-finals, --memory-store or
--memory-ranker-arg.

Usage (Lumilake v0.1.10 venv; PGPASSFILE set for the database):
    <lumilake>/.venv/bin/python deploy/soc/stack/chain-offline-check.py \
        --lumilake-src <lumilake> --agent-src <analytics-agent>/src \
        --agent-python <python with pydantic and psycopg> \
        --pack-dir <chain pack> --dsn "host=127.0.0.1 port=... dbname=... user=..." \
        [--text-finals <deploy/soc/stack/chain-finals>] [--memory-store <pool.sqlite>] \
        [--memory-ranker-arg <ARG> ...] [--scripted-only]
"""

import argparse
import asyncio
import copy
import hashlib
import http.server
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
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
    "rewrite": "final",
}
def _model_from_env(variable, default, pattern, rule):
    """A model value for the overridden model, checked as chain-run.sh checks it."""

    value = os.environ.get(variable, "")
    if not value:
        return default
    if not re.fullmatch(pattern, value):
        sys.stderr.write("chain-offline-check.py: %s %s\n" % (variable, rule))
        raise SystemExit(2)
    return value


ALIAS = _model_from_env("STACK_CHAIN_MODEL_ALIAS", "cp5105-qwen3-8b",
                        r"[a-z0-9][a-z0-9._-]{0,63}",
                        "must match ^[a-z0-9][a-z0-9._-]{0,63}$")
REVISION = _model_from_env("STACK_CHAIN_MODEL_REVISION",
                           "b968826d9c46dd6066d109eabc6255188de91218",
                           r"[0-9a-f]{40}",
                           "must be 40 lowercase hexadecimal characters")
# The model phase's adapter flags (chain-run.sh).
REWRITE_SEED = 67
REWRITE_FLAGS = ["--max-rewrites", "4", "--rewrite-start-limit", "540",
                 "--rewrite-seed", str(REWRITE_SEED)]
# The repair message's first line as RELEASE-SPEC-chain3 prints it; taken from
# the spec, not from the product, so that a drift in either one shows here.
REPAIR_HEAD = "Your reply above was refused, so nothing from it was run. The validator reported:"
REFUSED_CODE = "NODE_UNREACHABLE"
# chain8: the scripted finals and the prompt view's limits (DESIGN.md A.3, B.3).
TEXT_FINALS = ("f1-news-lite", "f2-single-aapl", "f2-pair-aapl-nvda", "f3-income-news-lite")
VIEW_ROWS = 20
VIEW_CELL_CHARS = 2000


def report(label, ok, detail):
    print("%s %s: %s" % ("PASS" if ok else "FAIL", label, detail), flush=True)
    if not ok:
        raise SystemExit(1)


class ZeroRows(Exception):
    pass


class FakeModel:
    """A loopback stand-in for vLLM's OpenAI-compatible chat endpoint.

    Answers chat requests from a fixed list of reply texts, in order, keeps
    every request body, and writes one "Received request" line per chat
    request to a request log in vLLM's format, stamped with local time as
    vLLM stamps it. A request beyond the list is answered 503, so that an
    extra model call shows in the count instead of being served.
    """

    def __init__(self, key, replies, log_path):
        self.key = key
        self.replies = list(replies)
        self.log_path = log_path
        self.requests = []
        self._lock = threading.Lock()
        self._server = None
        self._thread = None

    def start(self):
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def _send(self, status, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802 - http.server naming
                if self.path != "/v1/chat/completions":
                    self._send(404, {"error": "not found"})
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                authorised = self.headers.get("Authorization") == "Bearer " + fake.key
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                request_id = uuid.uuid4().hex[:16]
                with fake._lock:
                    index = len(fake.requests)
                    fake.requests.append({"authorised": authorised, "body": body})
                    # Written on receipt, before the answer, as vLLM logs it,
                    # with json_object=True for a request that asks for JSON.
                    asked = ((body or {}).get("response_format") or {}) \
                        if isinstance((body or {}).get("response_format"), dict) else {}
                    with open(fake.log_path, "a", encoding="utf-8") as log:
                        log.write("(APIServer pid=%d) INFO %s [request_logger.py:63] "
                                  "Received request chatcmpl-%s: params: SamplingParams("
                                  "seed=%s, temperature=%s, max_tokens=%s, "
                                  "structured_outputs=%s)\n" % (
                                      os.getpid(), time.strftime("%m-%d %H:%M:%S"),
                                      request_id,
                                      *((body or {}).get(k) for k in
                                        ("seed", "temperature", "max_tokens")),
                                      "StructuredOutputsParams(json_object=True)"
                                      if asked.get("type") == "json_object" else "None"))
                if not authorised:
                    self._send(401, {"error": "unauthorised"})
                    return
                if index >= len(fake.replies) or not isinstance(body, dict):
                    self._send(503, {"error": "no scripted reply for request %d" % (index + 1)})
                    return
                text = fake.replies[index]
                # Plausible counts from the sizes: about four bytes a token.
                prompt_tokens = sum(len(str(m.get("content", "")).encode("utf-8")) // 4 + 4
                                    for m in body.get("messages") or [])
                completion_tokens = max(1, len(text.encode("utf-8")) // 4)
                self._send(200, {
                    "id": "chatcmpl-%s" % request_id,
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": ALIAS,
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": prompt_tokens,
                              "completion_tokens": completion_tokens,
                              "total_tokens": prompt_tokens + completion_tokens},
                })

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return int(self._server.server_address[1])

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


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


def rewrite_replies(scripted_steps):
    """The fake model's three reply texts: a refused first step, then the two good ones.

    The refused one materializes "ends", which leaves "ret" leading nowhere; it
    is still a JSON object, so the refusal comes from the validator.
    """
    refused = copy.deepcopy(scripted_steps[0])
    refused["materialize"][0]["from"] = "ends"
    return [json.dumps(refused), json.dumps(scripted_steps[0]), json.dumps(scripted_steps[1])]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lumilake-src", required=True)
    parser.add_argument("--agent-src", required=True)
    parser.add_argument("--agent-python", required=True)
    parser.add_argument("--pack-dir")
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--text-finals", default=None,
                        help="chain-finals/ directory: also run the four scripted finals in "
                             "--text-mode view (release chain8)")
    parser.add_argument("--memory-store", default=None,
                        help="a pool store built by chain-memory.py build-pool: also run the "
                             "scripted case as a model trajectory with --memory on (release "
                             "chain9)")
    parser.add_argument("--memory-ranker-arg", action="append", default=[], metavar="ARG",
                        help="an argument appended to the memory adapter's command line (release "
                             "chain9, line L: the ranking process), repeatable")
    parser.add_argument("--scripted-only", action="store_true",
                        help="run only the scripted trajectory (release chain9, Part O): no "
                             "failure or model trajectory and none of the checks after it")
    parser.add_argument("--writeback-control", default=None, metavar="FILE",
                        help="write-back control (release chain10, Part D): a JSON file with the "
                             "pack directory and, per model trajectory, its case, seed and raw "
                             "replies; the records are kept in --keep and none of the self-checks "
                             "after the run is made")
    parser.add_argument("--keep", default=None, metavar="DIR",
                        help="the directory the write-back control's records are copied to "
                             "(must not exist)")
    args = parser.parse_args()
    if args.writeback_control is not None:
        if args.keep is None:
            parser.error("--writeback-control needs --keep")
        for option, given in (("--text-finals", args.text_finals is not None),
                              ("--memory-store", args.memory_store is not None),
                              ("--memory-ranker-arg", bool(args.memory_ranker_arg)),
                              ("--scripted-only", args.scripted_only)):
            if given:
                parser.error("--writeback-control cannot be combined with " + option)
    else:
        if args.pack_dir is None:
            parser.error("--pack-dir is required")
        if args.keep is not None:
            parser.error("--keep needs --writeback-control")
    if args.scripted_only:
        # Part O: the scripted-only run is the six-trajectory run's first phase
        # alone, so the options that add later phases cannot go with it. A given
        # option counts even when its value is empty (--text-finals "").
        for option, given in (("--text-finals", args.text_finals is not None),
                              ("--memory-store", args.memory_store is not None),
                              ("--memory-ranker-arg", bool(args.memory_ranker_arg))):
            if given:
                parser.error("--scripted-only cannot be combined with " + option)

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

    control = None
    if args.writeback_control is not None:
        keep = Path(args.keep).resolve()
        if keep.exists() or keep.is_symlink():
            report("writeback control keep directory", False, "%s exists" % keep)
        try:
            control = json.loads(Path(args.writeback_control).read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001
            report("writeback control file", False, "unreadable: %s" % type(exc).__name__)
        if (not isinstance(control, dict) or not isinstance(control.get("pack_dir"), str)
                or not isinstance(control.get("trajectories"), list)
                or not control["trajectories"]):
            report("writeback control file", False, "needs pack_dir and trajectories")
        for item in control["trajectories"]:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not isinstance(item.get("case_id"), str)
                    or type(item.get("seed")) is not int
                    or not isinstance(item.get("replies"), list)
                    or not all(isinstance(reply, str) for reply in item["replies"])
                    or item.get("mode", "model") != "model"):
                report("writeback control file", False, "a trajectory is malformed")
        control_ids = [item["id"] for item in control["trajectories"]]
        if len(set(control_ids)) != len(control_ids):
            report("writeback control file", False, "trajectory ids repeat")
        for control_id in control_ids:
            # plan-<id>.json is written per trajectory; "model" is the aggregate
            # plan-model.json, and a path separator would leave the directory.
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", control_id) \
                    or control_id == "model":
                report("writeback control file", False,
                       "a trajectory id is not usable: %r" % control_id)
        pack = Path(control["pack_dir"]).resolve()
    else:
        pack = Path(args.pack_dir).resolve()
    work = Path(tempfile.mkdtemp(prefix="cp5105-chain-offline."))
    root = work / "chain"
    (root / "trajectories").mkdir(parents=True)
    if control is not None:
        specs = [{"id": item["id"], "case_id": item["case_id"], "seed": item["seed"],
                  "mode": "model"} for item in control["trajectories"]]
        scripted_steps = []
        model_specs = list(specs)
        plans = [("plan-model.json", model_specs), ("run-plan.json", model_specs)]
        for spec_entry in model_specs:
            plans.append(("plan-%s.json" % spec_entry["id"], [spec_entry]))
    else:
        scripted_steps = json.loads((pack / "scripted-replies.json").read_text("utf-8"))["steps"]
        specs = [{"id": "scripted", "case_id": "chain-scripted-aapl-feb", "seed": 0,
                  "mode": "scripted", "replies": str(pack / "scripted-replies.json")}]
        model_specs = []
        if not args.scripted_only:
            # Part O: the scripted-only run builds neither the failure trajectories
            # nor the model/rewrite trajectory, and never calls failure_replies or
            # rewrite_replies (both assume the pack's scripted first step).
            for name, steps in failure_replies(scripted_steps).items():
                path = work / ("replies-%s.json" % name)
                path.write_text(json.dumps({"steps": steps}), "utf-8")
                specs.append({"id": name, "case_id": "chain-scripted-aapl-feb", "seed": 0,
                              "mode": "scripted", "replies": str(path)})
            model_specs = [{"id": "rewrite", "case_id": "chain-scripted-aapl-feb", "seed": 0,
                            "mode": "model"}]
        # As chain-run.sh: one plan per adapter process, and the run plan with all.
        plans = [("plan-scripted.json", specs)]
        if not args.scripted_only:
            plans += [("plan-model.json", model_specs), ("run-plan.json", specs + model_specs)]
    for file_name, items in plans:
        (root / file_name).write_text(json.dumps({"trajectories": items}), "utf-8")

    # The fake model endpoint and the transport files the model phase writes.
    fake = None
    model_key = None
    if control is not None:
        model_key = secrets.token_hex(16)
        (root / "vllm").mkdir()
    elif not args.scripted_only:
        model_key = secrets.token_hex(16)
        (root / "vllm").mkdir()
        fake_replies = rewrite_replies(scripted_steps)
        fake = FakeModel(model_key, fake_replies, root / "vllm" / "vllm.log")

    token = secrets.token_hex(32)
    token_file = work / "adapter.token"
    token_file.write_text(token + "\n", "utf-8")
    running = []

    def start_adapter(label, plan_name, log_name, extra_args, extra_env, base=None):
        base = base or root
        port_file = work / (plan_name + ".port")
        adapter_log = open(work / log_name, "w")
        process = subprocess.Popen(
            [args.agent_python, "-m", "analytics_agent.chain.adapter",
             "--pack-dir", str(pack), "--trajectories", str(base / plan_name),
             "--record-dir", str(base / "adapter"), "--token-file", str(token_file),
             "--port-file", str(port_file)] + extra_args,
            env=dict(os.environ, PYTHONPATH=str(Path(args.agent_src).resolve()), **extra_env),
            stdout=adapter_log, stderr=subprocess.STDOUT,
        )
        running.append((process, adapter_log))
        for _ in range(100):
            if port_file.exists() and port_file.read_text().strip():
                break
            if process.poll() is not None:
                break
            time.sleep(0.1)
        if not port_file.exists():
            report(label, False, (work / log_name).read_text())
        return int(port_file.read_text())

    def stop_adapters():
        while running:
            process, adapter_log = running.pop()
            process.terminate()
            process.wait()
            adapter_log.close()

    try:
        port = None
        if control is None:
            port = start_adapter("adapter start", "plan-scripted.json", "adapter.log", [], {})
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

        def run_trajectory(spec_entry, port, base_root=None):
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
            base = (base_root or root) / "trajectories" / trajectory_id
            base.mkdir(parents=True)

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

        def write_transport(fake_port):
            snapshot = str(work / "model-snapshot")
            config = {
                "host": "127.0.0.1", "port": fake_port, "path": "/v1/chat/completions",
                "expected_server_alias": ALIAS, "model_artifact": snapshot,
                "model_revision": REVISION, "api_key_env": "CP5105_SOC_LOCAL_KEY",
                "socket_timeout_seconds": 60.0, "total_deadline_seconds": 60.0,
                "max_response_bytes": 1048576, "enable_thinking": False,
            }
            manifest = {
                "expected_server_alias": ALIAS, "model_artifact": snapshot,
                "model_revision": REVISION, "origin": "http://127.0.0.1:%d" % fake_port,
                "runtime": "fake model endpoint", "lifecycle_owner": "offline-check",
                "resource_owner": "offline-check", "reviewed_by": "offline-check",
                "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            for file_name, payload in (("local-http.json", config),
                                       ("serving-manifest.json", manifest)):
                (root / "vllm" / file_name).write_text(json.dumps(payload), "utf-8")

        if control is None:
            for spec_entry in specs:
                run_trajectory(spec_entry, port)
        stop_adapters()
        if control is not None:
            # Every trajectory has its own fake endpoint and its own reply list,
            # so a trajectory that stops early never feeds another one.
            for spec_entry, item in zip(specs, control["trajectories"]):
                fake_one = FakeModel(model_key, item["replies"], root / "vllm" / "vllm.log")
                fake_port = fake_one.start()
                write_transport(fake_port)
                model_port = start_adapter(
                    "writeback control adapter %s" % spec_entry["id"],
                    "plan-%s.json" % spec_entry["id"],
                    "adapter-%s.log" % spec_entry["id"],
                    ["--local-http-config", str(root / "vllm" / "local-http.json"),
                     "--serving-manifest", str(root / "vllm" / "serving-manifest.json")]
                    + REWRITE_FLAGS,
                    {"CP5105_SOC_LOCAL_KEY": model_key})
                run_trajectory(spec_entry, model_port)
                stop_adapters()
                fake_one.stop()
            shutil.copytree(str(root), str(keep))
            print("WRITEBACK_CONTROL_KEEP %s" % keep, flush=True)
            print("kept %d trajectories: %s" % (
                len(model_specs), " ".join(item["id"] for item in model_specs)), flush=True)
            return 0
        if args.scripted_only:
            # Part O: a FAIL line raised SystemExit(1) in report() already, so
            # reaching this line means the scripted trajectory passed.
            print("CHAIN_OFFLINE_SCRIPTED_DONE work dir %s" % work)
            return 0

        # The rewrite trajectory: a second adapter started as in the model phase,
        # its model calls going through the product's transport to the fake.
        fake_port = fake.start()
        write_transport(fake_port)
        model_port = start_adapter(
            "rewrite adapter start", "plan-model.json", "adapter-model.log",
            ["--local-http-config", str(root / "vllm" / "local-http.json"),
             "--serving-manifest", str(root / "vllm" / "serving-manifest.json")] + REWRITE_FLAGS,
            {"CP5105_SOC_LOCAL_KEY": model_key})
        for spec_entry in model_specs:
            run_trajectory(spec_entry, model_port)
    finally:
        stop_adapters()
        if fake is not None:
            fake.stop()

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
        json.dumps({entry["id"]: {"state": "finished"} for entry in specs + model_specs}),
        "utf-8")
    summary_file = work / "summary.json"
    done = subprocess.run(
        [sys.executable, str(STACK_DIR / "chain-summary.py"), str(root), "--check-scripted",
         "--reference", str(reference), "--json", str(summary_file)],
        stdout=subprocess.PIPE, universal_newlines=True,
    )
    print(done.stdout, end="", flush=True)
    # The rewrite block follows the verdict line, so the verdict is looked up.
    verdict = [line for line in done.stdout.splitlines() if line.startswith("CHAIN_SCRIPTED_")]
    report("chain-summary.py --check-scripted", done.returncode == 0,
           verdict[-1] if verdict else "no CHAIN_SCRIPTED_ line")
    summary = json.loads(summary_file.read_text("utf-8"))
    outcomes = {view["trajectory_id"]: view["outcome"] for view in summary["trajectories"]}
    problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]
                if view["problems"]}
    report("the six endings", outcomes == EXPECTED and not problems,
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

    # The rewrite trajectory: the rewrite stays inside one planner call.
    rewrite = next(v for v in summary["trajectories"] if v["trajectory_id"] == "rewrite")
    report("Lumilake kept one plan per round of the rewrite trajectory",
           rewrite["plans"] == ["subgraph", "subgraph", "STOP"] and rewrite["outcome"] == "final"
           and rewrite["planner_calls"] == 3 and rewrite["children"] == ["completed", "completed"],
           "plans %s, outcome %s, planner calls %d, children %s"
           % (rewrite["plans"], rewrite["outcome"], rewrite["planner_calls"],
              rewrite["children"]))

    # What the fake endpoint received, read against the adapter's record of step 1.
    bodies = [entry["body"] if isinstance(entry["body"], dict) else {}
              for entry in fake.requests]
    sent = [body.get("messages") if isinstance(body.get("messages"), list) else []
            for body in bodies]
    step_1 = json.loads((root / "adapter" / "rewrite" / "call-001.json").read_text("utf-8"))["step"]
    attempts = step_1.get("attempts") or []
    issues = ((attempts[0].get("validation") or {}).get("issues") or []) if attempts else []
    # The spec's first kind of report line: "- <code> at <path>: <message>".
    issue_line = ("- %s at %s: %s" % (issues[0]["code"], issues[0]["path"], issues[0]["message"])
                  if issues else None)
    settings = [tuple(body.get(key) for key in ("seed", "temperature", "max_tokens"))
                for body in bodies]
    repair = sent[1][3] if len(sent) > 1 and len(sent[1]) == 4 else {}
    repair_text = repair.get("content") if isinstance(repair.get("content"), str) else ""
    report("the endpoint got the first request, the rewrite and the next step",
           len(fake.requests) == 3 and all(entry["authorised"] for entry in fake.requests)
           and [len(messages) for messages in sent] == [2, 4, 2]
           and sent[1][:2] == sent[0]
           and sent[1][2] == {"role": "assistant", "content": fake_replies[0]}
           and repair.get("role") == "user"
           and repair_text.startswith(REPAIR_HEAD + "\n")
           and issues[:1] != [] and issues[0]["code"] == REFUSED_CODE
           and issue_line in repair_text.splitlines()
           # chain4: the rewrite alone is asked with the rewrite seed; the other
           # settings are the same in all three requests.
           and [setting[0] for setting in settings] == [0, REWRITE_SEED, 0]
           and len({setting[1:] for setting in settings}) == 1,
           "%d chat requests, messages %s, first two of request 2 equal request 1's: %s, "
           "third is reply 1 verbatim: %s, issue line %r in the repair message: %s, "
           "seed/temperature/max_tokens per request %s"
           % (len(fake.requests), [len(messages) for messages in sent],
              len(sent) > 1 and sent[1][:2] == sent[0],
              len(sent) > 1 and len(sent[1]) > 2
              and sent[1][2] == {"role": "assistant", "content": fake_replies[0]},
              issue_line, issue_line is not None and issue_line in repair_text.splitlines(),
              settings))
    report("the adapter recorded step 1 as two attempts",
           len(attempts) == 2 and step_1.get("outcome") == "emitted"
           and step_1.get("rewrite_stop") is None
           and attempts[0].get("verdict") == "step_invalid"
           and attempts[1].get("verdict") == "accepted"
           and len(sent) > 1 and attempts[1].get("added_messages") == sent[1][2:]
           and [a.get("seed") for a in attempts] == [0, REWRITE_SEED],
           "attempts %s, outcome %s, rewrite_stop %r, added messages equal request 2's last two: %s, "
           "recorded seeds %s"
           % ([a.get("verdict") for a in attempts], step_1.get("outcome"),
              step_1.get("rewrite_stop"),
              len(attempts) == 2 and len(sent) > 1
              and attempts[1].get("added_messages") == sent[1][2:],
              [a.get("seed") for a in attempts]))

    pairing = summary["vllm_pairing"]
    pair_line = summary["extra"].get("vllm request lines / paired with an adapter call", "")
    rewrites = summary["rewrites"]
    report("chain-summary.py pairs every model call and counts the rewrite",
           pairing["request_lines"] == 3 and pairing["paired"] == 3
           and pairing["model_calls"] == 3 and not pairing["unpaired_lines"]
           and pairing["calls_missing_a_line"] == 0 and "MISMATCH" not in pair_line
           and rewrite.get("vllm_requests") == {"calls": 3, "paired": 3}
           and not rewrite["problems"]
           and rewrites["fates"] == {"identical": 0, "passed": 1, "refused_same_first_code": 0,
                                     "refused_other_first_code": 0, "other": 0}
           and rewrites["model_trajectories_ran"] == 1
           and rewrites["final_within"] == [0, 1, 1]
           # chain5: the run's limit is four, so the two further counts are there.
           and rewrites.get("final_within_3_4") == [1, 1],
           "request lines / paired: %s, fates %s, final with at most 0/1/2 rewrites %s of %d"
           % (pair_line, rewrites["fates"], rewrites["final_within"],
              rewrites["model_trajectories_ran"]))
    ran = len(specs + model_specs)
    if args.text_finals:
        ran += check_text_finals(args, work, token_file, start_adapter, stop_adapters,
                                 run_trajectory)
    if args.memory_store:
        ran += check_memory(args, work, start_adapter, stop_adapters, run_trajectory,
                            scripted_steps, FakeModel, ALIAS, REVISION)
    print("CHAIN_OFFLINE_CHECK_OK (%d trajectories, work dir %s)" % (ran, work))


def frame_rows(df):
    """Rows of a stored pandas to_json text (column -> {row index -> value}), in index order."""
    frame = json.loads(df)
    indexes = sorted({int(index) for values in frame.values() for index in values})
    return [{column: values.get(str(index)) for column, values in frame.items()}
            for index in indexes]


def cut_cell(value):
    """The view's cut of B.3, done in Python."""
    if isinstance(value, str) and len(value) > VIEW_CELL_CHARS:
        return value[:VIEW_CELL_CHARS] + (" [cut: %d characters in all, the first %d shown]"
                                          % (len(value), VIEW_CELL_CHARS))
    return value


def check_text_finals(args, work, token_file, start_adapter, stop_adapters, run_trajectory):
    """Release chain8: the four scripted finals in --text-mode view (see the module text)."""
    finals = Path(args.text_finals).resolve()
    text_root = work / "chain-text"
    text_root.mkdir()
    specs = [{"id": "view-" + short, "case_id": "dev-v02-" + short, "seed": 0,
              "mode": "scripted", "replies": str(finals / (short + ".json"))}
             for short in TEXT_FINALS]
    for file_name in ("plan-text-finals.json", "run-plan.json"):
        (text_root / file_name).write_text(json.dumps({"trajectories": specs}), "utf-8")
    try:
        port = start_adapter("text adapter start", "plan-text-finals.json", "adapter-text.log",
                             ["--text-mode", "view", "--text-model", ALIAS], {}, base=text_root)
        for spec_entry in specs:
            run_trajectory(spec_entry, port, base_root=text_root)
    finally:
        stop_adapters()
    (text_root / "run-state.json").write_text(
        json.dumps({entry["id"]: {"state": "finished"} for entry in specs}), "utf-8")
    summary_file = work / "summary-text.json"
    done = subprocess.run(
        [sys.executable, str(STACK_DIR / "chain-summary.py"), str(text_root),
         "--json", str(summary_file)], stdout=subprocess.PIPE, universal_newlines=True)
    print(done.stdout, end="", flush=True)
    report("chain-summary.py on the text finals", done.returncode == 0,
           "exit code %d" % done.returncode)
    summary = json.loads(summary_file.read_text("utf-8"))
    views = {view["trajectory_id"]: view for view in summary["trajectories"]}
    for spec_entry in specs:
        trajectory_id = spec_entry["id"]
        view = views.get(trajectory_id) or {}
        node = view.get("text_node") or {}
        report("%s ends final with an emitted text node and no problem" % trajectory_id,
               view.get("outcome") == "final" and not view.get("problems")
               and node.get("status") == "emitted" and node.get("mode") == "view",
               "outcome %s, problems %s, text node %s"
               % (view.get("outcome"), view.get("problems"), node))
        result = json.loads((text_root / "trajectories" / trajectory_id /
                             "child-1-result.json").read_text("utf-8"))
        outputs = result["data"]["result"]["outputs"]["round_1"]
        leaves = {}
        for key, values in outputs.items():
            for op_id in ("s1_r1", "s1_v1"):
                if key.startswith("leaf_retrieval_round_1_%s_" % op_id) \
                        and key[len("leaf_retrieval_round_1_%s_" % op_id):].isdigit():
                    leaves[op_id] = values
        report("%s: the round's child holds exactly the leaves s1_r1 and s1_v1" % trajectory_id,
               len(outputs) == 2 and sorted(leaves) == ["s1_r1", "s1_v1"],
               "outputs %s" % sorted(outputs))
        root_rows = frame_rows(json.loads(leaves["s1_r1"][0])["table"]["df"])
        view_rows = frame_rows(json.loads(leaves["s1_v1"][0])["table"]["df"])
        expected = [{column: cut_cell(value) for column, value in row.items()}
                    for row in root_rows[:VIEW_ROWS]]
        cut = sum(1 for row in root_rows[:VIEW_ROWS] for value in row.values()
                  if isinstance(value, str) and len(value) > VIEW_CELL_CHARS)
        report("%s: the view is the first min(20, n) rows of s1_r1 with the cut" % trajectory_id,
               view_rows == expected,
               "%d root rows, %d view rows, %d cells cut" % (len(root_rows), len(view_rows), cut))
    return len(specs)


def check_memory(args, work, start_adapter, stop_adapters, run_trajectory, scripted_steps,
                 fake_model, alias, revision):
    """Release chain9 (DESIGN.md I.11, D.3): the scripted case as a model trajectory, memory on.

    A fourth adapter process is started with the model phase's flags plus --memory on
    --memory-store <the given pool store>, into a directory of its own, with its own fake model
    endpoint and request log. The endpoint answers as for the rewrite trajectory: a refused step
    1, the valid step 1, the valid step 2; Lumilake's driver loop runs it against the temporary
    PostgreSQL. Every request must carry exactly one worked_example line between policy and
    chain_state (lines 8, 9 and 10 of the 12), the rewrite must resend the first request's two
    messages, and the block's sha256 in each request must equal the step's record, the attempt's
    memory_block_sha256 and the block that open_and_choose and block_for_step give for this case
    on the same store, and pool.json's. The pool's record pool.json must stand beside the store
    and be readable (DESIGN.md I.14 B, F-004); when it is missing or unreadable the check fails
    before any adapter starts, with a FAIL line that says why. trajectory.json must
    name the chosen example, adapter/memory.json the same store sha256 before and after, the
    trajectory must end final with no problem in chain-summary.py, and chain-memory.py archive on
    these records must write its episode with nothing skipped.
    """
    store = Path(args.memory_store).resolve()
    # The pool's record beside the store is required: its blocks are compared below.
    pool_record = store.parent / "pool.json"
    pool, pool_problem = None, None
    if not pool_record.is_file():
        pool_problem = "missing"
    else:
        try:
            pool = json.loads(pool_record.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            pool_problem = "unreadable (%s)" % type(exc).__name__
        else:
            if not isinstance(pool, dict) or not isinstance(pool.get("blocks"), dict):
                pool_problem = "unreadable (not an object with a blocks object)"
    report("the pool's record pool.json beside the store is read",
           pool_problem is None,
           "%s: %s" % (pool_record, "read" if pool_problem is None else pool_problem))
    mem_root = work / "chain-memory"
    (mem_root / "vllm").mkdir(parents=True)
    spec_entry = {"id": "memory", "case_id": "chain-scripted-aapl-feb", "seed": 0,
                  "mode": "model"}
    # The adapter reads plan-memory.json (a port file of its own); the archive reads
    # plan-model.json, as in the job.
    for file_name in ("plan-memory.json", "plan-model.json", "run-plan.json"):
        (mem_root / file_name).write_text(json.dumps({"trajectories": [spec_entry]}), "utf-8")
    model_key = secrets.token_hex(16)
    replies = rewrite_replies(scripted_steps)
    fake = fake_model(model_key, replies, mem_root / "vllm" / "vllm.log")
    try:
        fake_port = fake.start()
        snapshot = str(work / "model-snapshot")
        config = {
            "host": "127.0.0.1", "port": fake_port, "path": "/v1/chat/completions",
            "expected_server_alias": alias, "model_artifact": snapshot,
            "model_revision": revision, "api_key_env": "CP5105_SOC_LOCAL_KEY",
            "socket_timeout_seconds": 60.0, "total_deadline_seconds": 60.0,
            "max_response_bytes": 1048576, "enable_thinking": False,
        }
        manifest = {
            "expected_server_alias": alias, "model_artifact": snapshot,
            "model_revision": revision, "origin": "http://127.0.0.1:%d" % fake_port,
            "runtime": "fake model endpoint", "lifecycle_owner": "offline-check",
            "resource_owner": "offline-check", "reviewed_by": "offline-check",
            "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        for file_name, payload in (("local-http.json", config),
                                   ("serving-manifest.json", manifest)):
            (mem_root / "vllm" / file_name).write_text(json.dumps(payload), "utf-8")
        port = start_adapter(
            "memory adapter start", "plan-memory.json", "adapter-memory.log",
            ["--local-http-config", str(mem_root / "vllm" / "local-http.json"),
             "--serving-manifest", str(mem_root / "vllm" / "serving-manifest.json")]
            + REWRITE_FLAGS + ["--memory", "on", "--memory-store", str(store)]
            + list(args.memory_ranker_arg),
            {"CP5105_SOC_LOCAL_KEY": model_key}, base=mem_root)
        run_trajectory(spec_entry, port, base_root=mem_root)
    finally:
        stop_adapters()
        fake.stop()
    (mem_root / "run-state.json").write_text(
        json.dumps({"memory": {"state": "finished"}}), "utf-8")
    adapter_log = (work / "adapter-memory.log").read_text("utf-8")
    report("the memory adapter read the store and chose an example",
           "chain-adapter memory on: store read" in adapter_log
           and "chain-adapter memory: memory example " in adapter_log
           and "memory on: 1 of 1 trajectories with an example" in adapter_log,
           "; ".join(line for line in adapter_log.splitlines()
                     if line.startswith("chain-adapter") and "memory" in line)[:600])

    # The block this case must get, computed apart from the adapter process.
    expected_run = subprocess.run(
        [args.agent_python, "-c", MEMORY_EXPECTED, str(Path(args.agent_src).resolve()),
         str(Path(args.pack_dir).resolve()), str(store)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    try:
        expected = json.loads(expected_run.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        expected = {}
    report("open_and_choose and block_for_step on the store, apart from the adapter",
           expected_run.returncode == 0 and expected.get("status") == "chosen",
           "example %s, blocks %s" % (expected.get("example"), sorted(expected.get("blocks", {}))))
    try:
        pool_blocks = {k: v["block_sha256"] for k, v in
                       (pool["blocks"].get(expected.get("example")) or {}).items()}
    except (AttributeError, KeyError, TypeError) as exc:
        report("the pool's record pool.json names the example's blocks", False,
               "%s: %s" % (pool_record, type(exc).__name__))

    bodies = [entry["body"] if isinstance(entry["body"], dict) else {} for entry in fake.requests]
    sent = [body.get("messages") if isinstance(body.get("messages"), list) else []
            for body in bodies]
    shapes, body_blocks = [], []
    for messages in sent:
        content = messages[1].get("content") if len(messages) > 1 else ""
        lines = content.split("\n") if isinstance(content, str) else []
        hits = [n for n, line in enumerate(lines) if line.startswith("worked_example: ")]
        shapes.append((len(lines), [n + 1 for n in hits],
                       lines[7][:8] if len(lines) > 7 else None,
                       lines[9][:13] if len(lines) > 9 else None))
        block = None
        if len(hits) == 1 and lines[hits[0]].endswith(","):
            block = lines[hits[0]][len("worked_example: "):-1]
        body_blocks.append(None if block is None else
                           hashlib.sha256(block.encode("utf-8")).hexdigest())
    report("every request carries one worked_example line between policy and chain_state",
           len(fake.requests) == 3 and all(entry["authorised"] for entry in fake.requests)
           and [len(messages) for messages in sent] == [2, 4, 2]
           and all(shape == (12, [9], "policy: ", "chain_state: ") for shape in shapes)
           and sent[1][:2] == sent[0],
           "%d requests, messages %s, (lines, block line, line 8, line 10) %s, rewrite resends "
           "the first two messages: %s" % (len(fake.requests), [len(m) for m in sent], shapes,
                                           len(sent) > 1 and sent[1][:2] == sent[0]))

    calls = [json.loads(path.read_text("utf-8")) for path in
             sorted((mem_root / "adapter" / "memory").glob("call-*.json"))]
    steps = [call["step"] for call in calls if isinstance(call.get("step"), dict)]
    recorded = []
    for step in steps:
        for attempt in step.get("attempts") or []:
            recorded.append((step["step_index"], (step.get("memory") or {}).get("block_sha256"),
                             attempt.get("memory_block_sha256"),
                             (step.get("memory") or {}).get("status")))
    want = [expected.get("blocks", {}).get(str(index)) for index, _s, _a, _st in recorded]
    from_pool = [pool_blocks.get(str(min(index, 3))) for index, _s, _a, _st in recorded]
    report("the block's sha256 in each request equals the records and the store's block",
           len(recorded) == 3 and [r[0] for r in recorded] == [1, 1, 2]
           and all(st == "used" for _i, _s, _a, st in recorded)
           and body_blocks == [r[1] for r in recorded] == [r[2] for r in recorded] == want
           and None not in want
           and from_pool == want,
           "requests %s, steps %s, attempts %s, expected %s, pool.json %s" % (
               [str(h)[:12] for h in body_blocks], [str(r[1])[:12] for r in recorded],
               [str(r[2])[:12] for r in recorded], [str(h)[:12] for h in want],
               [str(h)[:12] for h in from_pool]))

    summary = json.loads((mem_root / "adapter" / "memory" / "trajectory.json").read_text("utf-8"))
    start = json.loads((mem_root / "adapter" / "memory.json").read_text("utf-8"))
    report("trajectory.json names the chosen example; the store is unchanged by the read",
           (summary.get("memory") or {}).get("status") == "chosen"
           and (summary.get("memory") or {}).get("episode_id") == expected.get("example")
           and summary.get("adapter_stop_reason") == "final"
           and start.get("store_status") == "read"
           and start.get("store_sha256_before") is not None
           and start.get("store_sha256_before") == start.get("store_sha256_after"),
           "memory %s %s, stop %s, store %s, sha256 before %s after %s" % (
               (summary.get("memory") or {}).get("status"),
               (summary.get("memory") or {}).get("episode_id"),
               summary.get("adapter_stop_reason"), start.get("store_status"),
               str(start.get("store_sha256_before"))[:12],
               str(start.get("store_sha256_after"))[:12]))

    summary_file = work / "summary-memory.json"
    done = subprocess.run(
        [sys.executable, str(STACK_DIR / "chain-summary.py"), str(mem_root),
         "--json", str(summary_file)], stdout=subprocess.PIPE, universal_newlines=True)
    print(done.stdout, end="", flush=True)
    view = next((v for v in json.loads(summary_file.read_text("utf-8"))["trajectories"]
                 if v["trajectory_id"] == "memory"), {}) if summary_file.exists() else {}
    pairing = json.loads(summary_file.read_text("utf-8"))["vllm_pairing"] \
        if summary_file.exists() else {}
    report("chain-summary.py on the memory records: final, no problem, three calls paired",
           done.returncode == 0 and view.get("outcome") == "final" and not view.get("problems")
           and pairing.get("paired") == 3 and not pairing.get("unpaired_lines")
           and pairing.get("calls_missing_a_line") == 0,
           "exit %d, outcome %s, problems %s, paired %s" % (
               done.returncode, view.get("outcome"), view.get("problems"),
               pairing.get("paired")))

    archived = subprocess.run(
        [args.agent_python, str(STACK_DIR / "chain-memory.py"), "archive",
         "--agent-src", str(Path(args.agent_src).resolve()), "--arm", "on",
         "--run-dir", str(mem_root), "--pack-dir", str(Path(args.pack_dir).resolve()),
         "--store", str(work / "memory-episodes.sqlite"),
         "--export", str(work / "memory-episodes.json"),
         "--record", str(work / "memory-archive.json"), "--run-label", "offline-check"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    done_line = [line for line in archived.stdout.splitlines()
                 if line.startswith("MEMORY_EPISODES_DONE")]
    report("chain-memory.py archive on the memory records",
           archived.returncode == 0 and len(done_line) == 1
           and " written=1 " in done_line[0] and " skipped=0 " in done_line[0],
           done_line[0] if done_line else archived.stdout.strip()[-300:])
    print("OFFLINE_MEMORY_OK example %s, blocks %s" % (
        expected.get("example"), ",".join(str(h)[:12] for h in body_blocks)), flush=True)
    return 1


# Run with the agent's python: the block each step of the scripted case gets from the store,
# through open_and_choose and block_for_step (argv: agent src, pack dir, store).
MEMORY_EXPECTED = """
import json, sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from analytics_agent.chain import memory
pack = memory.load_pack(Path(sys.argv[2]))
start = memory.open_and_choose(Path(sys.argv[3]), context=pack.context, pack_cases=pack.cases,
                               pack_dir=Path(sys.argv[2]),
                               cases_by_trajectory={"memory": pack.cases["chain-scripted-aapl-feb"]})
choice = start.choices["memory"]
blocks = {}
for k in (1, 2, 3):
    _text, record = memory.block_for_step(choice, k)
    blocks[str(k)] = record["block_sha256"]
print(json.dumps({"status": choice.status, "blocks": blocks,
                  "example": choice.demonstration.demo_id if choice.demonstration else None}))
"""


if __name__ == "__main__":
    main()
