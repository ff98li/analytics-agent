#!/usr/bin/env python3
"""Release chain8: the text requests of a run, their pairs and the vLLM split (DESIGN.md B.8).

Reads the evidence directory chain-run.sh leaves (logs/chain) and nothing else: the recording
proxy's records (text-proxy/req-NNNN.json and, for an engine request, its request body), the own
step's records of the four passes, the adapter's call records and the child results of pass-b and
finals-b, the vLLM log and its windows, and arm A's manifest. It counts and compares recorded
values; it judges nothing.

The four passes and their directories: pass-a = <root>, finals-a = <root>/finals-a,
pass-b = <root>/pass-b, finals-b = <root>/finals-b.

Pair kinds (one pair per trajectory id):
  B-own~B-engine  the own and the engine request of one trajectory in pass-b or in finals-b.
  A-own~B-engine  the arm A own request (pass-a or finals-a) and the arm B engine request
                  (pass-b or finals-b) of the same trajectory id.
  A-own~B-own     the arm A and the arm B own request of the same trajectory id.
A pair is comparable when both sides were sent and have equal view bytes (df_sha256),
instruction (instruction_sha256) and request fields; why_not names the first reason otherwise.
body_same compares the request bodies as the proxy recorded them (body_sha256); this is the
route verdict for comparable pairs. reply_same compares the reply texts; it is the model
server's repeatability, never a route defect when the bodies are the same: vLLM ran with prefix
caching, so a reply can differ between a first and a later send of identical bytes. Each pair
carries both sides' messages_seen_before (seen) and state: matched when both are above 0 or both
are 0, else unmatched. "Seen before" is not "still cached": vLLM's KV cache holds 129,712 tokens.
Pairs whose view has 0 rows are counted apart. The CHAIN8_TEXT_PAIRS line counts body_same,
reply_same and state_matched over the comparable pairs only.

No secret is read or printed: the bearer and key files are never opened, no request header and
no log line is echoed; only counts, positions, hashes and recorded fields are printed.

Usage: chain-text-summary.py <chain evidence dir> [--json <out>]
Exit code 0 when the directory exists, 2 otherwise, 3 on an internal error (one line, no
traceback). Standard library only (Python 3.8+).
"""

import argparse
import hashlib
import json
import os
import re
import sys

PASSES = ("pass-a", "finals-a", "pass-b", "finals-b")
ARM_A = ("pass-a", "finals-a")
ARM_B = ("pass-b", "finals-b")
# Arm A pass -> the arm B pass that runs the same trajectory ids.
PARTNER = {"pass-a": "pass-b", "finals-a": "finals-b"}
SPANS = (("pass-a", "pass-a-start", "pass-a-end"), ("finals-a", "pass-a-end", "finals-a-end"),
         ("own-a", "finals-a-end", "own-a-end"), ("pass-b", "pass-b-start", "pass-b-end"),
         ("own-b1", "pass-b-end", "own-b1-end"), ("finals-b", "own-b1-end", "finals-b-end"),
         ("own-b2", "finals-b-end", "own-b2-end"))
PAIR_KINDS = ("B-own~B-engine", "A-own~B-engine", "A-own~B-own")
PLANNER_MAX_TOKENS = (8192, 16384)
TEXT_MAX_TOKENS = 1024
KV_CACHE_TOKENS = "129,712"
SEEN_NOTE = ('"seen before" counts earlier sends of the same messages by this proxy; it is not '
             '"still cached" (vLLM\'s KV cache holds %s tokens), and a reply difference between '
             'byte-identical bodies is the model server\'s repeatability, not a route defect'
             % KV_CACHE_TOKENS)


def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_text(text):
    return sha256_bytes(text.encode("utf-8"))


def pass_dir(root, name):
    return root if name == "pass-a" else os.path.join(root, name)


def line_class(line):
    """"planner", "text" or "unclassified" for one "Received request" line (as chain-summary.py)."""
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


def line_seed(line):
    """The seed of a request line, only from a complete field (as chain-summary.py)."""
    params = line.split("SamplingParams(", 1)
    match = re.search(r"\bseed=(-?\d+)(?=[,)])", params[1]) if len(params) == 2 else None
    return int(match.group(1)) if match else None


def request_lines(data, start=0):
    """[(byte offset, class, seed)] of the "Received request" lines in ``data`` (bytes)."""
    found = []
    offset = 0
    for raw in data.split(b"\n"):
        if b"Received request" in raw:
            line = raw.decode("utf-8", "replace")
            found.append((start + offset, line_class(line), line_seed(line)))
        offset += len(raw) + 1
    return found


def read_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


# --- records -----------------------------------------------------------------------------------

def proxy_records(root):
    """The proxy's records in seq order; a file that cannot be read is listed by name."""
    directory = os.path.join(root, "text-proxy")
    records, unreadable = [], []
    if not os.path.isdir(directory):
        return None, unreadable
    for name in sorted(os.listdir(directory)):
        if re.match(r"^req-\d{4,}\.json$", name):
            record = load(os.path.join(directory, name))
            if isinstance(record, dict):
                records.append(record)
            else:
                unreadable.append(name)
    records.sort(key=lambda record: (record.get("seq") if isinstance(record.get("seq"), int)
                                     else 0))
    return records, unreadable


def last_user_chars(body):
    """Characters of the last user message of a JSON request body; None when unreadable."""
    try:
        value = json.loads(body.decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, ValueError):
        return None
    messages = value.get("messages") if isinstance(value, dict) else None
    chars = None
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict) and message.get("role") == "user" \
                and isinstance(message.get("content"), str):
            chars = len(message["content"])
    return chars


def own_records(root, name):
    """{trajectory id: own-step record} of one pass; None when the pass has no own-step dir."""
    directory = os.path.join(pass_dir(root, name), "own-step")
    if not os.path.isdir(directory):
        return None
    found = {}
    for file_name in sorted(os.listdir(directory)):
        if file_name.endswith(".json") and file_name != "run.json":
            record = load(os.path.join(directory, file_name))
            if isinstance(record, dict):
                found[record.get("trajectory_id") or file_name[:-5]] = record
    return found


def run_plan_ids(root, name):
    plan = load(os.path.join(pass_dir(root, name), "run-plan.json"))
    specs = plan.get("trajectories") if isinstance(plan, dict) else None
    return [spec for spec in specs or [] if isinstance(spec, dict)]


def call_records(root, name, trajectory_id):
    directory = os.path.join(pass_dir(root, name), "adapter", trajectory_id)
    calls = []
    if os.path.isdir(directory):
        for file_name in sorted(os.listdir(directory)):
            if re.match(r"^call-\d{3}\.json$", file_name):
                call = load(os.path.join(directory, file_name))
                if isinstance(call, dict):
                    calls.append(call)
    return calls


def text_node_of(root, name, trajectory_id):
    """(step index, step.text_node) of the trajectory's last call with a text node."""
    found = (None, None)
    for call in call_records(root, name, trajectory_id):
        step = call.get("step")
        if isinstance(step, dict) and isinstance(step.get("text_node"), dict):
            found = (step.get("step_index"), step["text_node"])
    return found


def child_outputs(root, name, trajectory_id):
    """[(child number, {output key: values}, child status)] of a trajectory's child results."""
    base = os.path.join(pass_dir(root, name), "trajectories", trajectory_id)
    children = []
    index = 1
    while os.path.exists(os.path.join(base, "child-%d-result.json" % index)) \
            or os.path.exists(os.path.join(base, "child-%d-record.json" % index)):
        result = load(os.path.join(base, "child-%d-result.json" % index))
        record = load(os.path.join(base, "child-%d-record.json" % index))
        data = result.get("data") if isinstance(result, dict) else None
        outputs = ((data or {}).get("result") or {}).get("outputs") if isinstance(data, dict) \
            else None
        merged = {}
        for graph in (outputs or {}).values() if isinstance(outputs, dict) else []:
            if isinstance(graph, dict):
                merged.update(graph)
        status = ((record or {}).get("data") or {}).get("status") \
            if isinstance(record, dict) else None
        children.append((index, merged, status))
        index += 1
    return children


def stored_item(values):
    """The one item of a stored output; None unless it is a list of exactly one JSON object."""
    if not isinstance(values, list) or len(values) != 1:
        return None
    try:
        item = json.loads(values[0]) if isinstance(values[0], str) else values[0]
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def df_rows(df):
    """Rows of a stored table.df (pandas to_json, column -> {index: value}); None if unreadable."""
    try:
        frame = json.loads(df)
    except (TypeError, ValueError):
        return None
    if not isinstance(frame, dict):
        return None
    indexes = []
    for values in frame.values():
        if not isinstance(values, dict):
            return None
        for index in values:
            if index not in indexes:
                indexes.append(index)
    indexes.sort(key=lambda value: int(value) if str(value).lstrip("-").isdigit() else 0)
    return [{column: values.get(index) for column, values in frame.items()} for index in indexes]


def stored_output(root, name, trajectory_id, prefix, op_id):
    """(key, item, child status) of the one output ``<prefix>retrieval_round_<k>_<op>_<d>`` or
    ``<prefix>llm_round_...``; key None when there is none, "ambiguous" when more than one."""
    pattern = re.compile(r"^%s(retrieval|llm)_round_\d+_%s_\d+$" % (re.escape(prefix),
                                                                    re.escape(op_id or "")))
    hits = []
    for _index, outputs, status in child_outputs(root, name, trajectory_id):
        for key, values in outputs.items():
            if pattern.match(key):
                hits.append((key, stored_item(values), status))
    if not hits:
        return None, None, None
    if len(hits) > 1:
        return "ambiguous", None, None
    return hits[0]


# --- the summary -------------------------------------------------------------------------------

def summarize_proxy(root):
    records, unreadable = proxy_records(root)
    if records is None:
        return None, []
    by_key = {}
    refused = 0
    not_200 = []
    requests = []
    for record in records:
        if record.get("auth") != "ok":
            refused += 1
            continue
        key = "%s/%s/%s" % (record.get("pass"), record.get("trajectory_id"), record.get("route"))
        by_key[key] = by_key.get(key, 0) + 1
        if record.get("upstream_status") != 200:
            not_200.append({name: record.get(name) for name in
                            ("seq", "pass", "trajectory_id", "route", "upstream_status")})
        requests.append(record)
    proxy = {"records": len(records), "refused": refused, "by_key": by_key,
             "duplicates": sorted(key for key, count in by_key.items() if count > 1),
             "not_200": not_200, "unreadable": unreadable}
    return proxy, requests


def request_rows(root, requests, owns):
    rows = []
    for record in requests:
        usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
        chars = None
        if record.get("route") == "engine":
            body = read_bytes(os.path.join(root, "text-proxy", record.get("request_file") or ""))\
                if record.get("request_file") else None
            chars = last_user_chars(body) if body is not None else None
        elif record.get("route") == "own":
            own = (owns.get(record.get("pass")) or {}).get(record.get("trajectory_id")) or {}
            chars = own.get("user_content_chars")
        rows.append({
            "pass": record.get("pass"), "route": record.get("route"),
            "trajectory_id": record.get("trajectory_id"), "seq": record.get("seq"),
            "body_sha256": record.get("body_sha256"),
            "messages_sha256": record.get("messages_sha256"),
            "messages_seen_before": record.get("messages_seen_before"),
            "body_seen_before": record.get("body_seen_before"),
            "reply_text_sha256": record.get("reply_text_sha256"),
            "upstream_status": record.get("upstream_status"),
            "finish_reason": record.get("finish_reason"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "user_content_chars": chars,
        })
    return rows


def own_step_counts(owns):
    counts = {}
    for name in PASSES:
        records = owns.get(name)
        if records is None:
            continue
        entry = {"sent": 0, "no_text_node": 0, "not_sent": {}, "failed": 0}
        for record in records.values():
            status, reason = record.get("status"), record.get("reason")
            if status == "sent":
                entry["sent"] += 1
            elif status == "failed":
                entry["failed"] += 1
            elif reason == "no_text_node":
                entry["no_text_node"] += 1
            else:
                entry["not_sent"][str(reason)] = entry["not_sent"].get(str(reason), 0) + 1
        counts[name] = entry
    return counts


def first_record(requests, name, trajectory_id, route):
    for record in requests:
        if (record.get("pass"), record.get("trajectory_id"), record.get("route")) == \
                (name, trajectory_id, route):
            return record
    return None


def child_status(root, name, trajectory_id, step_index):
    """Status of the child job that ran the step (children follow the emitted steps)."""
    position = 0
    for call in call_records(root, name, trajectory_id):
        step = call.get("step")
        if isinstance(step, dict) and step.get("outcome") == "emitted":
            position += 1
            if step.get("step_index") == step_index:
                record = load(os.path.join(pass_dir(root, name), "trajectories", trajectory_id,
                                           "child-%d-record.json" % position))
                data = record.get("data") if isinstance(record, dict) else None
                return data.get("status") if isinstance(data, dict) else None
    return None


def engine_readback(root, requests):
    rows = []
    for record in requests:
        if record.get("route") != "engine" or record.get("pass") not in ARM_B \
                or record.get("upstream_status") != 200:
            continue
        name, trajectory_id = record.get("pass"), record.get("trajectory_id")
        step_index, node = text_node_of(root, name, trajectory_id)
        text_op = (node or {}).get("text_op_id")
        key, item, _found_status = stored_output(root, name, trajectory_id, "leaf_", text_op) \
            if text_op else (None, None, None)
        # The status of the child that ran the step, also when its text leaf is missing.
        status = child_status(root, name, trajectory_id, step_index)
        text = item.get("output") if isinstance(item, dict) else None
        leaf = sha256_text(text) if isinstance(text, str) else None
        rows.append({"pass": name, "trajectory_id": trajectory_id, "child_status": status,
                     "leaf_text_sha256": leaf,
                     "proxy_reply_text_sha256": record.get("reply_text_sha256"),
                     "same": leaf is not None and leaf == record.get("reply_text_sha256")})
    return rows


def offsets(root):
    """{mark: {"vllm_bytes", "lumilake_bytes", "epoch_ms"}} from windows/offsets.jsonl. A line
    whose name is not a string or whose three numbers are not integers is skipped, so its mark
    is missing and the spans that need it are not decidable."""
    marks = {}
    try:
        with open(os.path.join(root, "windows", "offsets.jsonl"), encoding="utf-8") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("name"), str) and all(
                        isinstance(entry.get(key), int) and not isinstance(entry.get(key), bool)
                        for key in ("vllm_bytes", "lumilake_bytes", "epoch_ms")):
                    marks[entry["name"]] = entry
    except OSError:
        return None
    return marks


def vllm_split(root, requests):
    """Per span: line counts from its window, the proxy records forwarded in it, and whether
    the text lines pair with them in order with the same seeds."""
    marks = offsets(root)
    spans = {}
    for span, start, end in SPANS:
        data = read_bytes(os.path.join(root, "windows", "vllm-%s.log" % span))
        if data is None or marks is None or start not in marks or end not in marks:
            spans[span] = {"status": "not_decidable", "reason": "window"}
            continue
        lines = request_lines(data)
        low, high = marks[start].get("epoch_ms"), marks[end].get("epoch_ms")
        forwarded = [record for record in requests
                     if record.get("forwarded") and record.get("upstream_status") == 200
                     and isinstance(record.get("forwarded_epoch_ms"), int)
                     and isinstance(low, int) and isinstance(high, int)
                     and low <= record["forwarded_epoch_ms"] < high]
        other = [record for record in requests
                 if record.get("forwarded") and record.get("upstream_status") != 200
                 and isinstance(record.get("forwarded_epoch_ms"), int)
                 and isinstance(low, int) and isinstance(high, int)
                 and low <= record["forwarded_epoch_ms"] < high]
        text_seeds = [seed for _offset, kind, seed in lines if kind == "text"]
        spans[span] = {
            "status": "read",
            "planner": sum(1 for _o, kind, _s in lines if kind == "planner"),
            "text": len(text_seeds),
            "unclassified": sum(1 for _o, kind, _s in lines if kind == "unclassified"),
            "proxy_forwarded_200": len(forwarded),
            "proxy_forwarded_other": [record.get("seq") for record in other],
            "text_paired": len(text_seeds) == len(forwarded),
            "seeds_match": text_seeds == [record.get("body_seed") for record in forwarded],
        }
    log = read_bytes(os.path.join(root, "vllm", "vllm.log"))
    outside = None
    before = None
    if log is not None and marks is not None and all(
            name in marks for _span, start, end in SPANS for name in (start, end)):
        covered = [(marks[start]["vllm_bytes"], marks[end]["vllm_bytes"])
                   for _span, start, end in SPANS]
        lines = request_lines(log)
        outside = sum(1 for offset, _kind, _seed in lines
                      if not any(low <= offset < high for low, high in covered))
        pass_a = (marks["pass-a-start"]["vllm_bytes"], marks["pass-a-end"]["vllm_bytes"])
        planners = [offset for offset, kind, _seed in lines
                    if kind == "planner" and pass_a[0] <= offset < pass_a[1]]
        # Without a planner line in pass-a's span the invariant has no endpoint: not decidable.
        if planners:
            before = sum(1 for offset, kind, _seed in lines
                         if kind != "planner" and offset < planners[-1])
    return spans, outside, before


def view_of_side(root, name, trajectory_id, side, owns):
    """What a pair needs of one side: the record, view hash and rows, instruction, request."""
    if side == "own":
        own = (owns.get(name) or {}).get(trajectory_id)
        if not isinstance(own, dict):
            return {"present": False, "why": "own_missing"}
        source = own.get("source") if isinstance(own.get("source"), dict) else {}
        return {"present": own.get("status") == "sent",
                "why": None if own.get("status") == "sent" else "own_%s" % own.get("reason"),
                "df_sha256": source.get("df_sha256"), "view_rows": source.get("view_rows"),
                "instruction_sha256": own.get("instruction_sha256"),
                "request": own.get("request_fields")}
    _index, node = text_node_of(root, name, trajectory_id)
    if not isinstance(node, dict):
        return {"present": False, "why": "engine_no_text_node"}
    key, item, _status = stored_output(root, name, trajectory_id, "export_",
                                       node.get("view_op_id"))
    table = item.get("table") if isinstance(item, dict) else None
    df = table.get("df") if isinstance(table, dict) else None
    rows = df_rows(df) if isinstance(df, str) else None
    return {"present": True, "why": None,
            "df_sha256": sha256_text(df) if isinstance(df, str) else None,
            "view_rows": None if rows is None else len(rows),
            "view_not_stored": key is None or not isinstance(df, str),
            "instruction_sha256": node.get("instruction_sha256"),
            "request": node.get("request")}


def make_pair(kind, trajectory_id, sides, records):
    """One pair; ``sides`` and ``records`` are the two sides' views and proxy records."""
    (a, b), (ra, rb) = sides, records
    why = None
    for side, record, label in ((a, ra, "a"), (b, rb, "b")):
        if why is None and not side["present"]:
            why = side["why"] or "%s_missing" % label
        if why is None and side.get("view_not_stored"):
            why = "view_not_stored"
        if why is None and record is None:
            why = "%s_no_proxy_record" % label
    view_equal = a.get("df_sha256") is not None and a.get("df_sha256") == b.get("df_sha256")
    instruction_equal = a.get("instruction_sha256") is not None \
        and a.get("instruction_sha256") == b.get("instruction_sha256")
    fields_equal = a.get("request") is not None and a.get("request") == b.get("request")
    if why is None and not view_equal:
        why = "view_differs"
    if why is None and not instruction_equal:
        why = "instruction_differs"
    if why is None and not fields_equal:
        why = "request_differs"
    both = ra is not None and rb is not None
    body_same = both and ra.get("body_sha256") is not None \
        and ra.get("body_sha256") == rb.get("body_sha256")
    # A side without a reply text (a refused request) has no reply to compare.
    replied = both and ra.get("reply_text_sha256") is not None \
        and rb.get("reply_text_sha256") is not None
    reply_same = replied and ra.get("reply_text_sha256") == rb.get("reply_text_sha256")
    seen = [None if ra is None else ra.get("messages_seen_before"),
            None if rb is None else rb.get("messages_seen_before")]
    if all(isinstance(value, int) for value in seen):
        state = "matched" if (seen[0] > 0) == (seen[1] > 0) else "unmatched"
    else:
        state = None
    rows = a.get("view_rows") if a.get("view_rows") is not None else b.get("view_rows")
    return {"kind": kind, "trajectory_id": trajectory_id, "comparable": why is None,
            "why_not": why, "view_df_equal": view_equal, "view_rows": rows,
            "instruction_equal": instruction_equal, "request_fields_equal": fields_equal,
            "body_same": body_same if both else None, "reply_same": reply_same if replied else None,
            "seen": seen, "state": state,
            "finish_reasons": [None if ra is None else ra.get("finish_reason"),
                               None if rb is None else rb.get("finish_reason")],
            "passes": None}


def pair_list(root, requests, owns):
    pairs = []

    def ids_of(*names):
        seen = []
        for name in names:
            for spec in run_plan_ids(root, name):
                if spec.get("id") not in seen and spec.get("mode") in ("model", "scripted") \
                        and not (name == "pass-a" and spec.get("mode") == "scripted"):
                    seen.append(spec.get("id"))
            for record in requests:
                if record.get("pass") == name and record.get("trajectory_id") not in seen:
                    seen.append(record.get("trajectory_id"))
            for trajectory_id in owns.get(name) or {}:
                if trajectory_id not in seen:
                    seen.append(trajectory_id)
        return seen

    for name in ARM_B:
        for trajectory_id in ids_of(name):
            own = first_record(requests, name, trajectory_id, "own")
            engine = first_record(requests, name, trajectory_id, "engine")
            own_side = view_of_side(root, name, trajectory_id, "own", owns)
            engine_side = view_of_side(root, name, trajectory_id, "engine", owns)
            if own is None and engine is None and not own_side["present"]:
                continue
            pair = make_pair("B-own~B-engine", trajectory_id, (own_side, engine_side),
                             (own, engine))
            pair["passes"] = [name, name]
            pairs.append(pair)
    for kind, route_b in (("A-own~B-engine", "engine"), ("A-own~B-own", "own")):
        for name_a in ARM_A:
            name_b = PARTNER[name_a]
            for trajectory_id in ids_of(name_a):
                own_a = first_record(requests, name_a, trajectory_id, "own")
                side_a = view_of_side(root, name_a, trajectory_id, "own", owns)
                record_b = first_record(requests, name_b, trajectory_id, route_b)
                side_b = view_of_side(root, name_b, trajectory_id, route_b, owns)
                if own_a is None and record_b is None and not side_a["present"]:
                    continue
                pair = make_pair(kind, trajectory_id, (side_a, side_b), (own_a, record_b))
                pair["passes"] = [name_a, name_b]
                pairs.append(pair)
    return pairs


def manifest_state(root):
    manifest = load(os.path.join(root, "arm-a-manifest.json"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        return "missing", []
    changed = []
    for relative, digest in sorted(manifest["files"].items()):
        data = read_bytes(os.path.join(root, relative))
        if data is None or sha256_bytes(data) != digest:
            changed.append(relative)
    prefix = manifest.get("vllm_log_prefix")
    if isinstance(prefix, dict):
        log = read_bytes(os.path.join(root, "vllm", "vllm.log"))
        size = prefix.get("bytes")
        if log is None or not isinstance(size, int) or len(log) < size \
                or sha256_bytes(log[:size]) != prefix.get("sha256"):
            changed.append("vllm/vllm.log (prefix)")
    else:
        changed.append("vllm/vllm.log (no prefix recorded)")
    return ("unchanged" if not changed else "changed"), changed


def finals_reached(root):
    reached = {}
    for name in PASSES:
        specs = run_plan_ids(root, name)
        if not specs:
            reached[name] = None
            continue
        mode = "model" if name in ("pass-a", "pass-b") else "scripted"
        summary = load(os.path.join(pass_dir(root, name), "summary.json"))
        outcomes = {}
        if isinstance(summary, dict) and isinstance(summary.get("trajectories"), list):
            outcomes = {view.get("trajectory_id"): view.get("outcome")
                        for view in summary["trajectories"] if isinstance(view, dict)}
        count = 0
        for spec in specs:
            if spec.get("mode") != mode:
                continue
            if outcomes:
                count += outcomes.get(spec.get("id")) == "final"
            else:
                trajectory = load(os.path.join(pass_dir(root, name), "adapter", spec.get("id"),
                                               "trajectory.json"))
                count += isinstance(trajectory, dict) \
                    and trajectory.get("adapter_stop_reason") == "final"
        reached[name] = count
    return reached


def build(root):
    proxy, requests = summarize_proxy(root)
    owns = {name: own_records(root, name) for name in PASSES}
    spans, outside, before = vllm_split(root, requests)
    pairs = pair_list(root, requests, owns)
    manifest, changed = manifest_state(root)
    return {
        "version": "chain8-text-summary/v1",
        "proxy": proxy,
        "requests": request_rows(root, requests, owns),
        "own_step": own_step_counts(owns),
        "engine_readback": engine_readback(root, requests),
        "vllm_spans": spans,
        "outside_spans": outside,
        "text_before_last_pass_a_planner": before,
        "pairs": pairs,
        "arm_a_manifest": manifest,
        "changed_files": changed,
        "finals_reached": finals_reached(root),
        "note": SEEN_NOTE,
    }


def pair_counts(pairs, kind):
    """The counts of one kind. body_same, reply_same and state_matched count comparable pairs
    only, so body_same below comparable always means a comparable pair with different bodies."""
    chosen = [pair for pair in pairs if pair["kind"] == kind and pair["view_rows"] != 0]
    comparable = [pair for pair in chosen if pair["comparable"]]
    return {"pairs": len(chosen),
            "comparable": len(comparable),
            "body_same": sum(1 for pair in comparable if pair["body_same"]),
            "reply_same": sum(1 for pair in comparable if pair["reply_same"]),
            "state_matched": sum(1 for pair in comparable if pair["state"] == "matched"),
            "view_rows_0": sum(1 for pair in pairs if pair["kind"] == kind
                               and pair["view_rows"] == 0)}


def render(summary):
    lines = ["chain8 text summary (%s)" % summary["version"], "note: " + SEEN_NOTE]
    proxy = summary["proxy"]
    if proxy is None:
        lines.append("proxy: no text-proxy directory")
    else:
        lines.append("proxy: %d records, %d refused, duplicates %s, not 200: %s%s" % (
            proxy["records"], proxy["refused"], ", ".join(proxy["duplicates"]) or "none",
            ", ".join("seq %s %s/%s/%s status %s" % (entry["seq"], entry["pass"],
                                                      entry["trajectory_id"], entry["route"],
                                                      entry["upstream_status"])
                      for entry in proxy["not_200"]) or "none",
            "" if not proxy["unreadable"] else ", unreadable files: %s"
            % ", ".join(proxy["unreadable"])))
        for key, count in sorted(proxy["by_key"].items()):
            lines.append("  %s: %d" % (key, count))
    for row in summary["requests"]:
        lines.append("request seq %s %s/%s/%s: status %s finish %s prompt_tokens %s user_chars %s "
                     "seen %s/%s" % (row["seq"], row["pass"], row["trajectory_id"], row["route"],
                                     row["upstream_status"], row["finish_reason"],
                                     row["prompt_tokens"], row["user_content_chars"],
                                     row["messages_seen_before"], row["body_seen_before"]))
    for name, entry in sorted(summary["own_step"].items()):
        lines.append("own step %s: sent %d, no_text_node %d, not_sent %s, failed %d" % (
            name, entry["sent"], entry["no_text_node"],
            ", ".join("%s %d" % item for item in sorted(entry["not_sent"].items())) or "0",
            entry["failed"]))
    for row in summary["engine_readback"]:
        lines.append("engine read-back %s/%s: child %s, leaf equals the proxy's reply: %s" % (
            row["pass"], row["trajectory_id"], row["child_status"],
            "yes" if row["same"] else "no"))
    for span, _start, _end in SPANS:
        entry = summary["vllm_spans"][span]
        if entry["status"] != "read":
            lines.append("vllm span %s: not decidable (no window)" % span)
            continue
        lines.append("vllm span %s: planner %d, text %d, unclassified %d, proxy forwarded 200 %d, "
                     "text paired %s, seeds match %s%s" % (
                         span, entry["planner"], entry["text"], entry["unclassified"],
                         entry["proxy_forwarded_200"], entry["text_paired"],
                         entry["seeds_match"], "" if not entry["proxy_forwarded_other"]
                         else ", forwarded with another status: seq %s" % ", ".join(
                             str(seq) for seq in entry["proxy_forwarded_other"])))
    lines.append("vllm request lines outside every span: %s" % (
        "not decidable" if summary["outside_spans"] is None else summary["outside_spans"]))
    lines.append("text or unclassified lines before pass-a's last planner line: %s" % (
        "not decidable" if summary["text_before_last_pass_a_planner"] is None
        else summary["text_before_last_pass_a_planner"]))
    for pair in summary["pairs"]:
        lines.append("pair %s %s: comparable %s, body %s, reply %s, seen %s/%s, state %s, "
                     "view_rows %s, finish %s/%s" % (
                         pair["kind"], pair["trajectory_id"],
                         "yes" if pair["comparable"] else "no (%s)" % pair["why_not"],
                         {True: "same", False: "differ", None: "absent"}[pair["body_same"]],
                         {True: "same", False: "differ", None: "absent"}[pair["reply_same"]],
                         pair["seen"][0], pair["seen"][1], pair["state"], pair["view_rows"],
                         pair["finish_reasons"][0], pair["finish_reasons"][1]))
    reached = summary["finals_reached"]
    lines.append("finals reached: %s" % ", ".join(
        "%s %s" % (name, "-" if reached[name] is None else reached[name]) for name in PASSES))
    for kind in PAIR_KINDS:
        counts = pair_counts(summary["pairs"], kind)
        if counts["view_rows_0"]:
            lines.append("pairs with view_rows 0, counted apart: kind=%s pairs=%d"
                         % (kind, counts["view_rows_0"]))
        lines.append("CHAIN8_TEXT_PAIRS kind=%s pairs=%d comparable=%d body_same=%d reply_same=%d "
                     "state_matched=%d" % (kind, counts["pairs"], counts["comparable"],
                                           counts["body_same"], counts["reply_same"],
                                           counts["state_matched"]))
    if summary["arm_a_manifest"] == "unchanged":
        lines.append("CHAIN8_ARM_A_UNCHANGED")
    elif summary["arm_a_manifest"] == "changed":
        lines.append("CHAIN8_ARM_A_CHANGED %d files" % len(summary["changed_files"]))
        for relative in summary["changed_files"]:
            lines.append("  changed: %s" % relative)
    else:
        lines.append("CHAIN8_ARM_A_MISSING")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", help="chain evidence directory (logs/chain)")
    parser.add_argument("--json", help="write the full summary here")
    args = parser.parse_args()
    if not os.path.isdir(args.root):
        print("no chain evidence directory: %s" % args.root, file=sys.stderr)
        return 2
    try:
        summary = build(args.root)
        text = render(summary)
    except Exception as exc:  # one line, never a traceback with record contents
        print("chain-text-summary: internal error %s" % type(exc).__name__)
        return 3
    print(text)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2, sort_keys=True)
            handle.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
