#!/usr/bin/env python3
"""Trajectory table and pipeline checks for the chain releases
(RELEASE-SPEC-chain1; the reply counts and the request pairing are chain2's).

Reads the evidence directory chain-run.sh leaves (logs/chain) and nothing
else. Everything here is a count or a comparison of recorded values; no
scoring and no judgement of plan quality.

Per trajectory it decides exactly one outcome from three records that must
agree: the adapter's call records, Lumilake's parent and child job records
(row counts come from each child job's own result, which exists even when a
later round fails the parent), and, for model trajectories, the lines of the
vLLM request log.

    final                 the final step was emitted, ran and was observed
    row_cap_exceeded      a relation came back with more than 1000 rows
    execution_failure     Lumilake failed a round (zero rows, SQL error, timeout)
    lumilake_rejected     Lumilake refused the emitted subgraph
    planner_call_failed   Lumilake could not get an answer from the adapter
    model_clarify / model_reject / generation_failure / step_parse_failure /
    step_invalid / compile_refused / prompt_budget_exceeded /
    protocol_mismatch / step_budget_exhausted
                          the adapter answered STOP for that reason
    interrupted / not_started
                          the run script stopped before or during it
    unknown               the records do not fit any of the above

Model calls and vLLM request lines are paired one to one, in order: the
adapter serves one planner call at a time, so the k-th call that reached vLLM
wrote the k-th "Received request" line. Both stamps come from the node's
clock, cut to whole seconds; one second of slack is allowed. A line is taken
by a call when it is not older than the moment the adapter received that
planner call (received_at) and either lies within the recorded duration of
the model call after that moment, or comes before the next model call was
received (the time between received_at and the request is not recorded, so a
late line still belongs to this call as long as the next call cannot have
written it). A line in the next call's own window is left to that call. A
call whose reply or failure phase shows that vLLM took the request must have
its line; a call that was never sent must have none; an interrupted call, and
a call that ended on the whole-call deadline, may have one. A line without a
call is reported for the run, and so is a missing request log when model
calls were recorded.

Three counts over the model trajectories only (the scripted one is left out),
read from the reply text the adapter recorded (step.model.raw_text), whether
or not the reply was valid. A reply is one model call that returned a text.

    A step plan is recognised as a JSON object that carries at least one of
    the keys disposition, continuation and nodes.
    wrapped       the reply's top-level object is not a step plan, and an
                  object nested inside it is (the shallowest one, looking
                  through objects and lists up to four levels down); the
                  top-level key that leads to it is reported. A key written
                  twice does not make a reply unreadable for this count: the
                  last value is kept.
    chain scan    among the replies of a second or later step: the step plan
                  (taken out of its wrapper when wrapped) has a scan node
                  whose table, without double quotes and in lower case,
                  starts with "chain."
    final         model trajectories whose outcome is final
    Replies that are not a JSON object, or hold no step plan at all, are
    counted on their own and belong to neither of the first two.

--check-scripted exits 1 unless the scripted trajectory meets criteria 3 and 5
of the spec, and 4 when --reference holds, for every relation the trajectory
emitted, the Air's rows (<op id>.jsonl) and the statement they came from
(<op id>.sql), which must equal the statement the adapter compiled.

Usage: chain-summary.py <chain evidence dir> [--check-scripted [TRAJECTORY]]
                        [--reference <dir with <op_id>.jsonl>] [--json <out>]
Standard library only (Python 3.8+).
"""

import argparse
import datetime
import json
import os
import re
import sys

ROW_CAP = 1000
ADAPTER_REASONS = (
    "model_clarify", "model_reject", "generation_failure", "step_parse_failure",
    "step_invalid", "compile_refused", "prompt_budget_exceeded", "protocol_mismatch",
    "step_budget_exhausted",
)
# local-http phases after which the server has certainly taken the request.
ANSWERED_PHASES = ("body_read", "body_parse", "identity", "completion", "content_parse",
                   "result_validation")
# The whole-call deadline reports phase body_read wherever it fires, also
# before the request was sent.
DEADLINE_CODE = "DEADLINE_EXCEEDED"
MODEL_MODE = "local_http"
PAIR_SLACK = datetime.timedelta(seconds=1)
STEP_PLAN_KEYS = ("disposition", "continuation", "nodes")
WRAPPER_DEPTH = 4


def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def data_of(payload):
    """Lumilake answers {"ok":..., "data": {...}}; return the data mapping."""
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return {}


def frame_rows(table):
    """Rows of one archived leaf value in our FlowMesh fork's shape.

    A leaf value is {"df": <pandas to_json text>}: column -> {row index -> value}.
    """
    if not isinstance(table, dict) or not isinstance(table.get("df"), str):
        return None
    try:
        frame = json.loads(table["df"])
    except ValueError:
        return None
    if not isinstance(frame, dict):
        return None
    indexes = []
    for values in frame.values():
        if isinstance(values, dict):
            for index in values:
                if index not in indexes:
                    indexes.append(index)
    indexes.sort(key=lambda value: int(value) if str(value).lstrip("-").isdigit() else 0)
    return [
        {column: (values.get(index) if isinstance(values, dict) else None)
         for column, values in frame.items()}
        for index in indexes
    ]


def user_op_id(key):
    """Lumilake stores a leaf under retrieval_round_<n>_<op id>_<digits>."""
    match = re.match(r"^retrieval_round_\d+_(.+)_\d+$", key)
    return match.group(1) if match else key


def round_tables(parent_result):
    """[{op_id: rows}] per executed round, from the parent's round.results."""
    outputs = data_of(parent_result).get("result", {})
    outputs = outputs.get("outputs", {}) if isinstance(outputs, dict) else {}
    rounds = outputs.get("round", {}) if isinstance(outputs, dict) else {}
    results = rounds.get("results") if isinstance(rounds, dict) else None
    plans = rounds.get("plan") if isinstance(rounds, dict) else None
    tables = []
    for entry in results or []:
        per_op = {}
        if isinstance(entry, dict):
            for key, values in entry.items():
                op_id = user_op_id(key)
                rows = None
                if isinstance(values, list) and values:
                    rows = []
                    for value in values:
                        part = frame_rows(value)
                        if part is None:
                            rows = None
                            break
                        rows.extend(part)
                per_op[op_id] = rows
        tables.append(per_op)
    return plans if isinstance(plans, list) else None, tables


def child_tables(child_result):
    """{op_id: rows} of one child job's own result (its archived leaf items)."""
    outputs = data_of(child_result).get("result", {})
    outputs = outputs.get("outputs", {}) if isinstance(outputs, dict) else {}
    per_op = {}
    for graph_outputs in outputs.values() if isinstance(outputs, dict) else []:
        if not isinstance(graph_outputs, dict):
            continue
        for name, values in graph_outputs.items():
            if not name.startswith("leaf_"):
                continue
            rows = []
            for value in values if isinstance(values, list) else [None]:
                try:
                    item = json.loads(value) if isinstance(value, str) else value
                except ValueError:
                    item = None
                part = frame_rows(item.get("table")) if isinstance(item, dict) else None
                if part is None:
                    rows = None
                    break
                rows.extend(part)
            per_op[user_op_id(name[len("leaf_"):])] = rows
    return per_op


def count_or_none(value):
    """A recorded token count or duration; anything else counts as absent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not 0 <= value <= 1e12:  # also refuses NaN and infinity
        return None
    return value


def is_step_plan(value):
    return isinstance(value, dict) and any(key in value for key in STEP_PLAN_KEYS)


def reply_shape(raw_text):
    """(shape, outer key, step plan) of one reply text; see the module text."""
    try:
        value = json.loads(raw_text)
    except (TypeError, ValueError, RecursionError):
        return "unreadable", None, None
    if not isinstance(value, dict):
        return "unreadable", None, None
    if is_step_plan(value):
        return "plan", None, value
    # Breadth first, so the shallowest nested plan is the one reported.
    level = [(key, inner) for key, inner in value.items()]
    for _depth in range(WRAPPER_DEPTH):
        following = []
        for outer_key, inner in level:
            if is_step_plan(inner):
                return "wrapped", outer_key, inner
            if isinstance(inner, dict):
                following.extend((outer_key, deeper) for deeper in inner.values())
            elif isinstance(inner, list):
                following.extend((outer_key, deeper) for deeper in inner)
        level = following
    return "no_plan", None, None


def scans_chain_table(plan):
    """True when a node of the step plan is a scan of a chain.* table."""
    nodes = plan.get("nodes") if isinstance(plan, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict):
            continue
        params = node.get("params") if isinstance(node.get("params"), dict) else {}
        table = params.get("table")
        if "scan" in (node.get("op"), params.get("op")) and isinstance(table, str) \
                and table.replace('"', "").lower().startswith("chain."):
            return True
    return False


def adapter_view(directory):
    summary = load(os.path.join(directory, "trajectory.json"))
    calls = []
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            if re.match(r"^call-\d{3}\.json$", name):
                calls.append(load(os.path.join(directory, name)))
    return summary, [call for call in calls if isinstance(call, dict)]


def trajectory_view(root, spec, runner):
    trajectory_id = spec["id"]
    base = os.path.join(root, "trajectories", trajectory_id)
    summary, calls = adapter_view(os.path.join(root, "adapter", trajectory_id))
    parent = data_of(load(os.path.join(base, "parent-record.json")))
    parent_result = load(os.path.join(base, "parent-result.json"))
    plans, tables = round_tables(parent_result)
    children = []
    child_rows = []
    index = 1
    while os.path.exists(os.path.join(base, "child-%d-record.json" % index)):
        children.append(data_of(load(os.path.join(base, "child-%d-record.json" % index))))
        child_rows.append(child_tables(load(os.path.join(base, "child-%d-result.json" % index))))
        index += 1

    # A step is marked observed on the following call, so that flag is read
    # from the adapter's running summary, not from the step's own call file.
    observed = {entry.get("step_index"): entry
                for entry in (summary or {}).get("steps") or [] if isinstance(entry, dict)}
    steps = []
    for call in calls:
        step = call.get("step")
        if not isinstance(step, dict):
            continue
        model = step.get("model") or {}
        if not model and call.get("state") == "reply_requested":
            model = {"mode": "in_flight"}
        raw_text = model.get("raw_text")
        shape, outer_key, plan = (
            reply_shape(raw_text) if isinstance(raw_text, str) else (None, None, None))
        steps.append({
            "step_index": step.get("step_index"),
            "kind": step.get("kind"),
            "outcome": step.get("outcome"),
            "issue_codes": step.get("issue_codes") or [],
            "op_ids": step.get("op_ids") or [],
            "mode": model.get("mode"),
            "reply_ok": model.get("ok"),
            "error_code": model.get("error_code"),
            "phase": model.get("phase"),
            "prompt_tokens": count_or_none(model.get("prompt_tokens")),
            "completion_tokens": count_or_none(model.get("completion_tokens")),
            "latency_ms": count_or_none(model.get("latency_ms")),
            "finish_reason": model.get("finish_reason"),
            "prompt_bytes": step.get("prompt_bytes"),
            "received_at": call.get("received_at"),
            "reply_shape": shape,
            "outer_key": outer_key,
            "scans_chain_table": None if shape is None else scans_chain_table(plan),
            "observed": (observed.get(step.get("step_index")) or {}).get("observed"),
            "observed_rows": (observed.get(step.get("step_index")) or {}).get("observed_rows"),
        })
    emitted = [step for step in steps if step["outcome"] == "emitted"]
    adapter_reason = (summary or {}).get("adapter_stop_reason")
    parent_status = parent.get("status")
    parent_error = parent.get("error") or ""
    runner_state = (runner.get(trajectory_id) or {}).get("state")
    if runner_state == "running":
        runner_state = "interrupted"  # the run script never got to close it

    rows = {}
    for per_op in child_rows:
        for op_id, values in per_op.items():
            rows[op_id] = None if values is None else len(values)
    over_cap = sorted(op for op, count in rows.items() if count is not None and count > ROW_CAP)

    plan_kinds = [plan.get("next") for plan in plans or [] if isinstance(plan, dict)]
    problems = []
    if runner_state == "not_started":
        outcome = "not_started"
    elif runner_state == "interrupted":
        outcome = "interrupted"
    elif parent_status == "completed":
        if plan_kinds[-1:] != ["STOP"]:
            problems.append("parent completed without a final STOP plan")
        if over_cap:
            outcome = "row_cap_exceeded"
        elif adapter_reason == "final":
            outcome = "final"
        elif adapter_reason == "row_cap_exceeded":
            outcome = "row_cap_exceeded"
            problems.append("adapter saw more than the row cap but no stored relation exceeds it")
        elif adapter_reason in ADAPTER_REASONS:
            outcome = adapter_reason
        else:
            outcome = "unknown"
            problems.append("parent completed but the adapter has no stop reason")
    elif parent_status in ("failed", "cancelled"):
        if "invalid plan" in parent_error and "planner endpoint" in parent_error:
            outcome = "planner_call_failed"
        elif "invalid plan" in parent_error or "failed to build" in parent_error:
            outcome = "lumilake_rejected"
        elif "terminated with status" in parent_error or "exceeded" in parent_error \
                or "was cancelled" in parent_error or "produced no result" in parent_error:
            outcome = "execution_failure"
        else:
            outcome = "unknown"
            problems.append("parent %s with an unrecognised error" % parent_status)
    else:
        outcome = "unknown"
        problems.append("no terminal parent record (status %r)" % parent_status)

    # The three records must agree (criterion 8).
    if outcome not in ("not_started", "interrupted"):
        if summary is None:
            problems.append("no adapter record")
        elif summary.get("planner_calls") != len(calls):
            problems.append("adapter call files do not match its call count")
        if plans is not None and summary is not None:
            if parent_status == "completed" and len(plan_kinds) != len(calls):
                problems.append("Lumilake kept %d plans, the adapter answered %d calls"
                                % (len(plan_kinds), len(calls)))
            if plan_kinds.count("subgraph") > len(emitted):
                problems.append("Lumilake kept more subgraph plans than the adapter emitted")
        executed = len(children)
        if parent_status == "completed" and executed != len(emitted):
            problems.append("%d child jobs for %d emitted steps" % (executed, len(emitted)))
        if parent_status != "completed" and executed > len(emitted):
            problems.append("more child jobs than emitted steps")
        for child in children[:-1] if parent_status != "completed" else children:
            if child.get("status") != "completed":
                problems.append("child %s is %s" % (child.get("job_id"), child.get("status")))
        # Same jobs, same relations, same plans on both sides.
        listed = parent.get("child_job_ids")
        if isinstance(listed, list) and listed != [child.get("job_id") for child in children]:
            problems.append("child records do not match the parent's child_job_ids")
        for child in children:
            if child.get("parent_job_id") not in (None, parent.get("job_id")):
                problems.append("child %s names another parent" % child.get("job_id"))
        for position, child in enumerate(children):
            if child.get("status") != "completed" or position >= len(emitted):
                continue
            stored = child_rows[position]
            if sorted(stored) != sorted(emitted[position]["op_ids"]):
                problems.append("round %d stored %s, step %s emitted %s" % (
                    position + 1, sorted(stored), emitted[position]["step_index"],
                    sorted(emitted[position]["op_ids"])))
            if any(values is None for values in stored.values()):
                problems.append("round %d has an unreadable relation" % (position + 1))
        if plans is not None and parent_status == "completed":
            replies = [call.get("reply") for call in calls]
            for position, plan in enumerate(plans):
                reply = replies[position] if position < len(replies) else None
                if not isinstance(plan, dict) or not isinstance(reply, dict) \
                        or plan.get("next") != reply.get("next") \
                        or (plan.get("ops") or []) != (reply.get("ops") or []):
                    problems.append("plan %d kept by Lumilake is not the adapter's reply"
                                    % (position + 1))
            for position, per_op in enumerate(tables):
                stored = child_rows[position] if position < len(child_rows) else {}
                for op_id, values in per_op.items():
                    if (None if values is None else len(values)) != (
                            None if stored.get(op_id) is None else len(stored[op_id])):
                        problems.append("parent and child disagree on the rows of %s" % op_id)
    failed_child = None
    if outcome == "execution_failure" and children:
        last = children[-1]
        failed_child = {"status": last.get("status"),
                        "zero_rows": "require_non_empty_rows" in json.dumps(last)}

    return {
        "trajectory_id": trajectory_id,
        "case_id": spec.get("case_id"),
        "seed": spec.get("seed"),
        "mode": spec.get("mode"),
        "outcome": outcome,
        "adapter_stop_reason": adapter_reason,
        "adapter_stop_detail": (summary or {}).get("adapter_stop_detail"),
        "planner_calls": len(calls),
        "steps": steps,
        "parent_status": parent_status,
        "parent_error": parent_error[:300] or None,
        "plans": plan_kinds,
        "children": [child.get("status") for child in children],
        "failed_child": failed_child,
        "rows": rows,
        "over_cap": over_cap,
        "emitted_ops": [op for step in emitted for op in step["op_ids"]],
        "runner": runner.get(trajectory_id),
        "problems": problems,
    }


def close(left, right):
    """Equal to ten decimals, which is what the worker's pandas keeps."""
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    return abs(float(left) - float(right)) <= 1e-10


def epoch_ms(text):
    for pattern in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            moment = datetime.datetime.strptime(text, pattern)
        except ValueError:
            continue
        return int((moment - datetime.datetime(1970, 1, 1)).total_seconds() * 1000)
    return None


def same_value(reference, observed):
    """Criterion 4: text equal, numbers equal to 10 decimals, dates as epoch ms."""
    if reference is None or observed is None:
        return reference is None and observed is None
    if isinstance(reference, bool) or isinstance(observed, bool):
        return reference is observed
    if isinstance(reference, (int, float)) and isinstance(observed, (int, float)):
        return close(reference, observed)
    if isinstance(reference, str) and isinstance(observed, str):
        return reference == observed
    if isinstance(reference, str) and isinstance(observed, (int, float)):
        moment = epoch_ms(reference)
        if moment is not None:
            return moment == observed
        try:
            return close(float(reference), float(observed))
        except ValueError:
            return False
    return False


def compare_reference(reference_dir, view, root):
    """Compare every relation the trajectory emitted with the Air's rows.

    A relation counts only when the reference was made from the very statement
    the adapter compiled here, and when the round that ran it stored its rows.
    """
    trajectory_id = view["trajectory_id"]
    base = os.path.join(root, "trajectories", trajectory_id)
    observed = {}
    index = 1
    while os.path.exists(os.path.join(base, "child-%d-result.json" % index)):
        observed.update(child_tables(load(os.path.join(base, "child-%d-result.json" % index))))
        index += 1
    compiled = {}
    _summary, calls = adapter_view(os.path.join(root, "adapter", trajectory_id))
    for call in calls:
        for entry in (call.get("step") or {}).get("compiled") or []:
            compiled[entry.get("op_id")] = entry.get("sql")
    details = []
    ok = bool(view["emitted_ops"])
    for op_id in view["emitted_ops"]:
        try:
            with open(os.path.join(reference_dir, op_id + ".jsonl"), encoding="utf-8") as handle:
                reference = [json.loads(line) for line in handle if line.strip()]
            with open(os.path.join(reference_dir, op_id + ".sql"), encoding="utf-8") as handle:
                statement = handle.read()
        except (OSError, ValueError):
            details.append("%s: no reference" % op_id)
            ok = False
            continue
        if compiled.get(op_id) is None or statement.rstrip("\n") != compiled[op_id]:
            details.append("%s: the reference is for another statement" % op_id)
            ok = False
            continue
        rows = observed.get(op_id)
        if rows is None or len(rows) != len(reference):
            details.append("%s: %s rows, reference %d" % (
                op_id, "no stored" if rows is None else len(rows), len(reference)))
            ok = False
            continue
        mismatches = 0
        for got, want in zip(rows, reference):
            if list(got) != list(want):
                mismatches += 1
                continue
            for column in want:
                if not same_value(want[column], got[column]):
                    mismatches += 1
        details.append("%s: %d rows, %d value mismatches" % (op_id, len(rows), mismatches))
        ok = ok and mismatches == 0
    return ok, "; ".join(details) or "no relation emitted"


def check_scripted(root, view, reference_dir):
    checks = []

    def add(name, ok, detail):
        checks.append({"criterion": name, "ok": bool(ok), "detail": detail})

    add("3 parent and two children completed; plans subgraph, subgraph, STOP",
        view["parent_status"] == "completed" and view["children"] == ["completed"] * 2
        and view["plans"] == ["subgraph", "subgraph", "STOP"] and view["outcome"] == "final",
        "parent %s, children %s, plans %s, outcome %s"
        % (view["parent_status"], view["children"], view["plans"], view["outcome"]))
    if reference_dir:
        ok, detail = compare_reference(reference_dir, view, root)
        add("4 rows equal the Air's rows for the same SQL", ok, detail)
    directory = os.path.join(root, "adapter", view["trajectory_id"])
    call_1 = load(os.path.join(directory, "call-001.json")) or {}
    call_2 = load(os.path.join(directory, "call-002.json")) or {}
    step_1 = call_1.get("step") or {}
    step_2 = call_2.get("step") or {}
    first_sql = [entry.get("sql", "") for entry in step_1.get("compiled") or []]
    second_sql = [entry.get("sql", "") for entry in step_2.get("compiled") or []]
    # The step-1 relation is recomputed inside a step-2 statement: every CTE
    # body of the step-1 statement appears in it.
    bodies = []
    for sql in first_sql:
        head = sql.rsplit("\nSELECT ", 1)[0]
        bodies.extend(part.split(" AS (", 1)[1].rstrip(",")
                      for part in head.split("\n") if " AS (" in part)
    carried = bool(bodies) and any(all(body in sql for body in bodies) for sql in second_sql)
    observation = call_2.get("observation") or ""
    rows_1 = [count for op, count in view["rows"].items() if op in (step_1.get("op_ids") or [])]
    add("5 round 2 recomputes the step-1 relation; request 2 carries round 1's observation",
        carried and observation.startswith("rows=") and call_1.get("observation") is None
        and bool(rows_1) and ("rows=%d" % rows_1[0]) in observation,
        "step-1 CTEs in a round-2 statement: %s; request 2 observation starts %r"
        % (carried, observation[:60]))
    add("8 the three records agree", not view["problems"], "; ".join(view["problems"]) or "ok")
    return checks


def reply_counts(views):
    """The three counts of RELEASE-SPEC-chain2, over model trajectories only."""
    model = [view for view in views if view["mode"] == "model"]
    calls = [step for view in model for step in view["steps"]
             if step["mode"] in (MODEL_MODE, "in_flight")]
    replies = [step for step in calls if step["reply_shape"] is not None]
    later = [step for step in replies if isinstance(step["step_index"], int)
             and step["step_index"] >= 2]
    keys = {}
    for step in replies:
        if step["reply_shape"] == "wrapped":
            keys[step["outer_key"]] = keys.get(step["outer_key"], 0) + 1
    return {
        "model_trajectories": len(model),
        "model_final": sum(1 for view in model if view["outcome"] == "final"),
        "model_calls": len(calls),
        "model_replies": len(replies),
        "wrapped": sum(keys.values()),
        "wrapped_keys": keys,
        "unreadable": sum(1 for step in replies if step["reply_shape"] == "unreadable"),
        "no_plan": sum(1 for step in replies if step["reply_shape"] == "no_plan"),
        "later_step_replies": len(later),
        "later_step_chain_scan": sum(1 for step in later if step["scans_chain_table"]),
    }


def call_moment(text):
    """The adapter's received_at (YYYY-MM-DDTHH:MM:SS+zzzz) as node-local time."""
    try:
        return datetime.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None


def line_moment(stamp, year):
    """A vLLM log stamp (MM-DD HH:MM:SS, node-local, no year) in that year."""
    try:
        return datetime.datetime.strptime("%d-%s" % (year, stamp), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def pair_vllm_requests(views, stamps):
    """Pair model calls with request-log lines in order; see the module text.

    Marks each paired step with the line's stamp, adds a problem to the
    trajectory of a call that must have a line and has none, and returns the
    run's totals with the stamps of the lines no call accounts for.
    """
    calls = []
    for view in views:
        if view["mode"] != "model":
            continue
        view["vllm_requests"] = {"calls": 0, "paired": 0}
        for step in view["steps"]:
            if step["mode"] == "in_flight":
                need = "possible"
            elif step["mode"] != MODEL_MODE or step["phase"] == "pre_send":
                continue  # nothing was sent
            elif step["reply_ok"] or (step["phase"] in ANSWERED_PHASES
                                      and step["error_code"] != DEADLINE_CODE):
                need = "sure"
            else:
                need = "possible"
            calls.append((view, step, need, call_moment(step["received_at"])))
    position = 0
    unpaired = []
    missing = 0
    for index, (view, step, need, start) in enumerate(calls):
        counts = view["vllm_requests"]
        counts["calls"] += 1
        paired = False
        if start is not None:
            low = start - PAIR_SLACK
            following = [later for _v, _s, _n, later in calls[index + 1:] if later is not None]
            while position < len(stamps):
                moment = line_moment(stamps[position], start.year)
                if moment is not None and moment >= low:
                    break
                unpaired.append(stamps[position])  # unreadable, or older than this call
                position += 1
            if position < len(stamps):
                moment = line_moment(stamps[position], start.year)
                within_call = step["latency_ms"] is not None and moment <= (
                    start + datetime.timedelta(milliseconds=step["latency_ms"]) + PAIR_SLACK)
                before_next = not following or moment < following[0] - PAIR_SLACK
                if within_call or before_next:
                    step["vllm_request_at"] = stamps[position]
                    counts["paired"] += 1
                    position += 1
                    paired = True
        if not paired and need == "sure":
            missing += 1
            view["problems"].append(
                "no vLLM request line for the model call of step %s (received %s)"
                % (step["step_index"], step["received_at"]))
    unpaired.extend(stamps[position:])
    return {
        "request_lines": len(stamps),
        "paired": len(stamps) - len(unpaired),
        "unpaired_lines": unpaired,
        "model_calls": len(calls),
        "calls_missing_a_line": missing,
    }


def render(views, extra):
    lines = []
    for view in views:
        steps = []
        for step in view["steps"]:
            label = "%s:%s" % (step["kind"] or "?", step["outcome"] or "?")
            if step["issue_codes"]:
                label += "[%s]" % ",".join(step["issue_codes"][:4])
            elif step["error_code"]:
                label += "[%s]" % step["error_code"]
            steps.append(label)
        rows = ",".join("%s=%s" % (op, count) for op, count in sorted(view["rows"].items()))
        prompt = sum(step["prompt_tokens"] or 0 for step in view["steps"])
        completion = sum(step["completion_tokens"] or 0 for step in view["steps"])
        seconds = sum(step["latency_ms"] or 0 for step in view["steps"]) / 1000.0
        lines.append("%-12s %-28s seed %s  %-20s steps %s  rows %s  tokens %d+%d  model %.1fs%s" % (
            view["trajectory_id"], view["case_id"], view["seed"], view["outcome"],
            " | ".join(steps) or "-", rows or "-", prompt, completion, seconds,
            ("  PROBLEMS: " + "; ".join(view["problems"])) if view["problems"] else ""))
    for key, value in extra.items():
        lines.append("%s: %s" % (key, value))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", help="chain evidence directory (logs/chain)")
    parser.add_argument("--check-scripted", nargs="?", const="scripted", default=None,
                        metavar="TRAJECTORY",
                        help="check criteria 3-5 on this trajectory (default: scripted)")
    parser.add_argument("--reference", help="directory with <op_id>.jsonl reference rows")
    parser.add_argument("--json", help="write the full summary here")
    args = parser.parse_args()

    plan = load(os.path.join(args.root, "run-plan.json")) or {}
    specs = plan.get("trajectories") or []
    runner = load(os.path.join(args.root, "run-state.json")) or {}
    views = [trajectory_view(args.root, spec, runner) for spec in specs]

    extra = {}
    vllm_log = os.path.join(args.root, "vllm", "vllm.log")
    stamps = []
    log_present = os.path.exists(vllm_log)
    if log_present:
        # One "Received request" line per request, stamped "MM-DD HH:MM:SS" by
        # the node's clock, which also stamps the adapter's received_at.
        with open(vllm_log, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "Received request" in line:
                    match = re.search(r"(\d\d-\d\d \d\d:\d\d:\d\d)", line)
                    stamps.append(match.group(1) if match else "")
    # Without a log every call that must have a line is reported as lacking it.
    pairing = pair_vllm_requests(views, stamps)
    pairing["log_present"] = log_present
    if log_present or pairing["model_calls"]:
        clean = not pairing["unpaired_lines"] and not pairing["calls_missing_a_line"] \
            and (log_present or not pairing["model_calls"])
        extra["vllm request lines / paired with an adapter call"] = "%d / %d%s%s" % (
            pairing["request_lines"], pairing["paired"],
            "" if log_present else "  (no vllm.log)",
            "" if clean
            else "  MISMATCH (lines without a call: %s; calls without a line: %d)" % (
                ", ".join(stamp or "?" for stamp in pairing["unpaired_lines"]) or "none",
                pairing["calls_missing_a_line"]))
    counts = reply_counts(views)
    if counts["model_trajectories"]:
        extra["replies wrapped in an outer key"] = "%d of %d%s" % (
            counts["wrapped"], counts["model_replies"],
            "" if not counts["wrapped_keys"] else " (%s)" % ", ".join(
                "%s x%d" % item for item in sorted(counts["wrapped_keys"].items())))
        extra["later-step replies that scan a chain table"] = "%d of %d" % (
            counts["later_step_chain_scan"], counts["later_step_replies"])
        extra["model trajectories that reached final"] = "%d of %d" % (
            counts["model_final"], counts["model_trajectories"])
        extra["replies that are not a JSON object / carry no step plan"] = "%d / %d of %d" % (
            counts["unreadable"], counts["no_plan"], counts["model_replies"])
        extra["model calls without a reply text"] = "%d of %d" % (
            counts["model_calls"] - counts["model_replies"], counts["model_calls"])
    summary = {"trajectories": views, "extra": extra, "counts": counts,
               "vllm_pairing": pairing}

    status = 0
    if args.check_scripted:
        scripted = [view for view in views if view["trajectory_id"] == args.check_scripted]
        if len(scripted) != 1:
            print("FAIL: no trajectory %r in the run plan" % args.check_scripted)
            status = 1
        else:
            checks = check_scripted(args.root, scripted[0], args.reference)
            summary["scripted_checks"] = checks
            for check in checks:
                print("criterion %s: %s (%s)" % (
                    check["criterion"], "PASS" if check["ok"] else "FAIL", check["detail"]))
            if not all(check["ok"] for check in checks):
                status = 1
    print(render(views, extra))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2, sort_keys=True)
            handle.write("\n")
    if args.check_scripted:
        print("CHAIN_SCRIPTED_OK" if status == 0 else "CHAIN_SCRIPTED_FAILED")
    return status


if __name__ == "__main__":
    sys.exit(main())
