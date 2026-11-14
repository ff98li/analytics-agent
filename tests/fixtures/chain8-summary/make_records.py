"""Hand-made evidence of a chain8 job, in the layout of DESIGN.md B.7, for the reading scripts.

make(out, base=None, finals_sql=None, fork_tree=None) writes
    <out>/job-0000/08-lumilake-stack-0000.out    the job's marker lines
    <out>/job-0000/stack-logs-0000-handmade/chain  logs/chain of the four passes
    <out>/sacct-0000.txt                           one sacct line, COMPLETED 0:0
and returns the chain directory. Everything is made up by this module; nothing is taken from a
reference row. With ``base`` (a collected chain directory of an earlier run, read-only) pass-a
and pass-b start as copies of its model and scripted trajectories (adapter call records, parent
and child results; account paths scrubbed), so that the control of read-chain8.py holds; the
final steps of TEXT_TARGETS get their text node. Without it three small trajectories are made.
``finals_sql`` is a directory with <short>.final.sql and <short>.view.sql (the merge experiment's
statements), used as the templates of the four scripted finals; without it they are made up.
``fork_tree`` names a FlowMesh tree whose three file hashes the preflight record carries.

adversarial(chain, kind) edits a finished copy: "manifest-changed" (an arm A file changed after
the manifest), "duplicate-engine" (a second engine request for one trajectory), "text-before-
planner" (a text request line before pass-a's last planner line), "view-rows-0" (finals-b's
first view stored with no row), "engine-leaf-missing" (the first text leaf of pass-b removed
from its completed child). make(own_status=...) makes own requests that vLLM refused.

The text node, the proxy record and the own-step record follow DESIGN.md B.4, B.5 and B.6. The
request bodies are written by the canonical rule (sorted keys, no spaces); both routes of one
prompt get the same body, and the stub reply text is a function of the body, so equal bodies get
equal replies. Standard library only.
"""

import hashlib
import json
import os
import re
import shutil

T0 = 1763078400000  # epoch ms of the made-up job start
SHORTS = ("f1-news-lite", "f2-single-aapl", "f2-pair-aapl-nvda", "f3-income-news-lite")
TEXT_TARGETS = ("f1-news-lite-s0", "f1-news-lite-s1")
MODEL = "cp5105-qwen3-8b"
VIEW_ROWS = 20
CELL = 2000
FORK_FILES = ("worker/executors/api_executor.py", "shared/tasks/specs/misc.py",
              "worker/executors/utils/graph_templates.py")
ARM_A_EXCLUDED_DIRS = ("pass-b", "finals-b", "windows")
ARM_A_EXCLUDED_FILES = ("text-proxy/proxy.log", "vllm/vllm.log", "text-summary.json",
                        "text-summary.txt", "secret-scan.json", "arm-a-manifest.json")


def sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def scrub(text):
    """Account paths of the cluster replaced by a neutral one."""
    return re.sub(r"/home/[^/\s\"']+/[^/\s\"']+", "/home/ACCOUNT", text)


def stamp(ms):
    """vLLM's stamp MM-DD HH:MM:SS for a made-up epoch ms (UTC; only the order matters)."""
    rest = ms // 1000 % 86400
    return "11-14 %02d:%02d:%02d" % (rest // 3600, rest // 60 % 60, rest % 60)


def iso(ms):
    seconds = ms // 1000
    rest = seconds % 86400
    return "2026-11-14T%02d:%02d:%02d+0000" % (rest // 3600, rest // 60 % 60, rest % 60)


def request_line(ms, kind, seed):
    if kind == "planner":
        params = ("n=1, temperature=0.7, top_p=0.8, seed=%d, max_tokens=8192, structured_outputs="
                  "StructuredOutputsParams(json=None, json_object=True, structural_tag=None), "
                  "extra_args=None" % seed)
    else:
        params = ("n=1, temperature=0.7, top_p=0.8, seed=%d, max_tokens=1024, "
                  "structured_outputs=None, extra_args=None" % seed)
    return ("(APIServer pid=1) INFO %s [request_logger.py:63] Received request chatcmpl-%s: "
            "params: SamplingParams(%s), lora_request: None.\n" % (stamp(ms), sha(str(ms))[:16],
                                                                  params))


def frame_json(rows, columns):
    """pandas to_json's default layout: column -> {row index: value}."""
    return json.dumps({column: {str(index): row.get(column) for index, row in enumerate(rows)}
                       for column in columns})


def rows_of(df):
    frame = json.loads(df)
    indexes = sorted({int(index) for values in frame.values() for index in values})
    return [{column: values.get(str(index)) for column, values in frame.items()}
            for index in indexes]


def cut(value):
    if isinstance(value, str) and len(value) > CELL:
        return value[:CELL] + " [cut: %d characters in all, the first 2000 shown]" % len(value)
    return value


def view_rows(rows):
    return [{column: cut(value) for column, value in row.items()} for row in rows[:VIEW_ROWS]]


def view_sql(root_sql, columns):
    """The prompt view of DESIGN.md B.3 written out from the root's statement and columns."""
    head, tail = root_sql.rsplit(" ORDER BY ", 1)
    terms = tail.rsplit(" LIMIT ", 1)[0]
    qualified = ", ".join("chain_view_source." + term for term in terms.split(", "))
    select = []
    for column in columns:
        name = '"' + column["name"].replace('"', '""') + '"'
        ref = "chain_view_source." + name
        if column.get("type") == "text":
            select.append("CASE WHEN char_length(%s) > 2000 THEN left(%s, 2000) || ' [cut: ' || "
                          "char_length(%s) || ' characters in all, the first 2000 shown]' ELSE %s "
                          "END AS %s" % (ref, ref, ref, ref, name))
        else:
            select.append("%s AS %s" % (ref, name))
    return ("WITH chain_view_source AS (\n%s\n)\nSELECT %s FROM chain_view_source ORDER BY %s "
            "LIMIT 20" % (root_sql, ", ".join(select), qualified))


def doubled(text):
    return text.replace("{", "{{").replace("}", "}}")


def retrieval_op(op_id, sql):
    return {"data_spec": {"mode": "sql", "output_format": "jsonl", "template": doubled(sql),
                          "type": "lumid"}, "id": op_id, "inputs": [], "op": "DataRetrievalOp"}


def stored_value(sql, df, rows):
    return json.dumps({"index": 0, "query": sql, "params": {}, "table": {"df": df},
                       "rows": rows})


def render_user(df):
    """A stand-in for the fork's markdown rendering: deterministic text from the view."""
    rows = rows_of(df)
    columns = list(json.loads(df))
    lines = ["| " + " | ".join(columns) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(row[column]) for column in columns) + " |")
    return "\n".join(lines)


class Job:
    """One made-up job: the clock, the vLLM log, the proxy and the marks."""

    def __init__(self, chain):
        self.chain = chain
        self.now = T0
        self.log = bytearray()
        self.seq = 0
        self.seen_messages = {}
        self.seen_bodies = {}
        self.marks = []

    def tick(self, ms=1000):
        self.now += ms
        return self.now

    def mark(self, name):
        self.marks.append({"name": name, "vllm_bytes": len(self.log), "lumilake_bytes": 0,
                           "epoch_ms": self.tick()})

    def line(self, kind, seed, ms=None):
        self.log += request_line(ms or self.tick(), kind, seed).encode("utf-8")

    def send(self, name, trajectory_id, route, body, status=200, log_line=True):
        """One proxy record (B.5) and, for a forwarded 200, its text line in the vLLM log."""
        self.seq += 1
        seq = self.seq
        directory = os.path.join(self.chain, "text-proxy")
        os.makedirs(directory, exist_ok=True)
        request_file = "req-%04d.request.bin" % seq
        response_file = "req-%04d.response.bin" % seq
        with open(os.path.join(directory, request_file), "wb") as handle:
            handle.write(body)
        value = json.loads(body.decode("utf-8"))
        messages_sha = sha(canonical(value["messages"]))
        body_sha = sha(body)
        received = self.tick()
        if log_line:
            self.line("text", value["seed"], received)
        reply = "STUB REPLY %s" % body_sha
        if status == 200:
            response = {"choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": reply}}],
                        "usage": {"prompt_tokens": len(body) // 4, "completion_tokens": 20,
                                  "total_tokens": len(body) // 4 + 20}}
        else:
            response = {"error": {"type": "BadRequestError", "message": "made-up refusal"}}
        raw = json.dumps(response).encode("utf-8")
        with open(os.path.join(directory, response_file), "wb") as handle:
            handle.write(raw)
        record = {
            "version": "chain8-text-proxy/v1", "seq": seq, "pass": name,
            "trajectory_id": trajectory_id, "route": route,
            "path": "/r/%s/%s/%s/v1/chat/completions" % (name, trajectory_id, route),
            "client": "127.0.0.1:40000", "request_header_names": ["Content-Type", "Content-Length"],
            "auth": "ok", "refusal": None, "received_at": iso(received),
            "received_epoch_ms": received, "body_bytes": len(body), "body_sha256": body_sha,
            "body_canonical": canonical(value) == body, "body_seed": value["seed"],
            "body_max_tokens": value["max_tokens"], "body_has_response_format": False,
            "messages_sha256": messages_sha,
            "messages_seen_before": self.seen_messages.get(messages_sha, 0),
            "body_seen_before": self.seen_bodies.get(body_sha, 0),
            "request_file": request_file, "forwarded": True, "forwarded_epoch_ms": received,
            "upstream_status": status, "upstream_error": None, "upstream_ms": 900,
            "response_bytes": len(raw), "response_sha256": sha(raw),
            "response_file": response_file,
            "reply_text_sha256": sha(reply) if status == 200 else None,
            "reply_text_chars": len(reply) if status == 200 else None,
            "finish_reason": "stop" if status == 200 else None,
            "usage": response.get("usage"), "answered_status": status,
            "answered_epoch_ms": received + 900, "duration_ms": 900,
        }
        if status == 200:
            self.seen_messages[messages_sha] = self.seen_messages.get(messages_sha, 0) + 1
            self.seen_bodies[body_sha] = self.seen_bodies.get(body_sha, 0) + 1
        write_json(os.path.join(directory, "req-%04d.json" % seq), record)
        return record, reply


# --- trajectories ------------------------------------------------------------------------------

def pass_dir(chain, name):
    return chain if name == "pass-a" else os.path.join(chain, name)


def text_node(mode, instruction, seed, step_index, root_node, root_op, view_sql_text, outputs,
              node_id, url):
    view_op, text_op = "s%d_v1" % step_index, "s%d_t1" % step_index
    return {
        "version": "chain8-text-node/v1", "mode": mode, "status": "emitted", "reason": None,
        "detail": None, "node_id": node_id, "op": "summarize", "input_node": root_node,
        "input_op_id": root_op, "view_op_id": view_op, "text_op_id": text_op,
        "emitted_op_ids": [view_op] if mode == "view" else [view_op, text_op],
        "view_sql": view_sql_text, "view_row_limit": 20, "view_cell_chars": 2000,
        "instruction": instruction, "instruction_sha256": sha(instruction),
        "system_content": doubled(instruction), "output_fields": [], "outputs": outputs,
        "request": {"model": MODEL, "temperature": 0.7, "seed": seed, "max_tokens": 1024,
                    "chat_template_kwargs": {"enable_thinking": False}},
        "url": url, "timeout_sec": 180.0,
    }


def add_text_node(chain, name, trajectory_id, mode, call_number, round_index, seed,
                  instruction, node_id, outputs, view_override=None):
    """Turn the final step of one trajectory into a step with a text node of ``mode``."""
    base = pass_dir(chain, name)
    call_path = os.path.join(base, "adapter", trajectory_id, "call-%03d.json" % call_number)
    call = read_json(call_path)
    step = call["step"]
    (compiled,) = [entry for entry in step["compiled"] if entry["op_id"] in step["op_ids"]]
    root_op, root_sql = compiled["op_id"], compiled["sql"]
    index = step["step_index"]
    reply = call["reply"]
    if isinstance(step.get("text_node"), dict):
        # A call record the adapter itself wrote (a replay): its node and plan stay as written.
        node = step["text_node"]
        view_text = node["view_sql"]
    else:
        view_text = view_override or view_sql(root_sql, compiled["columns"])
        url = None if mode == "view" else (
            "http://127.0.0.1:19180/r/%s/%s/engine/v1/chat/completions" % (name, trajectory_id))
        node = text_node(mode, instruction, seed, index, compiled.get("node_id"), root_op,
                         view_text, outputs, node_id, url)
        step["text_node"] = node
        reply["ops"] = list(reply["ops"]) + [retrieval_op(node["view_op_id"], view_text)]
        if mode == "engine":
            reply["ops"].append({"id": node["text_op_id"], "op": "LLMChatOp",
                                 "inputs": [node["view_op_id"]], "made_up": True})
            reply["export"] = [node["view_op_id"]]
        write_json(call_path, call)
    # The child result: the view next to the root (view) or exported (engine).
    traj = os.path.join(base, "trajectories", trajectory_id)
    child_path = os.path.join(traj, "child-%d-result.json" % round_index)
    child = read_json(child_path)
    outputs_map = child["data"]["result"]["outputs"]["round_%d" % round_index]
    (root_key,) = [key for key in outputs_map
                   if re.match(r"^leaf_retrieval_round_\d+_%s_\d+$" % re.escape(root_op), key)]
    root_item = json.loads(outputs_map[root_key][0])
    rows = rows_of(root_item["table"]["df"])
    columns = list(json.loads(root_item["table"]["df"]))
    viewed = view_rows(rows)
    df = frame_json(viewed, columns)
    key = "retrieval_round_%d_%s_4242" % (round_index, node["view_op_id"])
    value = stored_value(view_text, df, len(viewed))
    outputs_map[("leaf_" if mode == "view" else "export_") + key] = [value]
    parent_path = os.path.join(traj, "parent-result.json")
    parent = read_json(parent_path)
    round_ = parent["data"]["result"]["outputs"]["round"]
    round_["plan"][round_index - 1] = reply
    if mode == "view":
        round_["results"][round_index - 1][key] = [{"df": df}]
    write_json(child_path, child)
    write_json(parent_path, parent)
    return node, df, child_path, outputs_map, round_


def finish_engine_leaf(child_path, round_index, node, reply_text, parent_path):
    child = read_json(child_path)
    outputs_map = child["data"]["result"]["outputs"]["round_%d" % round_index]
    outputs_map["leaf_llm_round_%d_%s_4343" % (round_index, node["text_op_id"])] = [
        json.dumps({"output": reply_text})]
    write_json(child_path, child)
    parent = read_json(parent_path)
    parent["data"]["result"]["outputs"]["round"]["results"][round_index - 1][
        "llm_round_%d_%s_4343" % (round_index, node["text_op_id"])] = [reply_text]
    write_json(parent_path, parent)


def write_trajectory(base, trajectory_id, seed, mode, steps, job, stop_reason):
    """A trajectory from ``steps``: dicts with kind, outcome, op (root op id or None), sql,
    columns, rows, issue (a code), node_id. Model calls get a planner line each."""
    adapter = os.path.join(base, "adapter", trajectory_id)
    traj = os.path.join(base, "trajectories", trajectory_id)
    plans, results, children, summary_steps = [], [], [], []
    number = 0
    for index, entry in enumerate(steps, start=1):
        number += 1
        at = job.tick()
        model = {"mode": "local_http" if mode == "model" else "scripted", "ok": True,
                 "phase": None, "error_code": None, "latency_ms": 500, "prompt_tokens": 900,
                 "completion_tokens": 120, "finish_reason": "stop",
                 "raw_text": json.dumps({"disposition": "generate", "continuation": entry["kind"],
                                         "nodes": [{"node_id": "made", "op": "scan"}]})}
        verdict = "accepted" if entry["outcome"] == "emitted" else entry["outcome"]
        attempt = {"attempt": 1, "added_messages": [], "seed": seed, "model": model,
                   "prompt_sha256": sha("%s-%d" % (trajectory_id, index)), "verdict": verdict,
                   "outcome": entry["outcome"], "issue_codes": [entry["issue"]] if entry.get(
                       "issue") else [], "refusal_code": entry.get("issue"),
                   "requested_at": iso(at), "kind": entry["kind"]}
        if mode == "model":
            job.line("planner", seed, at)
        step = {"step_index": index, "kind": entry["kind"], "outcome": entry["outcome"],
                "issue_codes": attempt["issue_codes"], "attempts": [attempt], "model": model,
                "prompt_sha256": attempt["prompt_sha256"], "rewrite_stop": None,
                "op_ids": [entry["op"]] if entry["outcome"] == "emitted" else [],
                "compiled": [], "execution": None}
        reply = {"next": "STOP"}
        if entry["outcome"] == "emitted":
            step["compiled"] = [{"op_id": entry["op"], "node_id": entry["node_id"],
                                 "sql": entry["sql"], "columns": entry["columns"],
                                 "order": "sort", "ctes": []}]
            step["execution"] = {"roots": [entry["node_id"]], "not_run": entry.get("not_run", []),
                                 "downstream_of_text_node": []}
            reply = {"next": "subgraph", "ops": [retrieval_op(entry["op"], entry["sql"])]}
            position = len(children) + 1
            df = frame_json(entry["rows"], [column["name"] for column in entry["columns"]])
            child_id = "req-%s-%d" % (trajectory_id, position)
            children.append(child_id)
            key = "retrieval_round_%d_%s_4141" % (position, entry["op"])
            write_json(os.path.join(traj, "child-%d-record.json" % position), {
                "ok": True, "data": {"job_id": child_id, "status": "completed",
                                     "parent_job_id": "req-%s-parent" % trajectory_id}})
            write_json(os.path.join(traj, "child-%d-result.json" % position), {
                "ok": True, "data": {"job_id": child_id, "result": {"outputs": {
                    "round_%d" % position: {"leaf_" + key: [stored_value(
                        entry["sql"], df, len(entry["rows"]))]}}}}})
            results.append({key: [{"df": df}]})
        plans.append(reply)
        write_json(os.path.join(adapter, "call-%03d.json" % number), {
            "call": number, "received_at": iso(at), "state": "answered", "seed": seed,
            "step": step, "reply": reply})
        summary_steps.append({"step_index": index, "kind": entry["kind"],
                              "outcome": entry["outcome"], "attempts": 1,
                              "observed": entry["outcome"] == "emitted",
                              "observed_rows": len(entry["rows"]) if entry.get("rows") else None,
                              "op_ids": step["op_ids"], "rewrite_stop": None,
                              "issue_codes": step["issue_codes"]})
    if stop_reason == "final":
        number += 1
        write_json(os.path.join(adapter, "call-%03d.json" % number), {
            "call": number, "received_at": iso(job.tick()), "state": "answered",
            "seed": seed, "step": None, "reply": {"next": "STOP"}})
        plans.append({"next": "STOP"})
    write_json(os.path.join(adapter, "trajectory.json"), {
        "trajectory_id": trajectory_id, "seed": seed, "mode": mode, "planner_calls": number,
        "adapter_stop_reason": stop_reason, "adapter_stop_detail": None, "max_rewrites": 4,
        "rewrite_seed": 67, "steps": summary_steps})
    write_json(os.path.join(traj, "parent-record.json"), {
        "ok": True, "data": {"job_id": "req-%s-parent" % trajectory_id, "status": "completed",
                             "error": None, "child_job_ids": children}})
    write_json(os.path.join(traj, "parent-result.json"), {
        "ok": True, "data": {"job_id": "req-%s-parent" % trajectory_id, "result": {"outputs": {
            "round": {"plan": plans, "results": results}}}}})


MADE_COLUMNS = [{"name": "id", "nullable": False, "type": "integer"},
                {"name": "title", "nullable": True, "type": "text"}]
MADE_SQL = ('WITH c1 AS (SELECT CAST(t."id" AS bigint) AS "id", CAST(t."title" AS text) AS '
            '"title" FROM "demo"."made_up" AS t)\nSELECT "id", "title" FROM c1 ORDER BY "id" '
            'ASC NULLS LAST, "title" COLLATE "C" ASC NULLS LAST LIMIT 1001')


def made_rows(count, long_cell=False):
    rows = [{"id": number, "title": "made-up title %d" % number} for number in range(count)]
    if long_cell and rows:
        rows[0]["title"] = "x" * 2500
    return rows


def synthetic_model_pass(chain, job):
    """pass-a without a base: one scripted trajectory and two model trajectories."""
    specs = [{"id": "scripted", "case_id": "chain-scripted-aapl-feb", "seed": 0,
              "mode": "scripted", "replies": "/stack/chain-pack/scripted-replies.json"},
             {"id": "m-final-s0", "case_id": "dev-v02-f1-news-lite", "seed": 0, "mode": "model"},
             {"id": "m-stop-s0", "case_id": "dev-v02-f2-single-aapl", "seed": 0, "mode": "model"}]
    write_trajectory(chain, "scripted", 0, "scripted", [
        {"kind": "final", "outcome": "emitted", "op": "s1_r1", "node_id": "n1", "sql": MADE_SQL,
         "columns": MADE_COLUMNS, "rows": made_rows(2)}], job, "final")
    write_trajectory(chain, "m-final-s0", 0, "model", [
        {"kind": "continue", "outcome": "emitted", "op": "s1_r1", "node_id": "n1",
         "sql": MADE_SQL, "columns": MADE_COLUMNS, "rows": made_rows(3)},
        {"kind": "final", "outcome": "emitted", "op": "s2_r1", "node_id": "n3", "sql": MADE_SQL,
         "columns": MADE_COLUMNS, "rows": made_rows(25, long_cell=True), "not_run": ["n4"]}],
        job, "final")
    write_trajectory(chain, "m-stop-s0", 0, "model", [
        {"kind": "final", "outcome": "step_invalid", "op": None, "issue": "REF_MISSING"}],
        job, "step_invalid")
    return specs, ["m-final-s0"]


def copy_base(base, target, job):
    """pass-a or pass-b as a copy of an earlier run's trajectories (account paths scrubbed)."""
    plan = json.loads(scrub(open(os.path.join(base, "run-plan.json"), encoding="utf-8").read()))
    for spec in plan["trajectories"]:
        trajectory_id = spec["id"]
        shutil.copytree(os.path.join(base, "adapter", trajectory_id),
                        os.path.join(target, "adapter", trajectory_id))
        source = os.path.join(base, "trajectories", trajectory_id)
        for name in sorted(os.listdir(source)) if os.path.isdir(source) else []:
            if re.match(r"^(child-\d+-(record|result)|parent-(record|result))\.json$", name):
                os.makedirs(os.path.join(target, "trajectories", trajectory_id), exist_ok=True)
                shutil.copyfile(os.path.join(source, name),
                                os.path.join(target, "trajectories", trajectory_id, name))
    return plan["trajectories"], [spec["id"] for spec in plan["trajectories"]
                                  if spec["id"] in TEXT_TARGETS]


def replace_adapter(root, targets, records):
    """Call records of the targets from ``records`` (account paths scrubbed)."""
    if not records:
        return
    for trajectory_id in targets:
        target = os.path.join(root, "adapter", trajectory_id)
        source = os.path.join(records, trajectory_id)
        for name in sorted(os.listdir(source)):
            with open(os.path.join(source, name), encoding="utf-8") as handle:
                record = json.loads(scrub(handle.read()))
            # A replay runs on another clock: the copied run's times are kept, so that its
            # model calls still pair with the request lines of the copied log.
            copied = os.path.join(target, name)
            if name.startswith("call-") and os.path.exists(copied):
                old = read_json(copied)
                record["received_at"] = old.get("received_at")
                old_attempts = ((old.get("step") or {}).get("attempts")) or []
                for attempt, old_attempt in zip(((record.get("step") or {}).get("attempts"))
                                                or [], old_attempts):
                    if isinstance(attempt, dict) and isinstance(old_attempt, dict):
                        attempt["requested_at"] = old_attempt.get("requested_at")
            write_json(copied, record)


def base_planner_lines(base):
    with open(os.path.join(base, "vllm", "vllm.log"), "rb") as handle:
        log = scrub(handle.read().decode("utf-8", "replace")).encode("utf-8")
    lines = [line + b"\n" for line in log.split(b"\n") if b"Received request" in line]
    return log, lines


def final_call(chain, name, trajectory_id):
    """(call number, round index, step) of the trajectory's last emitted final step."""
    directory = os.path.join(pass_dir(chain, name), "adapter", trajectory_id)
    found, emitted = None, 0
    for file_name in sorted(os.listdir(directory)):
        if not re.match(r"^call-\d{3}\.json$", file_name):
            continue
        step = read_json(os.path.join(directory, file_name)).get("step")
        if isinstance(step, dict) and step.get("outcome") == "emitted":
            emitted += 1
            if step.get("kind") == "final":
                found = (int(file_name[5:8]), emitted, step)
    return found


def instruction_of(step):
    for attempt in reversed(step.get("attempts") or []):
        for node in (attempt.get("candidate") or {}).get("nodes") or []:
            if node.get("op") == "summarize":
                return node["params"]["instruction"], node["node_id"]
    return "Summarize the made-up rows in two sentences.", "n4"


def finals(chain, name, job, finals_sql):
    """The four scripted finals; returns (specs, {trajectory id: view statement or None})."""
    base = pass_dir(chain, name)
    views = {}
    specs = [{"id": "final-" + short, "case_id": "dev-v02-" + short, "seed": 0,
              "mode": "scripted", "replies": "/stack/chain-finals/%s.json" % short}
             for short in SHORTS]
    counts = {"f1-news-lite": 5, "f2-single-aapl": 1, "f2-pair-aapl-nvda": 2,
              "f3-income-news-lite": 3}
    for spec, short in zip(specs, SHORTS):
        sql = MADE_SQL
        views[spec["id"]] = None
        if finals_sql:
            with open(os.path.join(finals_sql, short + ".final.sql"), encoding="utf-8") as handle:
                sql = handle.read().rstrip("\n")
            with open(os.path.join(finals_sql, short + ".view.sql"), encoding="utf-8") as handle:
                views[spec["id"]] = handle.read().rstrip("\n")
        write_trajectory(base, spec["id"], 0, "scripted", [
            {"kind": "final", "outcome": "emitted", "op": "s1_r1", "node_id": "root",
             "sql": sql, "columns": MADE_COLUMNS, "rows": made_rows(counts[short]),
             "not_run": ["summary"]}], job, "final")
    write_json(os.path.join(base, "run-plan.json"), {"trajectories": specs})
    write_json(os.path.join(base, "plan-finals.json"), {"trajectories": specs})
    write_json(os.path.join(base, "run-state.json"),
               {spec["id"]: {"state": "finished"} for spec in specs})
    return specs, views


def own_record(name, trajectory_id, node, df, child, key, body, record, reply, step_index):
    user = render_user(df)
    return {
        "version": "chain8-own-step/v1", "trajectory_id": trajectory_id, "pass": name,
        "status": "sent", "reason": None, "step_index": step_index,
        "source": {"child_result": child, "output_key": key, "df_sha256": sha(df),
                   "df_chars": len(df), "view_rows": len(rows_of(df))},
        "instruction_sha256": node["instruction_sha256"],
        "system_content_sha256": sha(node["system_content"]),
        "user_content_sha256": sha(user), "user_content_chars": len(user),
        "request_fields": node["request"], "body_bytes": len(body), "body_sha256": sha(body),
        "url_path": record["path"], "sent_epoch_ms": record["received_epoch_ms"],
        "answered_epoch_ms": record["answered_epoch_ms"], "duration_ms": 900,
        "http_status": record["upstream_status"], "response_sha256": record["response_sha256"],
        "reply_text": reply if record["upstream_status"] == 200 else None,
        "reply_text_sha256": record["reply_text_sha256"],
        "finish_reason": record["finish_reason"], "usage": record["usage"], "error": None,
        "renderer": {"fork_src": "/stack/FlowMesh-chain-v09/src", "graph_templates_sha256": "0" * 64,
                     "pandas": "2.3.3", "tabulate": "0.9.0"},
    }


def body_for(node, df):
    messages = [{"role": "system", "content": node["system_content"]},
                {"role": "user", "content": render_user(df)}]
    return canonical(dict(node["request"], messages=messages))


def own_step(chain, name, specs, nodes, job, status_for=None):
    """The own step on one pass: a record per trajectory of the run plan, sends through the proxy."""
    base = pass_dir(chain, name)
    directory = os.path.join(base, "own-step")
    os.makedirs(directory, exist_ok=True)
    counts = {"started_epoch_ms": job.tick(), "sent": 0, "no_text_node": 0, "not_sent": 0,
              "failed": 0, "deadline_epoch": (T0 // 1000) + 4380}
    for spec in specs:
        trajectory_id = spec["id"]
        if trajectory_id not in nodes:
            write_json(os.path.join(directory, trajectory_id + ".json"), {
                "version": "chain8-own-step/v1", "trajectory_id": trajectory_id, "pass": name,
                "status": "not_sent", "reason": "no_text_node"})
            counts["no_text_node"] += 1
            continue
        node, df, child, key, step_index = nodes[trajectory_id]
        body = body_for(node, df)
        status = (status_for or {}).get(trajectory_id, 200)
        # A request vLLM refuses before logging it leaves no request line.
        record, reply = job.send(name, trajectory_id, "own", body, status=status,
                                 log_line=status == 200)
        write_json(os.path.join(directory, trajectory_id + ".json"),
                   own_record(name, trajectory_id, node, df, child, key, body, record, reply,
                              step_index))
        counts["sent"] += 1
    counts["ended_epoch_ms"] = job.tick()
    write_json(os.path.join(directory, "run.json"), counts)
    with open(os.path.join(base, "own-step.log"), "w", encoding="utf-8") as handle:
        handle.write("own step %s: sent %d\n" % (name, counts["sent"]))


def text_pass(chain, name, specs, targets, mode, job, views=None):
    """Text nodes on the targets' final steps; mode engine also sends the engine request."""
    nodes = {}
    for spec in specs:
        if spec["id"] not in targets:
            continue
        number, round_index, step = final_call(chain, name, spec["id"])
        instruction, node_id = instruction_of(step)
        node, df, child_path, _outputs, _round = add_text_node(
            chain, name, spec["id"], mode, number, round_index, spec["seed"], instruction,
            node_id, [], view_override=(views or {}).get(spec["id"]))
        prefix = "leaf_" if mode == "view" else "export_"
        key = prefix + "retrieval_round_%d_%s_4242" % (round_index, node["view_op_id"])
        relative = os.path.relpath(child_path, pass_dir(chain, name))
        nodes[spec["id"]] = (node, df, relative, key, step["step_index"])
        if mode == "engine":
            record, reply = job.send(name, spec["id"], "engine", body_for(node, df))
            finish_engine_leaf(child_path, round_index, node, reply,
                               os.path.join(os.path.dirname(child_path), "parent-result.json"))
    return nodes


def manifest(chain, log):
    files = {}
    for directory, dirs, names in os.walk(chain):
        relative_dir = os.path.relpath(directory, chain)
        if relative_dir.split(os.sep)[0] in ARM_A_EXCLUDED_DIRS:
            continue
        for file_name in names:
            relative = os.path.normpath(os.path.join(relative_dir, file_name))
            if relative in ARM_A_EXCLUDED_FILES:
                continue
            with open(os.path.join(directory, file_name), "rb") as handle:
                files[relative] = sha(handle.read())
    write_json(os.path.join(chain, "arm-a-manifest.json"), {
        "version": "chain8-arm-a-manifest/v1", "files": files,
        "vllm_log_prefix": {"bytes": len(log), "sha256": sha(bytes(log))}})
    return len(files)


def preflight(chain, fork_tree):
    hashes = {}
    for relative in FORK_FILES:
        path = os.path.join(fork_tree, "src", relative) if fork_tree else None
        if path and os.path.exists(path):
            with open(path, "rb") as handle:
                hashes[relative] = sha(handle.read())
        else:
            hashes[relative] = sha("made-up " + relative)
    write_json(os.path.join(chain, "text-preflight.json"), {
        "version": "chain8-preflight/v1", "ok": True, "errors": [],
        "versions": {"tabulate": "0.9.0", "pandas": "2.3.3", "httpx": "0.28.1",
                     "protobuf": "6.31.1"},
        "render": {"user_content_sha256": sha("made-up render"), "user_content_chars": 120},
        "files": hashes, "expected_tree": "/stack/FlowMesh-chain-v09",
        "observed_tree": "/stack/FlowMesh-chain-v09", "tree_match": True, "fallback": False,
        "trusted_origins_count": 1})


def make(out, base=None, finals_sql=None, fork_tree=None, own_status=None, adapter_records=None):
    """``own_status`` {pass: {trajectory id: HTTP status}} makes own requests that vLLM refused.
    ``adapter_records`` {"pass-a" | "pass-b": directory of adapter records, one directory per
    trajectory} replaces the copied call records of TEXT_TARGETS by those (a replay through the
    adapter of this release), so the text nodes and plans are the adapter's own."""
    job_dir = os.path.join(out, "job-0000")
    chain = os.path.join(job_dir, "stack-logs-0000-handmade", "chain")
    os.makedirs(chain)
    job = Job(chain)
    if base:
        startup, planner_lines = base_planner_lines(base)
        head = startup.split(b"Received request")[0]
        head = head[:head.rfind(b"\n") + 1]
        job.log += head
    # Phase 2 and pass-a.
    job.mark("pass-a-start")
    if base:
        specs, targets = copy_base(base, chain, job)
        replace_adapter(chain, targets, (adapter_records or {}).get("pass-a"))
        for line in planner_lines:
            job.log += line
        state = read_json(os.path.join(base, "run-state.json"))
        with open(os.path.join(base, "scripted-check.txt"), encoding="utf-8") as handle:
            scripted_check = handle.read()
    else:
        specs, targets = synthetic_model_pass(chain, job)
        state = {spec["id"]: {"state": "finished"} for spec in specs}
        scripted_check = "criterion 3 made up: PASS (made up)\nCHAIN_SCRIPTED_OK\n"
    write_json(os.path.join(chain, "run-plan.json"), {"trajectories": specs})
    write_json(os.path.join(chain, "plan-model.json"),
               {"trajectories": [spec for spec in specs if spec["mode"] == "model"]})
    write_json(os.path.join(chain, "run-state.json"), state)
    with open(os.path.join(chain, "scripted-check.txt"), "w", encoding="utf-8") as handle:
        handle.write(scripted_check)
    write_json(os.path.join(chain, "vllm", "ready.json"),
               {"ready": True, "seconds": 120, "alias": MODEL})
    preflight(chain, fork_tree)
    nodes_a = text_pass(chain, "pass-a", specs, targets, "view", job)
    job.mark("pass-a-end")
    finals_specs, views = finals(chain, "finals-a", job, finals_sql)
    nodes_fa = text_pass(chain, "finals-a", finals_specs, [s["id"] for s in finals_specs],
                         "view", job, views)
    job.mark("finals-a-end")
    statuses = own_status or {}
    own_step(chain, "pass-a", specs, nodes_a, job, statuses.get("pass-a"))
    own_step(chain, "finals-a", finals_specs, nodes_fa, job, statuses.get("finals-a"))
    job.mark("own-a-end")
    write_vllm(chain, job)
    files = manifest(chain, job.log)
    # Arm B.
    job.mark("pass-b-start")
    passb = os.path.join(chain, "pass-b")
    if base:
        copy_base(base, passb, job)
        replace_adapter(passb, targets, (adapter_records or {}).get("pass-b"))
        for line in planner_lines:
            job.log += line
    else:
        synthetic_model_pass(passb, job)
    model_specs = [spec for spec in specs if spec["mode"] == "model"]
    write_json(os.path.join(passb, "run-plan.json"), {"trajectories": model_specs})
    write_json(os.path.join(passb, "plan-model.json"), {"trajectories": model_specs})
    write_json(os.path.join(passb, "run-state.json"),
               {spec["id"]: {"state": "finished"} for spec in model_specs})
    nodes_b = text_pass(chain, "pass-b", model_specs, targets, "engine", job)
    job.mark("pass-b-end")
    own_step(chain, "pass-b", model_specs, nodes_b, job, statuses.get("pass-b"))
    job.mark("own-b1-end")
    finals_b, views_b = finals(chain, "finals-b", job, finals_sql)
    nodes_fb = text_pass(chain, "finals-b", finals_b, [s["id"] for s in finals_b], "engine", job,
                         views_b)
    job.mark("finals-b-end")
    own_step(chain, "finals-b", finals_b, nodes_fb, job, statuses.get("finals-b"))
    job.mark("own-b2-end")
    write_vllm(chain, job)
    write_windows(chain, job)
    write_json(os.path.join(chain, "secret-scan.json"), {
        "files": {}, "totals": {"text_bearer": 0, "vllm_key": 0, "adapter_token": 0}})
    with open(os.path.join(job_dir, "08-lumilake-stack-0000.out"), "w", encoding="utf-8") as out_:
        out_.write("\n".join([
            "[stack-up] FLOWMESH_TREE /stack/FlowMesh-chain-v09",
            "[stack-up] STACK_UP_OK on node deployment=0000",
            "[chain-run] 00:00:01 CHAIN8_TEXT_SETUP_OK",
            "[chain-run] 00:00:02 CHAIN_DATA_OK",
            "CHAIN_SCRIPTED_OK",
            "[chain-run] 00:00:03 CHAIN8_TEXT_PREFLIGHT ok=1 tree_match=1 tabulate=0.9.0",
            "[chain-run] 00:00:04 CHAIN8_PROXY_READY port=19180",
            "[chain-run] 00:00:05 CHAIN8_OWN_STEP pass=pass-a sent=%d no_text_node=%d not_sent=0 "
            "failed=0" % (len(nodes_a), len(specs) - len(nodes_a)),
            "[chain-run] 00:00:06 CHAIN8_OWN_STEP pass=finals-a sent=4 no_text_node=0 not_sent=0 "
            "failed=0",
            "[chain-run] 00:00:07 CHAIN8_FINALS_A_CLOSED",
            "[chain-run] 00:00:08 CHAIN8_ARM_A_CLOSED files=%d" % files,
            "[chain-run] 00:00:09 CHAIN8_PASS_B_CLOSED",
            "[chain-run] 00:00:10 CHAIN8_FINALS_B_CLOSED",
            "[chain-run] 00:00:11 CHAIN_PIPELINE_OK",
            "[chain-run] 00:00:12 CHAIN8_SECRET_SCAN text_bearer=0 vllm_key=0 adapter_token=0",
            "=== STACK_TEST_MODE_OK; made-up job ===", ""]))
    with open(os.path.join(out, "sacct-0000.txt"), "w", encoding="utf-8") as handle:
        handle.write("0000|lumilake-stack|gpu|COMPLETED|0:0|00:39:00|||node|||\n")
    return chain


def write_vllm(chain, job):
    os.makedirs(os.path.join(chain, "vllm"), exist_ok=True)
    with open(os.path.join(chain, "vllm", "vllm.log"), "wb") as handle:
        handle.write(bytes(job.log))


def write_windows(chain, job):
    directory = os.path.join(chain, "windows")
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "offsets.jsonl"), "w", encoding="utf-8") as handle:
        for mark in job.marks:
            handle.write(json.dumps(mark) + "\n")
    at = {mark["name"]: mark["vllm_bytes"] for mark in job.marks}
    spans = (("pass-a", "pass-a-start", "pass-a-end"), ("finals-a", "pass-a-end", "finals-a-end"),
             ("own-a", "finals-a-end", "own-a-end"), ("pass-b", "pass-b-start", "pass-b-end"),
             ("own-b1", "pass-b-end", "own-b1-end"), ("finals-b", "own-b1-end", "finals-b-end"),
             ("own-b2", "finals-b-end", "own-b2-end"))
    for span, start, end in spans:
        with open(os.path.join(directory, "vllm-%s.log" % span), "wb") as handle:
            handle.write(bytes(job.log[at[start]:at[end]]))


# --- adversarial copies ------------------------------------------------------------------------

def adversarial(chain, kind):
    if kind == "manifest-changed":
        path = os.path.join(chain, "finals-a", "adapter", "final-f1-news-lite", "trajectory.json")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(" ")
    elif kind == "duplicate-engine":
        directory = os.path.join(chain, "text-proxy")
        names = sorted(name for name in os.listdir(directory) if re.match(r"^req-\d+\.json$", name))
        records = [read_json(os.path.join(directory, name)) for name in names]
        (first,) = [record for record in records if record["route"] == "engine"][:1]
        twin = dict(first, seq=len(records) + 1, messages_seen_before=first["messages_seen_before"]
                    + 1, body_seen_before=first["body_seen_before"] + 1)
        write_json(os.path.join(directory, "req-%04d.json" % twin["seq"]), twin)
    elif kind == "text-before-planner":
        # One text line right at pass-a's start: before every planner line of pass-a.
        log_path = os.path.join(chain, "vllm", "vllm.log")
        with open(log_path, "rb") as handle:
            log = handle.read()
        offsets_path = os.path.join(chain, "windows", "offsets.jsonl")
        with open(offsets_path, encoding="utf-8") as handle:
            marks = [json.loads(line) for line in handle if line.strip()]
        start = [mark for mark in marks if mark["name"] == "pass-a-start"][0]["vllm_bytes"]
        insert = request_line(T0, "text", 0).encode("utf-8")
        with open(log_path, "wb") as handle:
            handle.write(log[:start] + insert + log[start:])
        with open(offsets_path, "w", encoding="utf-8") as handle:
            for mark in marks:
                if mark["name"] != "pass-a-start":
                    mark["vllm_bytes"] += len(insert)
                handle.write(json.dumps(mark) + "\n")
        window = os.path.join(chain, "windows", "vllm-pass-a.log")
        with open(window, "rb") as handle:
            data = handle.read()
        with open(window, "wb") as handle:
            handle.write(insert + data)
    elif kind == "view-rows-0":
        trajectory = os.path.join(chain, "finals-b", "trajectories", "final-f1-news-lite")
        path = os.path.join(trajectory, "child-1-result.json")
        child = read_json(path)
        outputs = child["data"]["result"]["outputs"]["round_1"]
        for key in outputs:
            if key.startswith("export_"):
                item = json.loads(outputs[key][0])
                item["table"]["df"] = json.dumps({"id": {}, "title": {}})
                item["rows"] = 0
                outputs[key] = [json.dumps(item)]
                empty = item["table"]["df"]
        write_json(path, child)
        # The own step read that empty view.
        own_path = os.path.join(chain, "finals-b", "own-step", "final-f1-news-lite.json")
        own = read_json(own_path)
        own["source"].update(df_sha256=sha(empty), df_chars=len(empty), view_rows=0)
        write_json(own_path, own)
    elif kind == "engine-leaf-missing":
        trajectory = os.path.join(chain, "pass-b", "trajectories")
        for name in sorted(os.listdir(trajectory)):
            for child in sorted(os.listdir(os.path.join(trajectory, name))):
                path = os.path.join(trajectory, name, child)
                if not child.endswith("-result.json") or not child.startswith("child-"):
                    continue
                result = read_json(path)
                for outputs in result["data"]["result"]["outputs"].values():
                    for key in [key for key in outputs if key.startswith("leaf_llm_")]:
                        del outputs[key]
                        write_json(path, result)
                        return
    else:
        raise ValueError("unknown kind %r" % kind)
