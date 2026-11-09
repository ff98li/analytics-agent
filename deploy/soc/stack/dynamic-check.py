#!/usr/bin/env python3
"""Check the evidence dynamic-smoke.sh saved against RELEASE-SPEC-stack1.

Reads the evidence directory, prints one line per criterion (2 to 6 are
checked; 7 and the timings are recorded for the result), writes the same
lines to smoke-summary.txt and exits 0 only when criteria 2 to 6 all pass.
Standard library only (Python 3.6+).
"""

import argparse
import datetime
import glob
import json
import os
import re
import sys

ROUND_1_SYMBOL = "AAPL"
ROUND_2_DATES = ["2025-10-01", "2026-01-01", "2026-04-01", "2026-07-01"]
EXPECTED_PLANS = ["subgraph", "subgraph", "STOP"]


class CheckError(Exception):
    pass


def load_json(directory, name):
    path = os.path.join(directory, name)
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise CheckError("cannot read %s: %s" % (name, exc))


def response_data(directory, name):
    payload = load_json(directory, name)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise CheckError("%s has no data object: %s" % (name, str(payload)[:300]))
    return payload["data"]


def table_rows(value):
    """Rows of a retrieval table: FlowMesh's {"df": <pandas to_json>} or plain JSON."""
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, dict) and list(value) == ["df"] and isinstance(value["df"], str):
        value = json.loads(value["df"])
    if isinstance(value, list):
        if all(isinstance(row, dict) for row in value):
            return value
        raise CheckError("table list holds non-object rows")
    if isinstance(value, dict) and value and all(isinstance(col, dict) for col in value.values()):
        indexes = set()
        for column in value.values():
            indexes.update(column)
        rows = []
        for index in sorted(indexes, key=lambda key: int(key)):
            rows.append({name: column.get(index) for name, column in value.items()})
        return rows
    if isinstance(value, dict) and not value:
        return []
    raise CheckError("unrecognised table shape: %s" % str(value)[:300])


def as_date(value):
    """ISO date of a cell: pandas writes datetimes as epoch milliseconds."""
    if isinstance(value, bool):
        raise CheckError("boolean date cell %r" % value)
    if isinstance(value, (int, float)):
        moment = datetime.datetime(1970, 1, 1) + datetime.timedelta(milliseconds=value)
        return moment.date().isoformat(), "epoch-ms"
    if isinstance(value, str):
        return value[:10], "text"
    raise CheckError("unrecognised date cell %r" % (value,))


def child_leaf_item(directory, index):
    """The single leaf item a round's child job archived."""
    result = response_data(directory, "child-%d-result.json" % index).get("result")
    outputs = result.get("outputs") if isinstance(result, dict) else None
    if not isinstance(outputs, dict):
        raise CheckError("child %d result has no outputs" % index)
    leaves = []
    for graph_outputs in outputs.values():
        if isinstance(graph_outputs, dict):
            for name, values in graph_outputs.items():
                if name.startswith("leaf_"):
                    leaves.append((name, values))
    if len(leaves) != 1:
        raise CheckError("child %d has %d leaf outputs, expected 1" % (index, len(leaves)))
    name, values = leaves[0]
    if not isinstance(values, list) or len(values) != 1:
        raise CheckError("child %d leaf %s holds %r, expected one item" % (index, name, values))
    item = json.loads(values[0]) if isinstance(values[0], str) else values[0]
    if not isinstance(item, dict) or "table" not in item:
        raise CheckError("child %d leaf item has no table: %s" % (index, str(item)[:300]))
    return item


def parent_round_rows(parent_result, index):
    """Rows of round ``index`` (1-based) as the parent recorded them."""
    results = parent_result["round"].get("results")
    if not isinstance(results, list) or len(results) < index:
        raise CheckError("parent round.results has no round %d" % index)
    round_entry = results[index - 1]
    if not isinstance(round_entry, dict) or len(round_entry) != 1:
        raise CheckError("parent round %d results: expected one leaf, got %s" % (index, str(round_entry)[:300]))
    (values,) = round_entry.values()
    if not isinstance(values, list) or len(values) != 1:
        raise CheckError("parent round %d leaf holds %r, expected one value" % (index, values))
    return table_rows(values[0])


def check_round(directory, parent_result, index):
    item = child_leaf_item(directory, index)
    rows = table_rows(item["table"])
    parent_rows = parent_round_rows(parent_result, index)
    if parent_rows != rows:
        raise CheckError("round %d: parent rows %s differ from child rows %s" % (index, parent_rows, rows))
    return rows, " ".join(str(item.get("query")).split())


def criterion_2(directory, notes):
    parent = response_data(directory, "parent-record.json")
    children = parent.get("child_job_ids")
    if parent.get("status") != "completed":
        raise CheckError("parent %s status %r, error %r" % (parent.get("job_id"), parent.get("status"), parent.get("error")))
    if not isinstance(children, list) or len(children) != 2:
        raise CheckError("child_job_ids %r, expected two" % (children,))
    statuses = []
    for index, child_id in enumerate(children, start=1):
        child = response_data(directory, "child-%d-record.json" % index)
        if child.get("job_id") != child_id:
            raise CheckError("child-%d-record.json is %r, not %r" % (index, child.get("job_id"), child_id))
        statuses.append(child.get("status"))
        notes.append(
            "round %d job %s submitted %s started %s finished %s"
            % (index, child_id, child.get("submitted_at"), child.get("started_at"), child.get("finished_at"))
        )
    if statuses != ["completed", "completed"]:
        raise CheckError("child statuses %r" % (statuses,))
    return "parent %s completed; children %s completed" % (parent.get("job_id"), ", ".join(children))


def criterion_3(parent_result):
    plans = parent_result["round"].get("plan")
    nexts = [plan.get("next") if isinstance(plan, dict) else None for plan in plans or []]
    if nexts != EXPECTED_PLANS:
        raise CheckError("round.plan next values %r, expected %r" % (nexts, EXPECTED_PLANS))
    return "round.plan = %s" % ", ".join(nexts)


def criterion_4(directory, parent_result, notes, seen):
    rows, query = check_round(directory, parent_result, 1)
    seen["round_1_rows"] = rows
    notes.append("round 1 query: %s" % query)
    symbols = [row.get("symbol") for row in rows]
    if symbols != [ROUND_1_SYMBOL]:
        raise CheckError("round 1 symbols %r, expected [%r]" % (symbols, ROUND_1_SYMBOL))
    return "largest_company returned 1 row: %s" % ROUND_1_SYMBOL


def criterion_5(directory, parent_result, notes):
    rows, query = check_round(directory, parent_result, 2)
    notes.append("round 2 query: %s" % query)
    symbols = sorted(set(row.get("symbol") for row in rows))
    dates = [as_date(row.get("date")) for row in rows]
    encodings = sorted(set(encoding for _, encoding in dates))
    found_dates = sorted(date for date, _ in dates)
    if len(rows) != 4 or symbols != [ROUND_1_SYMBOL] or found_dates != ROUND_2_DATES:
        raise CheckError("round 2: %d rows, symbols %r, dates %r" % (len(rows), symbols, found_dates))
    return "income_of returned 4 rows, all %s, dates %s (date cells as %s)" % (
        ROUND_1_SYMBOL, ", ".join(found_dates), "/".join(encodings))


def messages_of(entry, role):
    messages = entry.get("request", {}).get("messages", [])
    return "\n".join(
        str(message.get("content", ""))
        for message in messages
        if isinstance(message, dict) and message.get("role") == role
    )


def observation_rows(user_text):
    """Rows of the preview line Lumilake's observation puts in a user message."""
    for line in user_text.splitlines():
        if line.startswith("preview="):
            preview = line[len("preview="):]
            if preview.endswith("..."):
                raise CheckError("observation preview is truncated: %s" % preview[:200])
            rows = json.loads(preview)
            if not isinstance(rows, list):
                raise CheckError("observation preview is not a list: %s" % preview[:200])
            return rows
    raise CheckError("user message has no observation preview line")


def criterion_6(directory, round_1_rows, notes):
    """Lumilake's second planner request carries round 1's observation.

    The planner logs only requests with this run's bearer, so the entries are
    Lumilake's. Request 2 must be the call made after round 1 (nodes Symbols,
    n_largest), its user message must hold an observation whose rows are round
    1's rows, and AAPL must appear nowhere in request 1 or in request 2's
    system message, so that it cannot have come from the goal, the library,
    the run input or anything other than round 1's result.
    """
    entries = []
    for path in sorted(glob.glob(os.path.join(directory, "planner", "request-*.json"))):
        with open(path, encoding="utf-8") as handle:
            entries.append(json.load(handle))
    entries.sort(key=lambda entry: entry.get("seq", 0))
    for entry in entries:
        notes.append(
            "planner request %s: nodes %s -> %s"
            % (entry.get("seq"), entry.get("available_nodes"), entry.get("reply", {}).get("next"))
        )
    if len(entries) < 2 or [entry.get("seq") for entry in entries[:2]] != [1, 2]:
        raise CheckError("planner logged %d requests; requests 1 and 2 not both present" % len(entries))
    first, second = entries[0], entries[1]
    if second.get("available_nodes") != ["Symbols", "n_largest"]:
        raise CheckError("request 2 lists nodes %r, not the call after round 1" % (second.get("available_nodes"),))
    if ROUND_1_SYMBOL in json.dumps(first.get("request")):
        raise CheckError("%s already appears in request 1, before round 1 ran" % ROUND_1_SYMBOL)
    if ROUND_1_SYMBOL in messages_of(second, "system"):
        raise CheckError("%s appears in request 2's system message" % ROUND_1_SYMBOL)
    rows = observation_rows(messages_of(second, "user"))
    if round_1_rows is not None and rows != round_1_rows:
        raise CheckError("request 2's observation rows %s differ from round 1's rows %s" % (rows, round_1_rows))
    if [row.get("symbol") for row in rows] != [ROUND_1_SYMBOL]:
        raise CheckError("request 2's observation rows %s do not show %s" % (rows, ROUND_1_SYMBOL))
    return "request 2 (nodes Symbols, n_largest) carries round 1's observation %s; request 1 has no %s" % (
        json.dumps(rows), ROUND_1_SYMBOL)


def criterion_7_record(directory, flowmesh_port):
    """Warning and error records in the lumilake.log window, for the result to judge.

    Lumilake writes JSON records; uvicorn's access lines are plain text and
    describe inbound requests, so only plain lines that look like errors count.
    """
    path = os.path.join(directory, "lumilake-window.log")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        return ["criterion 7 RECORDED window unavailable: %s" % exc]
    flowmesh_url = ":%s/" % flowmesh_port
    findings = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            if str(record.get("level")) in ("WARNING", "ERROR", "CRITICAL"):
                exc_info = str(record.get("exc_info") or "")
                last = exc_info.strip().splitlines()[-1] if exc_info.strip() else ""
                findings.append("%s %s: %s %s" % (record.get("level"), record.get("logger"), record.get("message"), last))
        elif re.search(r"Traceback|ERROR|CRITICAL", line):
            findings.append(line.strip())
    flowmesh = [line for line in findings if "flowmesh" in line.lower() or flowmesh_url in line]
    out = [
        "criterion 7 RECORDED window %d lines; warning/error records %d, of which %d mention FlowMesh"
        % (len(lines), len(findings), len(flowmesh))
    ]
    out.extend("  %s" % line[:400] for line in findings[:30])
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("evidence_dir")
    parser.add_argument("--flowmesh-port", default="8000")
    args = parser.parse_args()
    directory = args.evidence_dir

    lines = []
    notes = []
    failed = False
    try:
        parent_result = response_data(directory, "parent-result.json").get("result", {}).get("outputs", {})
        if not isinstance(parent_result.get("round"), dict):
            raise CheckError("parent result has no round output")
    except (CheckError, AttributeError) as exc:
        parent_result = None
        parent_error = str(exc)
    seen = {}
    checks = [
        ("2", lambda: criterion_2(directory, notes)),
        ("3", lambda: criterion_3(parent_result)),
        ("4", lambda: criterion_4(directory, parent_result, notes, seen)),
        ("5", lambda: criterion_5(directory, parent_result, notes)),
        ("6", lambda: criterion_6(directory, seen.get("round_1_rows"), notes)),
    ]
    for number, check in checks:
        try:
            if parent_result is None and number in ("3", "4", "5"):
                raise CheckError(parent_error)
            lines.append("criterion %s PASS %s" % (number, check()))
        except (CheckError, KeyError, TypeError, ValueError) as exc:
            failed = True
            lines.append("criterion %s FAIL %s" % (number, exc))
    lines.extend(criterion_7_record(directory, args.flowmesh_port))
    lines.extend("recorded: %s" % note for note in notes)
    s3_listing = os.path.join(directory, "s3-private-objects.json")
    if os.path.exists(s3_listing):
        try:
            listing = load_json(directory, "s3-private-objects.json")
            objects = [o for o in listing.get("objects", []) if "dyn-stack1" in str(o.get("key"))]
            lines.append("recorded: %d private-bucket objects with dyn-stack1 in the key" % len(objects))
            lines.extend("  %s (%s bytes)" % (o.get("key"), o.get("size")) for o in objects[:20])
        except (CheckError, AttributeError) as exc:
            lines.append("recorded: private-bucket listing unreadable: %s" % exc)
    lines.append("DYNAMIC_SMOKE_FAILED" if failed else "DYNAMIC_SMOKE_OK")

    summary = os.path.join(directory, "smoke-summary.txt")
    with open(summary, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
