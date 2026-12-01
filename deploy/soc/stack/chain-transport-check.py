#!/usr/bin/env python3
"""Real-transport check for release chain1 (RELEASE-SPEC-chain1, "运行前").

The offline end-to-end check uses scripted replies, so it never goes through
the model call. Here the adapter runs exactly as on the cluster, with
``--local-http-config`` and ``--serving-manifest``, and its one model call per
step goes through the product's local-http transport to a loopback stub of an
OpenAI-compatible server (the A1 harness's ``synthetic_server.py``).

  1. the stub answers with the pack's first scripted step: the adapter makes
     one call, records it as local_http, and answers with the step's subgraph;
     a repeat of the same request is answered from the record, with no second
     call to the stub;
  2. the stub answers with text that is not JSON: the adapter answers STOP and
     records step_parse_failure;
  3. the stub answers 503: the adapter answers STOP and records
     generation_failure.

Usage (a Python with the product's dependencies):
    python deploy/soc/stack/chain-transport-check.py --agent-src <analytics-agent>/src \
        --pack-dir <chain pack> --synthetic-server <path to synthetic_server.py>
"""

import argparse
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

def _model_from_env(variable, default, pattern, rule):
    """A model value for the overridden model, checked as chain-run.sh checks it."""

    value = os.environ.get(variable, "")
    if not value:
        return default
    if not re.fullmatch(pattern, value):
        sys.stderr.write("chain-transport-check.py: %s %s\n" % (variable, rule))
        raise SystemExit(2)
    return value


ALIAS = _model_from_env("STACK_CHAIN_MODEL_ALIAS", "cp5105-qwen3-8b",
                        r"[a-z0-9][a-z0-9._-]{0,63}",
                        "must match ^[a-z0-9][a-z0-9._-]{0,63}$")
REVISION = _model_from_env("STACK_CHAIN_MODEL_REVISION",
                           "b968826d9c46dd6066d109eabc6255188de91218",
                           r"[0-9a-f]{40}",
                           "must be 40 lowercase hexadecimal characters")
FIRST_REQUEST = {
    "model": "chain-adapter",
    "messages": [
        {"role": "system", "content": (
            "You are the planner for a dynamic analysis workflow.\n\nGOAL: g\n\n"
            "AVAILABLE NODES (existing, immutable, reference by id):\nSymbols\n")},
        {"role": "user", "content": "Emit the first subgraph that starts to advance the goal."},
    ],
    "max_tokens": 8192,
    "temperature": 0.7,
}


def report(label, ok, detail):
    print("%s %s: %s" % ("PASS" if ok else "FAIL", label, detail), flush=True)
    if not ok:
        raise SystemExit(1)


def ask(port, token, trajectory, body):
    request = urllib.request.Request(
        "http://127.0.0.1:%d/t/%s/v1/chat/completions" % (port, trajectory),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return json.loads(payload["choices"][0]["message"]["content"])


def run_case(args, module, work, name, server_kwargs):
    """One adapter process against one stub; returns (plan, call record, stub)."""
    key = secrets.token_hex(16)
    stub = module.SyntheticServer(alias=ALIAS, key=key, **server_kwargs)
    stub_port = stub.start()
    base = work / name
    base.mkdir()
    snapshot = str(base / "model-snapshot")
    config = {
        "host": "127.0.0.1", "port": stub_port, "path": "/v1/chat/completions",
        "expected_server_alias": ALIAS, "model_artifact": snapshot,
        "model_revision": REVISION, "api_key_env": "CP5105_SOC_LOCAL_KEY",
        "socket_timeout_seconds": 30.0, "total_deadline_seconds": 30.0,
        "max_response_bytes": 1048576, "enable_thinking": False,
    }
    manifest = {
        "expected_server_alias": ALIAS, "model_artifact": snapshot,
        "model_revision": REVISION, "origin": "http://127.0.0.1:%d" % stub_port,
        "runtime": "synthetic stub", "lifecycle_owner": "transport-check",
        "resource_owner": "transport-check", "reviewed_by": "transport-check",
        "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (base / "local-http.json").write_text(json.dumps(config), "utf-8")
    (base / "serving-manifest.json").write_text(json.dumps(manifest), "utf-8")
    plan = {"trajectories": [{"id": "transport", "case_id": "chain-scripted-aapl-feb",
                              "seed": 7, "mode": "model"}]}
    (base / "plan.json").write_text(json.dumps(plan), "utf-8")
    token = secrets.token_hex(32)
    (base / "adapter.token").write_text(token + "\n", "utf-8")
    port_file = base / "adapter.port"
    log = open(base / "adapter.log", "w")
    adapter = subprocess.Popen(
        [sys.executable, "-m", "analytics_agent.chain.adapter",
         "--pack-dir", str(args.pack_dir), "--trajectories", str(base / "plan.json"),
         "--record-dir", str(base / "records"), "--token-file", str(base / "adapter.token"),
         "--port-file", str(port_file),
         "--local-http-config", str(base / "local-http.json"),
         "--serving-manifest", str(base / "serving-manifest.json")],
        env=dict(os.environ, PYTHONPATH=str(Path(args.agent_src).resolve()),
                 CP5105_SOC_LOCAL_KEY=key),
        stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(200):
            if port_file.exists() and port_file.read_text().strip():
                break
            if adapter.poll() is not None:
                break
            time.sleep(0.1)
        if not port_file.exists():
            report("%s adapter start" % name, False, (base / "adapter.log").read_text())
        port = int(port_file.read_text())
        plan_reply = ask(port, token, "transport", FIRST_REQUEST)
        repeat = ask(port, token, "transport", FIRST_REQUEST)
        try:
            ask(port, "0" * 64, "transport", FIRST_REQUEST)
            unauthorised = None
        except urllib.error.HTTPError as exc:
            unauthorised = exc.code
    finally:
        adapter.terminate()
        adapter.wait()
        log.close()
        stub.stop()
    call = json.loads((base / "records" / "transport" / "call-001.json").read_text("utf-8"))
    calls = sorted(p.name for p in (base / "records" / "transport").glob("call-*.json"))
    return plan_reply, repeat, unauthorised, call, calls, stub


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-src", required=True)
    parser.add_argument("--pack-dir", required=True, type=Path)
    parser.add_argument("--synthetic-server", required=True, type=Path)
    args = parser.parse_args()

    spec = importlib.util.spec_from_file_location("synthetic_server", args.synthetic_server)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    work = Path(tempfile.mkdtemp(prefix="cp5105-chain-transport."))
    step_1 = json.loads((args.pack_dir / "scripted-replies.json").read_text("utf-8"))["steps"][0]
    content = json.dumps(step_1)

    plan, repeat, unauthorised, call, calls, stub = run_case(
        args, module, work, "ok", {"mode": "ok", "content": content})
    model = call["step"]["model"]
    report("one step through the local-http transport",
           plan.get("next") == "subgraph" and [op["id"] for op in plan["ops"]] == ["s1_feb_ohlc"]
           and model["mode"] == "local_http" and model["ok"] is True
           and model["raw_text"] == content and model["finish_reason"] == "stop"
           and model["prompt_tokens"] == 11 and model["completion_tokens"] == 7
           and call["seed"] == 7 and call["step"]["outcome"] == "emitted",
           "plan %s, model record %s" % (
               [op["id"] for op in plan.get("ops", [])],
               {k: model[k] for k in ("mode", "ok", "finish_reason", "prompt_tokens",
                                      "completion_tokens", "latency_ms")}))
    report("a repeated request is answered from the record",
           repeat == plan and stub.requests["chat"] == 1 and calls == ["call-001.json"],
           "stub saw %d chat request(s), adapter kept %s" % (stub.requests["chat"], calls))
    report("a wrong bearer is refused", unauthorised == 401, "HTTP %s" % unauthorised)

    plan, _repeat, _unauth, call, _calls, stub = run_case(
        args, module, work, "bad-json", {"mode": "chat_bad_json"})
    report("a reply that is not JSON stops the trajectory",
           plan == {"next": "STOP"} and call["adapter_stop_reason"] == "step_parse_failure"
           and call["step"]["model"]["ok"] is False and stub.requests["chat"] == 1,
           "plan %s, stop %s (%s), stub chat requests %d" % (
               plan, call["adapter_stop_reason"], call["adapter_stop_detail"],
               stub.requests["chat"]))

    plan, _repeat, _unauth, call, _calls, stub = run_case(
        args, module, work, "http-503", {"mode": "chat_5xx"})
    report("a failed model call stops the trajectory",
           plan == {"next": "STOP"} and call["adapter_stop_reason"] == "generation_failure"
           and stub.requests["chat"] == 1,
           "plan %s, stop %s (%s), stub chat requests %d" % (
               plan, call["adapter_stop_reason"], call["adapter_stop_detail"],
               stub.requests["chat"]))
    print("CHAIN_TRANSPORT_CHECK_OK (work dir %s)" % work)


if __name__ == "__main__":
    main()
