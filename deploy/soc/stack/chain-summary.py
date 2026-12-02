#!/usr/bin/env python3
"""Trajectory table and pipeline checks for the chain releases
(RELEASE-SPEC-chain1; the reply counts and the request pairing are chain2's;
the attempts, the rewrite table and the rewrite counts are chain3's; the
counts for three and four rewrites are chain5's).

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

A step is answered by one or more attempts, one model call each: the first
reply and up to max_rewrites rewrites, two in chain3 and chain4, four since
chain5, so at most five attempts. They are read from step.attempts; a
record written before chain3 has no such list, and its step is one attempt
described by the step's own keys, started when the planner call was received.
An entry of the list that is not an object still counts as an attempt and is
reported, and so is a list whose length differs from the step's count in
trajectory.json. What an attempt ended as is its own outcome where the record
has one, else its verdict, or for the last attempt the step's outcome.

Model calls (attempts) and vLLM request lines are paired one to one, in
order: the adapter serves one planner call at a time and makes its attempts
one after another, so the k-th model call that reached vLLM wrote the k-th
"Received request" line. Both stamps come from the node's clock, cut to whole
seconds; one second of slack is allowed. A line is taken by a call when it is
not older than the moment the call was started (requested_at; received_at for
a record without attempts) and either lies within the recorded duration of
the model call after that moment, or comes before the next model call was
started (the time between that moment and the request is not recorded, so a
late line still belongs to this call as long as the next call cannot have
written it). A line in the next call's own window is left to that call. A
call whose reply or failure phase shows that vLLM took the request must have
its line; a call that was never sent must have none; an interrupted call, and
a call that ended on the whole-call deadline, may have one, and takes a line
only when it comes before the next call was started. A line without a
call is reported for the run, and so is a missing request log when model
calls were recorded.

An attempt that records its seed (chain4 on) must record the trajectory's seed
for a first reply and trajectory.json's rewrite_seed (else the trajectory's)
for a rewrite, and its paired line must show that seed, or criterion 8 fails,
since a seed that never reached vLLM would be misread as "another seed does
not help". A line shows a seed only in a complete field, its digits followed
by a comma or by the bracket that closes SamplingParams(...), so that a cut
line cannot pass for another seed. A seed key whose value is not an integer is
reported too; an attempt without the key (before chain4) is not checked. The
message for a line with another seed gives the line's stamp, since the line
was paired by time and a reader must be able to check that by hand.

Trajectories that did not run (not_started, interrupted) are listed by name
and left out of every count below and of the rewrite counts.

Three counts over the model trajectories only (the scripted one is left out),
read from the reply text the adapter recorded for the first attempt of each
step, so that they stay comparable with the runs before rewrites, whether or
not the reply was valid. A reply is one model call that returned a text.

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

After everything above (and after the scripted check's verdict) come the
rewrite table and counts of RELEASE-SPEC-chain3, over the model trajectories
that ran: one line per attempt; how many trajectories reach final with at
most 0, 1 and 2 rewrites, and, only when the run's own limit is above 2
(chain5 on), with at most 3 and 4 on a line of their own, so that the output
on older records stays as it was; all cut from this run's own records (a
trajectory reaches final under limit L when it did here and every step has an accepted
attempt among its first L+1; a step without one counts under no limit, and an
attempt derived from a record before chain3 is accepted when its step was
emitted; a limit above the run's own max_rewrites is n/a); and the fate of
every rewrite, the first that fits of
    identical       its reply text equals the text of the attempt before it
    repeat          its step stopped with rewrite_stop "repeat" on it: its reply
                    text equals that of an earlier attempt, not the one before
                    it (chain7); this class is counted and printed only when a
                    rewrite of the run falls in it, so that the output on older
                    records stays as it was
    passed          it was accepted and the step was emitted
    refused again, same first code / other first code
                    it was refused for one of the reasons that is sent back,
                    and its first reason code equals / differs from the one
                    of the attempt before it
    other           anything else, listed by what it ended as

--check-scripted exits 1 unless the scripted trajectory meets criteria 3 and 5
of the spec, and 4 when --reference holds, for every relation the trajectory
emitted, the Air's rows (<op id>.jsonl) and the statement they came from
(<op id>.sql), which must equal the statement the adapter compiled.

Release chain8 (its DESIGN.md, A.3). Nothing below changes the output on
records without a text node:
- --vllm-log PATH reads that request log (an absolute path; a relative one
  exits 2) instead of <root>/vllm/vllm.log; --vllm-pairing not-decidable
  pairs nothing and records that the pass's window could not be cut.
- A "Received request" line is a planner line (complete fields max_tokens=8192
  or 16384 and json_object=True), a text line (max_tokens=1024, no json_object=True) or
  unclassified. Only planner lines are paired. The other two counts are kept
  in vllm_pairing when --vllm-log is given, when one of them is not zero or
  when a trajectory has a text node, and printed on one line when one is not
  zero.
- A final step may carry step.text_node: its prompt view (s<k>_v1, a second
  leaf in mode view, an export in mode engine) and its text op (s<k>_t1, a
  leaf {"output": text} in mode engine) are kept apart from the relations, so
  rows, over_cap and emitted_ops hold the step's roots only, as before. The
  leaf check expects those extra leaves; the trajectory gets a key text_node.

Usage: chain-summary.py <chain evidence dir> [--check-scripted [TRAJECTORY]]
                        [--reference <dir with <op_id>.jsonl>] [--json <out>]
                        [--vllm-log <absolute path>] [--vllm-pairing not-decidable]
Standard library only (Python 3.8+).
"""

import argparse
import datetime
import hashlib
import json
import math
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
NOT_RUN = ("not_started", "interrupted")
# A first reply and at most four rewrites (RELEASE-SPEC-chain5; two before);
# a step may have no more attempts than its run's own max_rewrites allows.
MAX_ATTEMPTS = 5
REWRITE_LIMITS = (0, 1, 2)
# Counted and printed only for a run whose limit is above 2, so that the
# output on the records of chain1 to chain4 does not change.
FURTHER_REWRITE_LIMITS = (3, 4)
FATES = ("identical", "passed", "refused_same_first_code", "refused_other_first_code", "other")
# Chain7: the adapter stops a step whose reply repeats an earlier, not adjacent,
# one (rewrite_stop "repeat"). Counted and printed only when there is one.
REPEAT_FATE = "repeat"
FATE_TEXT = {
    "identical": "identical",
    REPEAT_FATE: "repeat",
    "passed": "passed",
    "refused_same_first_code": "refused again, same first code",
    "refused_other_first_code": "refused again, other first code",
    "other": "other",
}
# chain8: the planner asks with 8192 tokens and JSON output, the text node
# with 1024 tokens and free text.  chain12's thinking profile asks for 16384.
PLANNER_MAX_TOKENS = (8192, 16384)
TEXT_MAX_TOKENS = 1024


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
    """Lumilake stores a leaf under retrieval_round_<n>_<op id>_<digits>, and a
    text op's output (chain8) under llm_round_<n>_<op id>_<digits>."""
    match = re.match(r"^retrieval_round_\d+_(.+)_\d+$", key) \
        or re.match(r"^llm_round_\d+_(.+)_\d+$", key)
    return match.group(1) if match else key


def round_parts(parent_result, view_ids=()):
    """(plans, tables, texts, views) from the parent's round.results.

    tables: [{op_id: rows}] per executed round, the relations only. texts:
    [{op_id: [text] or None}] per round, the llm_round_ keys (chain8; None
    when a value is not a string). views: [{op_id: rows}] per round, the
    retrieval keys whose op id is a step's prompt view (chain8).
    """
    outputs = data_of(parent_result).get("result", {})
    outputs = outputs.get("outputs", {}) if isinstance(outputs, dict) else {}
    rounds = outputs.get("round", {}) if isinstance(outputs, dict) else {}
    results = rounds.get("results") if isinstance(rounds, dict) else None
    plans = rounds.get("plan") if isinstance(rounds, dict) else None
    tables, texts, views = [], [], []
    for entry in results or []:
        per_op, per_text, per_view = {}, {}, {}
        if isinstance(entry, dict):
            for key, values in entry.items():
                op_id = user_op_id(key)
                if key.startswith("llm_round_"):
                    per_text[op_id] = (
                        list(values) if isinstance(values, list)
                        and all(isinstance(value, str) for value in values) else None)
                    continue
                rows = None
                if isinstance(values, list) and values:
                    rows = []
                    for value in values:
                        part = frame_rows(value)
                        if part is None:
                            rows = None
                            break
                        rows.extend(part)
                (per_view if op_id in view_ids else per_op)[op_id] = rows
        tables.append(per_op)
        texts.append(per_text)
        views.append(per_view)
    return plans if isinstance(plans, list) else None, tables, texts, views


def round_tables(parent_result):
    """[{op_id: rows}] per executed round, from the parent's round.results."""
    plans, tables, _texts, _views = round_parts(parent_result)
    return plans, tables


def leaf_item(value):
    """One archived leaf value as an object; None when it cannot be read."""
    try:
        item = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def child_parts(child_result, view_ids=()):
    """The outputs of one child job's own result, sorted by what they hold.

    tables  {op_id: rows} of the relations (leaf_retrieval_ keys), as before;
    views   {op_id: rows} of the leaf_retrieval_ keys whose op id is a prompt
            view (chain8, mode view);
    exports {op_id: rows} of the export_retrieval_ keys (chain8, mode engine);
    texts   {op_id: [text] or None} of the leaf_llm_ keys, each item
            {"output": text} (chain8, mode engine);
    dfs     {op_id: [table.df string]} of the views and the exports.
    Rows are None when an item cannot be read.
    """
    outputs = data_of(child_result).get("result", {})
    outputs = outputs.get("outputs", {}) if isinstance(outputs, dict) else {}
    parts = {"tables": {}, "views": {}, "exports": {}, "texts": {}, "dfs": {}}
    for graph_outputs in outputs.values() if isinstance(outputs, dict) else []:
        if not isinstance(graph_outputs, dict):
            continue
        for name, values in graph_outputs.items():
            if name.startswith("leaf_llm_"):
                texts = []
                for value in values if isinstance(values, list) and values else [None]:
                    item = leaf_item(value)
                    if item is None or not isinstance(item.get("output"), str):
                        texts = None
                        break
                    texts.append(item["output"])
                parts["texts"][user_op_id(name[len("leaf_"):])] = texts
                continue
            if name.startswith("leaf_"):
                op_id = user_op_id(name[len("leaf_"):])
                kind = "views" if op_id in view_ids else "tables"
            elif name.startswith("export_"):
                op_id = user_op_id(name[len("export_"):])
                kind = "exports"
            else:
                continue
            rows = []
            dfs = []
            for value in values if isinstance(values, list) else [None]:
                item = leaf_item(value)
                table = item.get("table") if item is not None else None
                part = frame_rows(table)
                if part is None:
                    rows = None
                    break
                rows.extend(part)
                dfs.append(table["df"])
            parts[kind][op_id] = rows
            if kind != "tables":
                parts["dfs"][op_id] = dfs if rows is not None else None
    return parts


def child_tables(child_result):
    """{op_id: rows} of one child job's own result (its archived leaf items)."""
    return child_parts(child_result)["tables"]


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def whole_number(value):
    """A recorded count such as max_rewrites; anything else counts as 0."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def attempt_view(entry, number, in_flight, requested_at, derived):
    """One model call of a step, from an attempt entry or (derived) the step."""
    model = entry.get("model") if isinstance(entry.get("model"), dict) else {}
    if not model and in_flight:
        model = {"mode": "in_flight"}
    raw_text = model.get("raw_text")
    shape, outer_key, plan = (
        reply_shape(raw_text) if isinstance(raw_text, str) else (None, None, None))
    issue_codes = entry.get("issue_codes")
    return {
        "attempt": number,
        "derived_from_step": derived,
        # Recorded since chain4; a step record never carries one.
        "seed": None if derived else entry.get("seed"),
        "vllm_request_seed": None,
        "requested_at": requested_at,
        "mode": model.get("mode"),
        "reply_ok": model.get("ok"),
        "error_code": model.get("error_code"),
        "phase": model.get("phase"),
        "prompt_tokens": count_or_none(model.get("prompt_tokens")),
        "completion_tokens": count_or_none(model.get("completion_tokens")),
        "latency_ms": count_or_none(model.get("latency_ms")),
        "finish_reason": model.get("finish_reason"),
        "prompt_bytes": entry.get("prompt_bytes"),
        "kind": entry.get("kind"),
        "issue_codes": issue_codes if isinstance(issue_codes, list) else [],
        "verdict": None if derived else entry.get("verdict"),
        "refusal_code": None if derived else entry.get("refusal_code"),
        "rewrite_request": None if derived else entry.get("rewrite_request"),
        "reply_shape": shape,
        "outer_key": outer_key,
        "scans_chain_table": None if shape is None else scans_chain_table(plan),
    }, raw_text, model


def rewrite_fate(attempt, text, before, before_text, step_outcome):
    """(fate, what an "other" rewrite ended as); see the module text."""
    if isinstance(text, str) and isinstance(before_text, str) and text == before_text:
        return "identical", None
    # Read from the record, never from the texts: records before chain7 hold
    # such repeats under other fates, and their summaries must not change.
    if attempt.get("rewrite_stop") == "repeat":
        return REPEAT_FATE, None
    if attempt["verdict"] == "accepted" and step_outcome == "emitted":
        return "passed", None
    code = attempt["refusal_code"]
    if isinstance(code, str) and code:
        if code == before["refusal_code"]:
            return "refused_same_first_code", None
        return "refused_other_first_code", None
    if attempt["mode"] == "in_flight":
        return "other", "in_flight"
    if not (isinstance(text, str) and text):
        return "other", "no usable reply text"
    return "other", str(attempt["ends_as"] or "?")


def is_seed(value):
    """A seed as the adapter records it: an integer, not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def step_attempts(call, step, max_rewrites, scripted, seed=None, rewrite_seed=None,
                  thinking=False):
    """(attempt entries, problems) of one step; problems only for recorded attempts.

    ``seed`` is the trajectory's, ``rewrite_seed`` the one trajectory.json names.
    """
    in_flight = call.get("state") == "reply_requested"
    problems = []
    # The attempt records that may carry their own outcome (written since the
    # review of chain3); a step derived from a record before chain3 has none.
    entries = [{}]
    if "attempts" not in step:
        # Before chain3: the step is its one attempt, started on receipt.
        attempt, text, _model = attempt_view(step, 1, in_flight, call.get("received_at"), True)
        attempts, texts = [attempt], [text]
    else:
        index = step.get("step_index")
        recorded = step.get("attempts")
        recorded = recorded if isinstance(recorded, list) else []
        attempts, texts, models, entries = [], [], [], []
        for number, entry in enumerate(recorded, start=1):
            if not isinstance(entry, dict):
                # Kept, so that the count stays the record's own.
                problems.append("step %s: attempt %s is not a record" % (index, number))
                entry = {}
            attempt, text, model = attempt_view(
                entry, number, in_flight, entry.get("requested_at"), False)
            attempts.append(attempt)
            texts.append(text)
            models.append(entry.get("model"))
            entries.append(entry)
            if "outcome" in entry:
                # What an attempt ended as must follow from the validator's word.
                verdict, ended = entry.get("verdict"), entry["outcome"]
                if not (ended in ("emitted", "compile_refused") if verdict == "accepted"
                        else ended == verdict):
                    problems.append("step %s: attempt %s ended %s after the verdict %s"
                                    % (index, number, ended, verdict))
        # Criterion 8: 0 to max_rewrites + 1 attempts (at most 5), the outcome
        # follows the last.
        outcome = step.get("outcome")
        allowed = min(MAX_ATTEMPTS, max_rewrites + 1)
        if len(attempts) > allowed:
            problems.append("step %s has %s attempts, more than %s"
                            % (index, len(attempts), allowed))
        if not attempts and outcome != "prompt_budget_exceeded":
            problems.append("step %s has no attempt but ended %s" % (index, outcome))
        if scripted and len(attempts) != 1:
            problems.append("scripted step %s has %s attempts, not one" % (index, len(attempts)))
        if attempts:
            if "outcome" in entries[-1]:
                last = entries[-1]["outcome"]
                follows = outcome == last
            else:
                last = attempts[-1]["verdict"]
                follows = (outcome in ("emitted", "compile_refused") if last == "accepted"
                           else outcome == last)
            if not follows and not in_flight:
                problems.append("step %s ended %s, its last attempt %s" % (index, outcome, last))
            if step.get("model") != models[-1]:
                problems.append("step %s: its model record is not its last attempt's" % (index,))
            # A first entry that is not a record is reported above already.
            if isinstance(recorded[0], dict) \
                    and recorded[0].get("prompt_sha256") != step.get("prompt_sha256"):
                problems.append("step %s: the first attempt's prompt is not the step's" % (index,))
        # chain4: the first reply is asked with the trajectory's seed, a rewrite
        # with the run's rewrite seed, or with the trajectory's when there is none.
        later_seed = rewrite_seed if is_seed(rewrite_seed) else seed
        for position, attempt in enumerate(attempts):
            expected = seed if position == 0 else later_seed
            # A seed that is there but not an integer cannot be checked against
            # vLLM, so it is reported rather than read as "no seed recorded".
            if "seed" in entries[position] and not is_seed(attempt["seed"]):
                problems.append("step %s: attempt %s records a seed that is not an integer: %r"
                                % (index, attempt["attempt"], attempt["seed"]))
            if is_seed(attempt["seed"]) and attempt["seed"] != expected:
                problems.append("step %s: attempt %s records seed %s, expected %s"
                                % (index, attempt["attempt"], attempt["seed"], expected))
    outcome = step.get("outcome")
    for position, attempt in enumerate(attempts):
        last = position == len(attempts) - 1
        if "outcome" in entries[position]:
            attempt["ends_as"] = entries[position]["outcome"]
        elif last:
            attempt["ends_as"] = outcome if outcome is not None else (
                "in_flight" if attempt["mode"] == "in_flight" else None)
        else:
            attempt["ends_as"] = attempt["verdict"]
        attempt["rewrite_stop"] = step.get("rewrite_stop") if last else None
        if position == 0:
            continue
        first, before = attempts[0], attempts[position - 1]
        attempt["fate"], attempt["other_as"] = rewrite_fate(
            attempt, texts[position], before, texts[position - 1], outcome)
        attempt["prompt_token_delta"] = (
            None if attempt["prompt_tokens"] is None or first["prompt_tokens"] is None
            else attempt["prompt_tokens"] - first["prompt_tokens"])
        if thinking:
            # chain12: the rewrite estimate counts only the text sent back; the
            # recorded completion_tokens also hold the reasoning.
            before_text = texts[position - 1]
            if isinstance(before_text, str):
                try:
                    attempt["replaced_completion_tokens"] = math.ceil(
                        len(before_text.encode("utf-8")) / 3)
                except UnicodeError:
                    attempt["replaced_completion_tokens"] = None
            else:
                attempt["replaced_completion_tokens"] = None
        else:
            attempt["replaced_completion_tokens"] = before["completion_tokens"]
    return attempts, problems


def rewrites_needed(steps):
    """The most rewrites any step needed for its first accepted reply; None
    when a step has no accepted attempt, so that no limit is derivable."""
    needed = 0
    for step in steps:
        # A record before chain3 has no verdict; its one attempt was accepted
        # when the step was emitted.
        accepted = [position for position, attempt in enumerate(step["attempts"])
                    if (step["outcome"] == "emitted" if attempt["derived_from_step"]
                        else attempt["verdict"] == "accepted")]
        if not accepted:
            return None
        needed = max(needed, accepted[0])
    return needed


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
    # chain8: the text node of a final step, by step index.
    text_nodes = {}
    for call in calls:
        step = call.get("step")
        if isinstance(step, dict) and isinstance(step.get("text_node"), dict):
            text_nodes[step.get("step_index")] = step["text_node"]
    view_ids = set(node.get("view_op_id") for node in text_nodes.values()
                   if isinstance(node.get("view_op_id"), str))
    parent = data_of(load(os.path.join(base, "parent-record.json")))
    parent_result = load(os.path.join(base, "parent-result.json"))
    plans, tables, parent_texts, _parent_views = round_parts(parent_result, view_ids)
    children = []
    child_rows = []
    child_extra = []
    index = 1
    while os.path.exists(os.path.join(base, "child-%d-record.json" % index)):
        children.append(data_of(load(os.path.join(base, "child-%d-record.json" % index))))
        parts = child_parts(load(os.path.join(base, "child-%d-result.json" % index)), view_ids)
        child_rows.append(parts["tables"])
        child_extra.append(parts)
        index += 1

    # A step is marked observed on the following call, so that flag is read
    # from the adapter's running summary, not from the step's own call file.
    observed = {entry.get("step_index"): entry
                for entry in (summary or {}).get("steps") or [] if isinstance(entry, dict)}
    # Absent before chain3, when no step was rewritten.
    max_rewrites = None if summary is None else whole_number(summary.get("max_rewrites", 0))
    # Absent before chain4; None there when rewrites keep the trajectory's seed.
    rewrite_seed = (summary or {}).get("rewrite_seed")
    thinking = (summary or {}).get("thinking") is True
    steps = []
    record_problems = []
    for call in calls:
        step = call.get("step")
        if not isinstance(step, dict):
            continue
        attempts, found = step_attempts(call, step, max_rewrites or 0,
                                        spec.get("mode") == "scripted",
                                        spec.get("seed"), rewrite_seed,
                                        thinking=thinking)
        record_problems.extend(found)
        # trajectory.json counts each step's attempts from chain3 on.
        listed = (observed.get(step.get("step_index")) or {}).get("attempts")
        # Only for an answered call: while one is under way the two files are
        # written one after the other and may differ by the attempt just begun.
        if "attempts" in step and isinstance(listed, int) and not isinstance(listed, bool) \
                and call.get("state") == "answered" and listed != len(attempts):
            record_problems.append("step %s has %s attempts, trajectory.json says %s"
                                   % (step.get("step_index"), len(attempts), listed))
        model = step.get("model") if isinstance(step.get("model"), dict) else {}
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
            "rewrite_stop": step.get("rewrite_stop"),
            "attempts": attempts,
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
            extra = child_extra[position]
            # chain8: an emitted text node adds its view leaf (mode view) or its
            # text leaf with the view among the exports (mode engine).
            leaves = sorted(list(stored) + list(extra["views"]) + list(extra["texts"]))
            expected = list(emitted[position]["op_ids"])
            node = text_nodes.get(emitted[position]["step_index"])
            if isinstance(node, dict) and node.get("status") == "emitted":
                if node.get("mode") == "view":
                    expected.append(node.get("view_op_id"))
                elif node.get("mode") == "engine":
                    expected.append(node.get("text_op_id"))
                    if node.get("view_op_id") not in extra["exports"]:
                        problems.append("round %d does not export the view %s" % (
                            position + 1, node.get("view_op_id")))
            if leaves != sorted(str(op) for op in expected):
                problems.append("round %d stored %s, step %s emitted %s" % (
                    position + 1, leaves, emitted[position]["step_index"],
                    sorted(str(op) for op in expected)))
            if any(values is None for values in stored.values()):
                problems.append("round %d has an unreadable relation" % (position + 1))
            for op_id, texts in sorted(extra["texts"].items()):
                if texts is None:
                    problems.append("round %d has an unreadable text output %s"
                                    % (position + 1, op_id))
        for position, per_text in enumerate(parent_texts):
            for op_id, texts in sorted(per_text.items()):
                if texts is None:
                    problems.append("round %d of the parent has an unreadable text output %s"
                                    % (position + 1, op_id))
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
    problems.extend(record_problems)
    failed_child = None
    if outcome == "execution_failure" and children:
        last = children[-1]
        failed_child = {"status": last.get("status"),
                        "zero_rows": "require_non_empty_rows" in json.dumps(last)}

    view = {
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
        "ran": outcome not in NOT_RUN,
        "max_rewrites": max_rewrites,
        "rewrites_needed": rewrites_needed(steps),
        "rewrite_seed": rewrite_seed,
    }
    # chain12: present only for a thinking run, so old outputs do not change.
    if thinking:
        view["thinking"] = True
    # chain8: present only when a call carries a text node.
    if text_nodes:
        view["text_node"] = text_node_view(text_nodes, emitted, child_extra)
    return view


def text_node_view(text_nodes, emitted, child_extra):
    """The trajectory's text node (the last one recorded) with what was stored.

    view_rows counts the stored view's rows (the leaf in mode view, else the
    export), never the record's view_row_limit; None when no view is stored.
    """
    # Call files are read in order, so the last key is the latest step.
    step_index = list(text_nodes)[-1]
    node = text_nodes[step_index]
    view_op, text_op = node.get("view_op_id"), node.get("text_op_id")
    extra = None
    for position, step in enumerate(emitted):
        if step["step_index"] == step_index and position < len(child_extra):
            extra = child_extra[position]
    rows, dfs, texts = None, None, None
    if extra is not None:
        for kind in ("views", "exports"):
            if view_op in extra[kind] and extra[kind][view_op] is not None:
                rows, dfs = extra[kind][view_op], extra["dfs"].get(view_op)
                break
        texts = extra["texts"].get(text_op)
    return {
        "status": node.get("status"),
        "reason": node.get("reason"),
        "mode": node.get("mode"),
        "step_index": step_index,
        "view_op_id": view_op,
        "text_op_id": text_op,
        "view_rows": None if rows is None else len(rows),
        "view_df_sha256": sha256_text(dfs[0]) if dfs and len(dfs) == 1 else None,
        "engine_text_sha256": sha256_text(texts[0]) if texts and len(texts) == 1 else None,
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
        and bool(rows_1) and rows_1[0] is not None  # an unreadable relation has no count
        and ("rows=%d" % rows_1[0]) in observation,
        "step-1 CTEs in a round-2 statement: %s; request 2 observation starts %r"
        % (carried, observation[:60]))
    add("8 the three records agree", not view["problems"], "; ".join(view["problems"]) or "ok")
    return checks


def reply_counts(views):
    """The three counts of RELEASE-SPEC-chain2, over model trajectories only.

    Only the first attempt of each step counts, and only trajectories that ran.
    """
    model = [view for view in views if view["mode"] == "model" and view["ran"]]
    calls = [(step["step_index"], step["attempts"][0]) for view in model
             for step in view["steps"] if step["attempts"]
             and step["attempts"][0]["mode"] in (MODEL_MODE, "in_flight")]
    replies = [(index, first) for index, first in calls if first["reply_shape"] is not None]
    later = [first for index, first in replies if isinstance(index, int)
             and not isinstance(index, bool) and index >= 2]
    replies = [first for _index, first in replies]
    keys = {}
    for first in replies:
        if first["reply_shape"] == "wrapped":
            keys[first["outer_key"]] = keys.get(first["outer_key"], 0) + 1
    return {
        "model_trajectories": len(model),
        "model_final": sum(1 for view in model if view["outcome"] == "final"),
        "model_calls": len(calls),
        "model_replies": len(replies),
        "wrapped": sum(keys.values()),
        "wrapped_keys": keys,
        "unreadable": sum(1 for first in replies if first["reply_shape"] == "unreadable"),
        "no_plan": sum(1 for first in replies if first["reply_shape"] == "no_plan"),
        "later_step_replies": len(later),
        "later_step_chain_scan": sum(1 for first in later if first["scans_chain_table"]),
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


def line_seed(line):
    """The integer seed= of a request line's SamplingParams; None when it shows none.

    Only a complete field counts: the digits must be followed by a comma or by
    the bracket that closes SamplingParams(...). A line cut right after the
    digits might have held a longer number.
    """
    params = line.split("SamplingParams(", 1)
    match = re.search(r"\bseed=(-?\d+)(?=[,)])", params[1]) if len(params) == 2 else None
    return int(match.group(1)) if match else None


def line_class(line):
    """"planner", "text" or "unclassified" for one "Received request" line.

    Fields count only when complete, as for the seed: max_tokens=<digits> and
    json_object=True each followed by a comma or a closing bracket.
    """
    params = line.split("SamplingParams(", 1)
    params = params[1] if len(params) == 2 else ""
    match = re.search(r"\bmax_tokens=(\d+)(?=[,)])", params)
    max_tokens = int(match.group(1)) if match else None
    json_object = re.search(r"\bjson_object=True(?=[,)])", params) is not None
    if max_tokens in PLANNER_MAX_TOKENS and json_object:
        return "planner"
    if max_tokens == TEXT_MAX_TOKENS and not json_object:
        return "text"
    return "unclassified"


def pair_vllm_requests(views, stamps, seeds=None):
    """Pair model calls with request-log lines in order; see the module text.

    A model call is one attempt. Marks each paired attempt with the line's
    stamp and seed (``seeds`` runs alongside ``stamps``), and the step with
    its first attempt's stamp; adds a problem to the trajectory of a call that
    must have a line and has none, or whose recorded seed its line does not
    show, and returns the run's totals with the stamps of the lines no call
    accounts for.
    """
    seeds = seeds if seeds is not None else [None] * len(stamps)
    calls = []
    for view in views:
        if view["mode"] != "model":
            continue
        view["vllm_requests"] = {"calls": 0, "paired": 0}
        for step in view["steps"]:
            for attempt in step["attempts"]:
                if attempt["mode"] == "in_flight":
                    need = "possible"
                elif attempt["mode"] != MODEL_MODE or attempt["phase"] == "pre_send":
                    continue  # nothing was sent
                elif attempt["reply_ok"] or (attempt["phase"] in ANSWERED_PHASES
                                             and attempt["error_code"] != DEADLINE_CODE):
                    need = "sure"
                else:
                    need = "possible"
                calls.append((view, step, attempt, need,
                               call_moment(attempt["requested_at"])))
    position = 0
    unpaired = []
    missing = 0
    for index, (view, step, attempt, need, start) in enumerate(calls):
        counts = view["vllm_requests"]
        counts["calls"] += 1
        paired = False
        if start is not None:
            low = start - PAIR_SLACK
            following = [later for _v, _s, _a, _n, later in calls[index + 1:]
                         if later is not None]
            while position < len(stamps):
                moment = line_moment(stamps[position], start.year)
                if moment is not None and moment >= low:
                    break
                unpaired.append(stamps[position])  # unreadable, or older than this call
                position += 1
            if position < len(stamps):
                moment = line_moment(stamps[position], start.year)
                within_call = attempt["latency_ms"] is not None and moment <= (
                    start + datetime.timedelta(milliseconds=attempt["latency_ms"]) + PAIR_SLACK)
                before_next = not following or moment < following[0] - PAIR_SLACK
                # A call that may have no line (interrupted, or ended on the
                # deadline) can last past the next call's start; its own
                # window would then take that call's line.
                if before_next or (within_call and need == "sure"):
                    attempt["vllm_request_at"] = stamps[position]
                    attempt["vllm_request_seed"] = seeds[position]
                    if attempt is step["attempts"][0]:
                        step["vllm_request_at"] = stamps[position]
                    # chain4: the seed the adapter asked with must have reached vLLM.
                    if is_seed(attempt["seed"]) and seeds[position] != attempt["seed"]:
                        # The line was attributed by time only; its stamp lets a
                        # reader check that attribution in the log by hand.
                        view["problems"].append(
                            "step %s: attempt %s was asked with seed %s, the request line "
                            "paired with it by time (stamped %s) has seed %s" % (
                                step["step_index"], attempt["attempt"], attempt["seed"],
                                stamps[position], seeds[position]))
                    counts["paired"] += 1
                    position += 1
                    paired = True
        if not paired and need == "sure":
            missing += 1
            if attempt["derived_from_step"]:
                view["problems"].append(
                    "no vLLM request line for the model call of step %s (received %s)"
                    % (step["step_index"], step["received_at"]))
            else:
                view["problems"].append(
                    "no vLLM request line for model call %s of step %s (requested %s)"
                    % (attempt["attempt"], step["step_index"], attempt["requested_at"]))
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
        # Every model call counts, rewrites included.
        attempts = [attempt for step in view["steps"] for attempt in step["attempts"]]
        prompt = sum(attempt["prompt_tokens"] or 0 for attempt in attempts)
        completion = sum(attempt["completion_tokens"] or 0 for attempt in attempts)
        seconds = sum(attempt["latency_ms"] or 0 for attempt in attempts) / 1000.0
        # chain8: the text node, only when the trajectory has one.
        node = view.get("text_node")
        text = "" if node is None else "  text node %s %s%s view_rows %s" % (
            node["mode"], node["status"], "" if node["reason"] is None else
            "[%s]" % node["reason"], "-" if node["view_rows"] is None else node["view_rows"])
        lines.append("%-12s %-28s seed %s  %-20s steps %s  rows %s  tokens %d+%d  model %.1fs%s%s" % (
            view["trajectory_id"], view["case_id"], view["seed"], view["outcome"],
            " | ".join(steps) or "-", rows or "-", prompt, completion, seconds, text,
            ("  PROBLEMS: " + "; ".join(view["problems"])) if view["problems"] else ""))
    for key, value in extra.items():
        lines.append("%s: %s" % (key, value))
    return "\n".join(lines)


def json_export(summary):
    """The JSON copy: a thinking run names its text estimate, never completion tokens."""
    exported = json.loads(json.dumps(summary))
    for view in exported["trajectories"]:
        if not view.get("thinking"):
            continue
        for step in view.get("steps") or []:
            for attempt in step.get("attempts") or []:
                if "replaced_completion_tokens" in attempt:
                    attempt["replaced_text_estimate"] = \
                        attempt.pop("replaced_completion_tokens")
    return exported


def rewrite_summary(views):
    """The table, the three numbers and the rewrite fates of RELEASE-SPEC-chain3."""
    ran = [view for view in views if view["mode"] == "model" and view["ran"]]
    # The scripted trajectory runs without rewrites, so only model ones set it.
    limits = [view["max_rewrites"] for view in ran if view["max_rewrites"] is not None]
    run_max = min(limits) if limits else 0

    def final_within(limits):
        counts = []
        for limit in limits:
            if limit > run_max:
                counts.append(None)  # not in this run's records
            else:
                counts.append(sum(1 for view in ran if view["outcome"] == "final"
                                  and view["rewrites_needed"] is not None
                                  and view["rewrites_needed"] <= limit))
        return counts

    fates = dict((fate, 0) for fate in FATES)
    other = {}
    rewrites = []
    for view in ran:
        for step in view["steps"]:
            for attempt in step["attempts"][1:]:
                fates[attempt["fate"]] = fates.get(attempt["fate"], 0) + 1
                if attempt["fate"] == "other":
                    other[attempt["other_as"]] = other.get(attempt["other_as"], 0) + 1
                entry = {
                    "trajectory_id": view["trajectory_id"],
                    "step_index": step["step_index"],
                    "attempt": attempt["attempt"],
                    "fate": attempt["fate"],
                    "other_as": attempt["other_as"],
                    "prompt_token_delta": attempt["prompt_token_delta"],
                }
                if view.get("thinking"):
                    entry["replaced_text_estimate"] = attempt["replaced_completion_tokens"]
                else:
                    entry["replaced_completion_tokens"] = attempt["replaced_completion_tokens"]
                rewrites.append(entry)
    summary = {
        "max_rewrites": run_max,
        "model_trajectories_ran": len(ran),
        "final_within": final_within(REWRITE_LIMITS),
        "fates": fates,
        "other": other,
        "rewrites": rewrites,
        "not_run": [{"trajectory_id": view["trajectory_id"], "mode": view["mode"],
                     "state": view["outcome"]} for view in views if not view["ran"]],
    }
    # Only above the limit of chain3 and chain4, whose outputs stay as they were.
    if run_max > max(REWRITE_LIMITS):
        summary["final_within_3_4"] = final_within(FURTHER_REWRITE_LIMITS)
    return summary


def printed_fates(fates):
    """The fates in print order; "repeat" after "identical", only when counted."""
    order = list(FATES)
    if REPEAT_FATE in fates:
        order.insert(order.index("identical") + 1, REPEAT_FATE)
    return order


def render_rewrites(views, rewrites):
    def shown(value):
        return "?" if value is None else str(value)

    lines = ["rewrite table: trajectory, step, attempt: what it ended as"]
    for view in views:
        if view["mode"] != "model" or not view["ran"]:
            continue
        for step in view["steps"]:
            if not step["attempts"]:
                lines.append("  %s step %s attempt -: %s" % (
                    view["trajectory_id"], shown(step["step_index"]), shown(step["outcome"])))
            for attempt in step["attempts"]:
                line = "  %s step %s attempt %s: %s" % (
                    view["trajectory_id"], shown(step["step_index"]), attempt["attempt"],
                    shown(attempt["ends_as"]))
                codes = [str(code) for code in attempt["issue_codes"]] or [
                    str(code) for code in (attempt["refusal_code"], attempt["error_code"])
                    if code][:1]
                if codes:
                    line += " [%s]" % ",".join(codes)
                if attempt["attempt"] > 1:
                    line += "  fate %s%s" % (FATE_TEXT[attempt["fate"]], (
                        " (%s)" % attempt["other_as"]) if attempt["fate"] == "other" else "")
                    delta = attempt["prompt_token_delta"]
                    if view.get("thinking"):
                        line += "  prompt tokens %s vs resent text estimate %s" % (
                            "?" if delta is None else "%+d" % delta,
                            shown(attempt["replaced_completion_tokens"]))
                    else:
                        line += "  prompt tokens %s vs replaced completion %s" % (
                            "?" if delta is None else "%+d" % delta,
                            shown(attempt["replaced_completion_tokens"]))
                if attempt["rewrite_stop"] is not None:
                    line += "  rewrite stopped: %s" % attempt["rewrite_stop"]
                lines.append(line)
    lines.append("model trajectories that reach final with at most 0 / 1 / 2 rewrites: "
                 "%s of %d (max_rewrites %d)" % (
                     " / ".join("n/a" if count is None else str(count)
                                for count in rewrites["final_within"]),
                     rewrites["model_trajectories_ran"], rewrites["max_rewrites"]))
    if "final_within_3_4" in rewrites:
        lines.append("model trajectories that reach final with at most 3 / 4 rewrites: "
                     "%s of %d (max_rewrites %d)" % (
                         " / ".join("n/a" if count is None else str(count)
                                    for count in rewrites["final_within_3_4"]),
                         rewrites["model_trajectories_ran"], rewrites["max_rewrites"]))
    fates = rewrites["fates"]
    lines.append("rewrite fates: %d rewrites; %s%s" % (
        sum(fates.values()),
        ", ".join("%s %d" % (FATE_TEXT[fate], fates[fate]) for fate in printed_fates(fates)),
        "" if not rewrites["other"] else " (%s)" % ", ".join(
            "%s x%d" % item for item in sorted(rewrites["other"].items()))))
    lines.append("trajectories that did not run: %s" % (", ".join(
        "%s (%s)" % (entry["trajectory_id"], entry["state"]) for entry in rewrites["not_run"])
        or "none"))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", help="chain evidence directory (logs/chain)")
    parser.add_argument("--check-scripted", nargs="?", const="scripted", default=None,
                        metavar="TRAJECTORY",
                        help="check criteria 3-5 on this trajectory (default: scripted)")
    parser.add_argument("--reference", help="directory with <op_id>.jsonl reference rows")
    parser.add_argument("--json", help="write the full summary here")
    parser.add_argument("--vllm-log", default=None,
                        help="absolute path of the vLLM request log "
                             "(default <root>/vllm/vllm.log)")
    parser.add_argument("--vllm-pairing", choices=("not-decidable",), default=None,
                        help="pair nothing: the pass's log window could not be cut")
    args = parser.parse_args()
    # chain-run runs this from the batch's directory, so a relative path would
    # name another file than the one meant.
    if args.vllm_log is not None and not os.path.isabs(args.vllm_log):
        print("--vllm-log must be an absolute path: %r" % args.vllm_log, file=sys.stderr)
        return 2

    # A record that is not an object reads as an empty one.
    plan = load(os.path.join(args.root, "run-plan.json"))
    plan = plan if isinstance(plan, dict) else {}
    specs = plan.get("trajectories") or []
    runner = load(os.path.join(args.root, "run-state.json"))
    runner = runner if isinstance(runner, dict) else {}
    views = [trajectory_view(args.root, spec, runner) for spec in specs]

    extra = {}
    vllm_log = args.vllm_log or os.path.join(args.root, "vllm", "vllm.log")
    stamps = []
    seeds = []
    other_lines = {"text": 0, "unclassified": 0}
    log_present = os.path.exists(vllm_log)
    if log_present and not args.vllm_pairing:
        # One "Received request" line per request, stamped "MM-DD HH:MM:SS" by
        # the node's clock, which also stamps the adapter's received_at. Its
        # seed is kept next to its stamp for the check of chain4. Only planner
        # lines are paired (chain8); the others are counted.
        with open(vllm_log, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "Received request" in line:
                    kind = line_class(line)
                    if kind != "planner":
                        other_lines[kind] += 1
                        continue
                    match = re.search(r"(\d\d-\d\d \d\d:\d\d:\d\d)", line)
                    stamps.append(match.group(1) if match else "")
                    seeds.append(line_seed(line))
    if args.vllm_pairing:
        # The pass's window could not be cut: nothing can be paired.
        pairing = {"status": "not_decidable", "reason": "window"}
    else:
        # Without a log every call that must have a line is reported as lacking it.
        pairing = pair_vllm_requests(views, stamps, seeds)
        pairing["log_present"] = log_present
        # Kept out of the records of chain7 and before, whose summary must not change.
        if args.vllm_log is not None or any(other_lines.values()) \
                or any("text_node" in view for view in views):
            pairing["text_request_lines"] = other_lines["text"]
            pairing["unclassified_request_lines"] = other_lines["unclassified"]
    if args.vllm_pairing:
        extra["vllm request lines / paired with an adapter call"] = \
            "not decidable (the log window of this pass could not be cut)"
    elif log_present or pairing["model_calls"]:
        clean = not pairing["unpaired_lines"] and not pairing["calls_missing_a_line"] \
            and (log_present or not pairing["model_calls"])
        extra["vllm request lines / paired with an adapter call"] = "%d / %d%s%s" % (
            pairing["request_lines"], pairing["paired"],
            "" if log_present else "  (no vllm.log)",
            "" if clean
            else "  MISMATCH (lines without a call: %s; calls without a line: %d)" % (
                ", ".join(stamp or "?" for stamp in pairing["unpaired_lines"]) or "none",
                pairing["calls_missing_a_line"]))
    if any(other_lines.values()):
        extra["vllm request lines not paired here (text / unclassified)"] = "%d / %d" % (
            other_lines["text"], other_lines["unclassified"])
    counts = reply_counts(views)
    # Printed whenever the plan has model trajectories, also before any ran.
    if any(view["mode"] == "model" for view in views):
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
    rewrites = rewrite_summary(views)
    summary = {"trajectories": views, "extra": extra, "counts": counts,
               "vllm_pairing": pairing, "rewrites": rewrites}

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
            json.dump(json_export(summary), handle, indent=2, sort_keys=True)
            handle.write("\n")
    if args.check_scripted:
        print("CHAIN_SCRIPTED_OK" if status == 0 else "CHAIN_SCRIPTED_FAILED")
    # Last, so that every line printed before chain3 keeps its place.
    print(render_rewrites(views, rewrites))
    return status


if __name__ == "__main__":
    sys.exit(main())
