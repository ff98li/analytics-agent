#!/usr/bin/env python3
"""Our own step for the summarize node of release chain8.

For each trajectory of <pass-dir>/run-plan.json it reads the final step's
text node from the adapter's call records, takes the prompt view the engine
stored in the child result, renders it with the fork's own renderer
(build_prompts_from_graph_template, the structure the engine submits, with
our labels) and sends the canonical request body once through the recording
proxy. Outcomes are records in <pass-dir>/own-step/; the exit code is 0
unless the arguments are bad.

With --preflight it sends nothing: it imports tabulate, pandas, httpx and
protobuf, renders a fixed two-row table through the fork's renderer and
hashes three fork files, and writes text-preflight.json.

Standard library only at import time; the fork's modules are imported at run
time from --fork-src. Run with "python -I", so our tree is never on the path.
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import types

# -I ignores PYTHONDONTWRITEBYTECODE; this keeps .pyc files out of the fork tree.
sys.dont_write_bytecode = True

OWN_STEP_VERSION = "chain8-own-step/v1"
PREFLIGHT_VERSION = "chain8-preflight/v1"
PASS_NAMES = ("pass-a", "finals-a", "pass-b", "finals-b")
# Arm A stores the view as a leaf; arm B exports it beside the text leaf.
VIEW_KEY_PREFIX = {"pass-a": "leaf_", "finals-a": "leaf_", "pass-b": "export_",
                   "finals-b": "export_"}
REQUEST_FIELDS = frozenset({"model", "temperature", "seed", "max_tokens", "chat_template_kwargs"})
REQUEST_TIMEOUT_SECONDS = 180.0
# A send starts only when the whole request timeout plus 10 s fits the deadline.
SEND_MARGIN_SECONDS = 190
VIEW_LABEL = "chain_view"
VIEW_NODE = "chain-view-node"
FORMAT_LABEL = "format_chain_view"
FORK_FILES = ("worker/executors/api_executor.py", "shared/tasks/specs/misc.py",
              "worker/executors/utils/graph_templates.py")
CALL_FILE_RE = re.compile(r"^call-\d+\.json$")
CHILD_FILE_RE = re.compile(r"^child-(\d+)-result\.json$")


def canonical_json_bytes(value):
    """The fork's canonical rule, written out: sorted keys, compact, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def sha256_text(text):
    return sha256_hex(text.encode("utf-8"))


def file_sha256(path):
    try:
        with open(path, "rb") as handle:
            return sha256_hex(handle.read())
    except OSError:
        return None


def epoch_ms(now):
    return int(now * 1000)


def write_private_json(path, payload):
    """Write a JSON record as a new 0600 file through a temporary name."""
    temporary = path + ".tmp"
    data = (json.dumps(payload, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def load_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def view_data_config(system_content):
    """The engine's graph_template structure, with our one-token labels."""
    return {
        "type": "graph_template",
        "template": {
            "name": "format",
            "columns": [{"label": VIEW_LABEL, "node": VIEW_NODE, "path": "items.table"}],
            "options": {"format": {
                "steps": [{"label": FORMAT_LABEL, "template": "{ref0}",
                           "arguments": [{"label": "ref0", "value": VIEW_LABEL}]}],
                "messages": [{"role": "system", "content": system_content},
                             {"role": "user", "content": FORMAT_LABEL}],
            }},
        },
    }


def count_df_rows(df_text):
    """Row count of a pandas to_json() string, read with the standard library."""
    frame = json.loads(df_text)
    if isinstance(frame, dict):
        index = set()
        for column in frame.values():
            if not isinstance(column, dict):
                raise ValueError("column is not an object")
            index.update(column.keys())
        return len(index)
    if isinstance(frame, list):
        return len(frame)
    raise ValueError("table is neither an object nor a list")


def is_conversation(value):
    return (isinstance(value, list) and bool(value) and all(
        isinstance(message, dict) and set(message) == {"role", "content"}
        and isinstance(message["role"], str) and isinstance(message["content"], str)
        for message in value))


class ForkRenderer:
    """The fork's renderer and number rule, imported from --fork-src."""

    def __init__(self, fork_src):
        self.fork_src = os.path.abspath(fork_src)
        self._modules = None
        self._error = None

    def _load(self):
        if self._modules is None and self._error is None:
            if self.fork_src not in sys.path[:1]:
                sys.path.insert(0, self.fork_src)
            try:
                from shared.schemas.result import BaseExecutorResult
                from shared.utils.json import normalize_numbers
                from worker.executors.utils.graph_templates import (
                    build_prompts_from_graph_template,
                )
                self._modules = (build_prompts_from_graph_template, BaseExecutorResult,
                                 normalize_numbers)
            except Exception as exc:  # recorded per trajectory as render_failed
                self._error = "%s: %s" % (type(exc).__name__, exc)
        if self._error is not None:
            raise RuntimeError("fork import failed: " + self._error)
        return self._modules

    def render(self, system_content, item):
        build, result_model, _normalize = self._load()
        spec = types.SimpleNamespace(upstreamResults={
            VIEW_NODE: result_model.model_validate({"ok": True, "items": [item]})})
        return build(view_data_config(system_content), spec)

    def normalize(self, value):
        return self._load()[2](value)

    def info(self):
        versions = {}
        for name in ("pandas", "tabulate"):
            module = sys.modules.get(name)
            versions[name] = getattr(module, "__version__", None) if module else None
        return {"fork_src": self.fork_src,
                "graph_templates_sha256": file_sha256(os.path.join(
                    self.fork_src, "worker", "executors", "utils", "graph_templates.py")),
                "pandas": versions["pandas"], "tabulate": versions["tabulate"]}


def find_text_node(pass_dir, trajectory_id):
    """The last call record of the trajectory whose step holds a text node."""
    directory = os.path.join(pass_dir, "adapter", trajectory_id)
    try:
        names = sorted(name for name in os.listdir(directory) if CALL_FILE_RE.match(name))
    except OSError:
        return None, None
    found = (None, None)
    for name in names:
        try:
            record = load_json(os.path.join(directory, name))
        except (OSError, ValueError):
            continue
        step = record.get("step") if isinstance(record, dict) else None
        if isinstance(step, dict) and isinstance(step.get("text_node"), dict):
            found = (step, step["text_node"])
    return found


def find_view(pass_dir, trajectory_id, pass_name, view_op_id):
    """Returns (reason, source, item); reason is None when one view was found."""
    prefix = VIEW_KEY_PREFIX[pass_name]
    key_re = re.compile(r"^%sretrieval_round_\d+_%s_\d+$" % (prefix, re.escape(view_op_id)))
    directory = os.path.join(pass_dir, "trajectories", trajectory_id)
    try:
        names = sorted((name for name in os.listdir(directory) if CHILD_FILE_RE.match(name)),
                       key=lambda name: int(CHILD_FILE_RE.match(name).group(1)))
    except OSError:
        names = []
    readable = 0
    matches = []
    for name in names:
        try:
            payload = load_json(os.path.join(directory, name))
        except (OSError, ValueError):
            continue
        readable += 1
        data = payload.get("data") if isinstance(payload, dict) else None
        result = data.get("result") if isinstance(data, dict) else None
        outputs = result.get("outputs") if isinstance(result, dict) else None
        if not isinstance(outputs, dict):
            continue
        for round_name, round_outputs in outputs.items():
            if not round_name.startswith("round_") or not isinstance(round_outputs, dict):
                continue
            for key, value in round_outputs.items():
                if key_re.match(key):
                    matches.append((name, key, value))
    if readable == 0:
        return "child_result_missing", None, None
    if not matches:
        return "view_key_missing", None, None
    if len(matches) > 1:
        return "view_key_ambiguous", None, None
    name, key, value = matches[0]
    source = {"child_result": "trajectories/%s/%s" % (trajectory_id, name), "output_key": key,
              "df_sha256": None, "df_chars": None, "view_rows": None}
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], str):
        return "view_items_not_one", source, None
    try:
        item = json.loads(value[0])
        df_text = item["table"]["df"]
        if not isinstance(df_text, str):
            raise TypeError("table.df is not a string")
        rows = count_df_rows(df_text)
    except (ValueError, TypeError, KeyError):
        return "view_table_unreadable", source, None
    source.update(df_sha256=sha256_text(df_text), df_chars=len(df_text), view_rows=rows)
    return None, source, item


def blank_record(pass_name, trajectory_id):
    return {
        "version": OWN_STEP_VERSION, "trajectory_id": trajectory_id, "pass": pass_name,
        "status": "not_sent", "reason": None, "step_index": None, "source": None,
        "instruction_sha256": None, "system_content_sha256": None,
        "user_content_sha256": None, "user_content_chars": None, "request_fields": None,
        "body_bytes": None, "body_sha256": None, "url_path": None, "sent_epoch_ms": None,
        "answered_epoch_ms": None, "duration_ms": None, "http_status": None,
        "response_sha256": None, "reply_text": None, "reply_text_sha256": None,
        "finish_reason": None, "usage": None, "error": None, "renderer": None,
    }


def post(port, path, body, bearer, timeout):
    """One POST to the proxy; returns (status, response bytes)."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("POST", path, body=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + bearer})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def reply_fields(data):
    fields = {"reply_text": None, "reply_text_sha256": None, "finish_reason": None,
              "usage": None}
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return fields
    if not isinstance(parsed, dict):
        return fields
    if isinstance(parsed.get("usage"), dict):
        fields["usage"] = parsed["usage"]
    choices = parsed.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish = choices[0].get("finish_reason")
        fields["finish_reason"] = finish if isinstance(finish, str) else None
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            fields["reply_text"] = message["content"]
            fields["reply_text_sha256"] = sha256_text(message["content"])
    return fields


def process_trajectory(trajectory_id, *, pass_name, pass_dir, renderer, port, bearer,
                       deadline_epoch, clock=time.time, send=post):
    """Builds and maybe sends one request; returns the own-step record."""
    record = blank_record(pass_name, trajectory_id)
    step, text_node = find_text_node(pass_dir, trajectory_id)
    if text_node is None:
        record["reason"] = "no_text_node"
        return record
    record["step_index"] = step.get("step_index")
    instruction = text_node.get("instruction")
    if isinstance(instruction, str):
        record["instruction_sha256"] = sha256_text(instruction)
    else:
        record["instruction_sha256"] = text_node.get("instruction_sha256")
    system_content = text_node.get("system_content")
    if isinstance(system_content, str):
        record["system_content_sha256"] = sha256_text(system_content)
    if text_node.get("status") != "emitted":
        record["reason"] = "text_node_not_executed"
        return record
    view_op_id = text_node.get("view_op_id")
    if not isinstance(view_op_id, str) or not view_op_id:
        record["reason"] = "view_key_missing"
        return record
    reason, source, item = find_view(pass_dir, trajectory_id, pass_name, view_op_id)
    record["source"] = source
    if reason is not None:
        record["reason"] = reason
        return record

    try:
        if not isinstance(system_content, str):
            raise TypeError("text_node.system_content is not a string")
        prompts = renderer.render(system_content, item)
        if not isinstance(prompts, list) or len(prompts) != 1 or not is_conversation(prompts[0]):
            raise ValueError("the renderer did not give exactly one conversation")
        conversation = prompts[0]
    except Exception as exc:
        record["status"], record["reason"] = "failed", "render_failed"
        record["error"] = "%s: %s" % (type(exc).__name__, exc)
        record["renderer"] = renderer.info()
        return record
    record["renderer"] = renderer.info()
    users = [message["content"] for message in conversation if message["role"] == "user"]
    if users:
        record["user_content_sha256"] = sha256_text(users[-1])
        record["user_content_chars"] = len(users[-1])

    request = text_node.get("request")
    try:
        if not isinstance(request, dict) or set(request) != REQUEST_FIELDS:
            raise ValueError("request keys %r" % (sorted(request) if isinstance(request, dict)
                                                  else type(request).__name__))
        fields = renderer.normalize(request)
        body = canonical_json_bytes(dict(fields, messages=conversation))
    except Exception as exc:
        record["status"], record["reason"] = "failed", "request_fields_unexpected"
        record["error"] = "%s: %s" % (type(exc).__name__, exc)
        return record
    record["request_fields"] = fields
    record["body_bytes"] = len(body)
    record["body_sha256"] = sha256_hex(body)
    path = "/r/%s/%s/own/v1/chat/completions" % (pass_name, trajectory_id)
    record["url_path"] = path

    now = clock()
    if now + SEND_MARGIN_SECONDS > deadline_epoch:
        record["reason"] = "deadline"
        return record
    record["sent_epoch_ms"] = epoch_ms(now)
    try:
        status, data = send(port, path, body, bearer, REQUEST_TIMEOUT_SECONDS)
    except Exception as exc:
        record["answered_epoch_ms"] = epoch_ms(clock())
        record["duration_ms"] = record["answered_epoch_ms"] - record["sent_epoch_ms"]
        record["status"], record["reason"] = "failed", "http_error"
        record["error"] = "%s: %s" % (type(exc).__name__, exc)
        return record
    record["answered_epoch_ms"] = epoch_ms(clock())
    record["duration_ms"] = record["answered_epoch_ms"] - record["sent_epoch_ms"]
    record["status"] = "sent"
    record["http_status"] = status
    record["response_sha256"] = sha256_hex(data)
    record.update(reply_fields(data))
    return record


def run_pass(args, renderer=None, clock=time.time, send=post, log=print):
    """Walks one pass directory; writes own-step/<id>.json and own-step/run.json."""
    started = clock()
    plan = load_json(os.path.join(args.pass_dir, "run-plan.json"))
    trajectory_ids = [entry["id"] for entry in plan["trajectories"]]
    with open(args.bearer_file, "r", encoding="utf-8") as handle:
        bearer = handle.read().strip()
    if renderer is None:
        renderer = ForkRenderer(args.fork_src)
    out_dir = os.path.join(args.pass_dir, "own-step")
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    counts = {"sent": 0, "no_text_node": 0, "not_sent": 0, "failed": 0}
    for trajectory_id in trajectory_ids:
        record = process_trajectory(
            trajectory_id, pass_name=args.pass_name, pass_dir=args.pass_dir, renderer=renderer,
            port=args.proxy_port, bearer=bearer, deadline_epoch=args.deadline_epoch,
            clock=clock, send=send)
        write_private_json(os.path.join(out_dir, trajectory_id + ".json"), record)
        if record["status"] == "sent":
            counts["sent"] += 1
        elif record["status"] == "failed":
            counts["failed"] += 1
        elif record["reason"] == "no_text_node":
            counts["no_text_node"] += 1
        else:
            counts["not_sent"] += 1
        log("own-step pass=%s trajectory=%s status=%s reason=%s http_status=%s body_sha256=%s"
            % (args.pass_name, trajectory_id, record["status"], record["reason"],
               record["http_status"], record["body_sha256"]))
    summary = {"started_epoch_ms": epoch_ms(started), "ended_epoch_ms": epoch_ms(clock())}
    summary.update(counts)
    summary["deadline_epoch"] = args.deadline_epoch
    write_private_json(os.path.join(out_dir, "run.json"), summary)
    log("own-step pass=%s sent=%d no_text_node=%d not_sent=%d failed=%d"
        % (args.pass_name, counts["sent"], counts["no_text_node"], counts["not_sent"],
           counts["failed"]))
    return summary


PREFLIGHT_TABLE = {"note": ["{x} stays literal", "plain"], "value": [1.5, 2.25]}
PREFLIGHT_SYSTEM = "Preflight: summarize the table; keep {{x}} literal."


def preflight(args):
    """Imports and one local render; sends nothing; writes text-preflight.json."""
    errors = []
    versions = {"tabulate": None, "pandas": None, "httpx": None, "protobuf": None}
    imported = {}
    for name, module_name in (("tabulate", "tabulate"), ("pandas", "pandas"),
                              ("httpx", "httpx"), ("protobuf", "google.protobuf")):
        try:
            module = __import__(module_name, fromlist=["__version__"])
            imported[name] = module
            versions[name] = str(getattr(module, "__version__", "unknown"))
        except Exception as exc:
            errors.append("import %s: %s: %s" % (module_name, type(exc).__name__, exc))
    render = {"user_content_sha256": None, "user_content_chars": None}
    if "tabulate" in imported and "pandas" in imported:
        try:
            pandas = imported["pandas"]
            renderer = ForkRenderer(args.fork_src)
            frame = pandas.DataFrame(PREFLIGHT_TABLE)
            item = {"index": 0, "query": "preflight", "params": {},
                    "table": {"df": frame.to_json()}, "rows": len(frame)}
            prompts = renderer.render(PREFLIGHT_SYSTEM, item)
            if len(prompts) != 1 or not is_conversation(prompts[0]):
                raise ValueError("the renderer did not give exactly one conversation")
            user = [m["content"] for m in prompts[0] if m["role"] == "user"][-1]
            render = {"user_content_sha256": sha256_text(user), "user_content_chars": len(user)}
        except Exception as exc:
            errors.append("render: %s: %s" % (type(exc).__name__, exc))
    files = {name: file_sha256(os.path.join(args.fork_src, name)) for name in FORK_FILES}
    expected = args.expected_tree or ""
    observed = args.observed_tree or ""
    payload = {
        "version": PREFLIGHT_VERSION, "ok": not errors, "errors": errors,
        "versions": versions, "render": render, "files": files,
        "expected_tree": expected, "observed_tree": observed,
        "tree_match": bool(expected) and expected == observed,
        "fallback": args.fallback == "1",
        "trusted_origins_count": args.trusted_origins_count,
    }
    write_private_json(args.out, payload)
    print("preflight ok=%s errors=%d tabulate=%s tree_match=%s"
          % (payload["ok"], len(errors), versions["tabulate"] or "missing",
             payload["tree_match"]), flush=True)
    return 0 if payload["ok"] else 1


def build_parser():
    parser = argparse.ArgumentParser(description="our own step for the chain8 text node")
    parser.add_argument("--fork-src", required=True)
    parser.add_argument("--pass-name", choices=PASS_NAMES)
    parser.add_argument("--pass-dir")
    parser.add_argument("--proxy-port", type=int)
    parser.add_argument("--bearer-file")
    parser.add_argument("--deadline-epoch", type=float)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--out")
    parser.add_argument("--expected-tree")
    parser.add_argument("--observed-tree")
    parser.add_argument("--fallback", choices=("0", "1"))
    parser.add_argument("--trusted-origins-count", type=int)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.preflight:
        missing = [flag for flag, value in (
            ("--out", args.out), ("--expected-tree", args.expected_tree),
            ("--observed-tree", args.observed_tree), ("--fallback", args.fallback),
            ("--trusted-origins-count", args.trusted_origins_count)) if value is None]
        if missing:
            parser.error("--preflight needs " + " ".join(missing))
        return preflight(args)
    missing = [flag for flag, value in (
        ("--pass-name", args.pass_name), ("--pass-dir", args.pass_dir),
        ("--proxy-port", args.proxy_port), ("--bearer-file", args.bearer_file),
        ("--deadline-epoch", args.deadline_epoch)) if value is None]
    if missing:
        parser.error("missing " + " ".join(missing))
    try:
        plan = load_json(os.path.join(args.pass_dir, "run-plan.json"))
        [entry["id"] for entry in plan["trajectories"]]
        with open(args.bearer_file, "r", encoding="utf-8") as handle:
            if not handle.read().strip():
                raise ValueError("empty bearer file")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error("cannot read the run plan or the bearer file: %s" % type(exc).__name__)
    run_pass(args, log=lambda line: print(line, flush=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
