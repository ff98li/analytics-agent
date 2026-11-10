"""Planner endpoint for Lumilake's ``driver.api`` (release chain1).

Lumilake calls ``POST /t/<trajectory>/v1/chat/completions`` once before the
first round and once after every executed round.  Each call advances one
trajectory by one step: build the step prompt, obtain one reply (one model
call through the product's local-http transport, or the next scripted
reply), validate it, compile it and answer with a subgraph of inline
DataRetrievalOps.  Every refusal on the way answers ``{"next": "STOP"}`` and
records why; nothing is repaired or retried.

Lumilake fails the parent job on a failed round or a rejected subgraph and
then never calls again, so the adapter's records alone cannot tell how a
trajectory ended; the run script decides that from Lumilake's job records.

Single-threaded on purpose: the local-http transport's deadline guard needs
the main thread, and trajectories run one after another.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import http.server
import json
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from analytics_agent.catalog.canonical import CanonicalizationError, loads_strict
from analytics_agent.dynamic.models import ContextPackage, GenerationInput
from analytics_agent.inference.base import InferenceRequest

from analytics_agent.chain.prompt import (
    PROMPT_VERSION,
    build_chain_prompt,
    chain_state,
    messages_sha256,
)
from analytics_agent.chain.sqlcompile import (
    COMPILER_VERSION,
    ROW_CAP,
    ChainRelation,
    CompileRefused,
    PhysicalBinding,
    compile_relation,
    execution_plan,
)
from analytics_agent.chain.step import (
    STEP_BUDGET,
    Materialized,
    step_context,
    validate_step,
)

MAX_BODY_BYTES = 1 << 20
MAX_ROOTS = 16
# 16384 tokens of context minus 8192 for the reply, at about four bytes a token.
MAX_PROMPT_BYTES = 30 * 1024
NODES_HEADER = "AVAILABLE NODES (existing, immutable, reference by id):"
OBSERVATION_LEAD = "Here is the observation from the last round."
_ROWS_RE = re.compile(r"^rows=(\d+)$", re.M)
_TRAJECTORY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_PATH_RE = re.compile(r"^/t/([a-z0-9][a-z0-9_-]{0,31})/v1/chat/completions$")


@dataclass
class ModelReply:
    mode: str
    ok: bool
    content: dict[str, Any] | None = None
    raw_text: str | None = None
    error_code: str | None = None
    phase: str | None = None
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "error_code": self.error_code,
            "phase": self.phase,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "finish_reason": self.finish_reason,
            "raw_text": self.raw_text,
        }


class ReplySource(Protocol):
    def reply(self, step_index: int, messages: list[Any], seed: int) -> ModelReply: ...


class ScriptedReplies:
    """Fixed step plans in order; no model is called."""

    def __init__(self, steps: list[Any]) -> None:
        self._steps = copy.deepcopy(steps)

    def reply(self, step_index: int, messages: list[Any], seed: int) -> ModelReply:
        if step_index > len(self._steps):
            return ModelReply("scripted", False, error_code="SCRIPT_EXHAUSTED",
                              phase="scripted")
        content = copy.deepcopy(self._steps[step_index - 1])
        if not isinstance(content, dict):
            return ModelReply("scripted", False, error_code="CONTENT_NOT_OBJECT",
                              phase="content_parse", raw_text=json.dumps(content))
        return ModelReply("scripted", True, content=content,
                          raw_text=json.dumps(content, ensure_ascii=False))


class LocalHttpReplies:
    """One call per step through the product's local-http transport."""

    def __init__(self, adapter: Any, temperature: float, max_tokens: int) -> None:
        self._adapter = adapter
        self._temperature = temperature
        self._max_tokens = max_tokens

    def reply(self, step_index: int, messages: list[Any], seed: int) -> ModelReply:
        from analytics_agent.inference.local_http import LocalHttpTransportError

        request = InferenceRequest(
            messages=messages,
            response_schema={"type": "object"},
            seed=seed,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
        )
        started = time.monotonic()
        try:
            attempt = self._adapter.generate_with_trace(request)
        except LocalHttpTransportError as exc:
            return ModelReply("local_http", False, error_code=exc.code, phase=exc.phase,
                              latency_ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:  # the transport's own contract failed
            return ModelReply("local_http", False,
                              error_code=f"ATTEMPT_INVALID:{type(exc).__name__}",
                              latency_ms=int((time.monotonic() - started) * 1000))
        elapsed = int((time.monotonic() - started) * 1000)
        trace = attempt.trace
        raw = attempt.raw_observation
        reply = ModelReply(
            "local_http",
            bool(attempt.ok),
            raw_text=raw.content_text if raw is not None else None,
            error_code=attempt.error_code,
            phase=attempt.phase,
            latency_ms=elapsed,
            prompt_tokens=trace.prompt_tokens,
            completion_tokens=trace.completion_tokens,
            finish_reason=trace.finish_reason,
        )
        if attempt.ok and attempt.result is not None:
            content = attempt.result.content
            if isinstance(content, dict):
                reply.content = copy.deepcopy(content)
            else:
                reply.ok = False
                reply.error_code = "CONTENT_NOT_OBJECT"
                reply.phase = "content_parse"
        return reply


@dataclass
class Pack:
    context: ContextPackage
    cases: dict[str, GenerationInput]
    binding: PhysicalBinding

    @classmethod
    def load(cls, directory: Path) -> "Pack":
        def read(name: str) -> Any:
            return loads_strict((directory / name).read_text(encoding="utf-8"))

        context = ContextPackage.model_validate(read("context.json"))
        cases: dict[str, GenerationInput] = {}
        for raw in read("cases.json")["cases"] + [read("scripted-case.json")]:
            case = GenerationInput.model_validate(raw)
            if case.context_ref != context.context_id:
                raise ValueError(f"case {case.case_id} names another context")
            cases[case.case_id] = case
        binding = PhysicalBinding.from_dict(read("physical-binding.json"))
        return cls(context=context, cases=cases, binding=binding)


@dataclass
class Trajectory:
    trajectory_id: str
    case: GenerationInput
    seed: int
    mode: str
    source: ReplySource
    calls: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    materialized: list[Materialized] = field(default_factory=list)
    relations: dict[str, ChainRelation] = field(default_factory=dict)
    prior: list[dict[str, Any]] = field(default_factory=list)
    op_ids: list[str] = field(default_factory=list)
    stop_reason: str | None = None
    stop_detail: str | None = None
    replies: dict[str, str] = field(default_factory=dict)


def available_nodes(body: dict[str, Any]) -> list[str] | None:
    for message in body.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        lines = content.splitlines()
        for index, line in enumerate(lines):
            if line.strip() == NODES_HEADER and index + 1 < len(lines):
                return [n.strip() for n in lines[index + 1].split(",") if n.strip()]
    return None


def last_observation(body: dict[str, Any]) -> str | None:
    """Lumilake's observation text of the round it just ran, verbatim."""

    for message in body.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.startswith(OBSERVATION_LEAD):
            head, separator, tail = content.partition("\n\n")
            return tail if separator else ""
    return None


class Engine:
    """Trajectory logic without HTTP; one planner call in, one plan text out."""

    def __init__(
        self,
        pack: Pack,
        trajectories: dict[str, Trajectory],
        record_dir: Path,
        *,
        step_budget: int = STEP_BUDGET,
        clock: Any = time.strftime,
    ) -> None:
        self.pack = pack
        self.trajectories = trajectories
        self.record_dir = record_dir
        self.step_budget = step_budget
        self._clock = clock

    # -- records ---------------------------------------------------------
    def _write(self, trajectory: Trajectory, name: str, payload: dict[str, Any]) -> None:
        directory = self.record_dir / trajectory.trajectory_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / name
        temporary = directory / (name + ".tmp")
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                  "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, path)

    def _summary(self, trajectory: Trajectory) -> dict[str, Any]:
        return {
            "trajectory_id": trajectory.trajectory_id,
            "case_id": trajectory.case.case_id,
            "seed": trajectory.seed,
            "mode": trajectory.mode,
            "prompt_version": PROMPT_VERSION,
            "compiler_version": COMPILER_VERSION,
            "step_budget": self.step_budget,
            "planner_calls": trajectory.calls,
            "steps": [
                {key: step.get(key) for key in (
                    "step_index", "kind", "outcome", "issue_codes", "op_ids",
                    "observed", "observed_rows")}
                for step in trajectory.steps
            ],
            "adapter_stop_reason": trajectory.stop_reason,
            "adapter_stop_detail": trajectory.stop_detail,
        }

    # -- protocol --------------------------------------------------------
    def handle(self, trajectory_id: str, body: dict[str, Any], raw_body: bytes) -> str:
        trajectory = self.trajectories[trajectory_id]
        digest = hashlib.sha256(raw_body).hexdigest()
        if digest in trajectory.replies:
            # A repeated request is answered from the record, never by a
            # second model call.
            return trajectory.replies[digest]
        trajectory.calls += 1
        call: dict[str, Any] = {
            "call": trajectory.calls,
            "received_at": self._clock("%Y-%m-%dT%H:%M:%S%z"),
            "trajectory_id": trajectory_id,
            "case_id": trajectory.case.case_id,
            "seed": trajectory.seed,
            "request_sha256": digest,
            "request": body,
            "available_nodes": available_nodes(body),
            "observation": last_observation(body),
            "state": "received",
            "step": None,
        }
        # The call is on disk before anything can interrupt it; it is written
        # again just before the reply source is asked and when it is answered.
        self._write_call(trajectory, call)
        plan = self._advance(trajectory, call)
        text = json.dumps(plan, ensure_ascii=False)
        call["state"] = "answered"
        call["reply"] = plan
        call["adapter_stop_reason"] = trajectory.stop_reason
        call["adapter_stop_detail"] = trajectory.stop_detail
        trajectory.replies[digest] = text
        self._write_call(trajectory, call)
        self._write(trajectory, "trajectory.json", self._summary(trajectory))
        return text

    def _write_call(self, trajectory: Trajectory, call: dict[str, Any]) -> None:
        self._write(trajectory, f"call-{call['call']:03d}.json", call)

    def _stop(self, trajectory: Trajectory, reason: str, detail: str | None = None) -> dict[str, Any]:
        if trajectory.stop_reason is None:
            trajectory.stop_reason = reason
            trajectory.stop_detail = detail
        return {"next": "STOP"}

    def _advance(self, trajectory: Trajectory, call: dict[str, Any]) -> dict[str, Any]:
        if trajectory.stop_reason is not None:
            return {"next": "STOP"}
        observation = call["observation"]
        nodes = call["available_nodes"]
        if trajectory.steps:
            previous = trajectory.steps[-1]
            if observation is None or nodes is None or any(
                op_id not in nodes for op_id in previous["op_ids"]
            ):
                return self._stop(trajectory, "protocol_mismatch",
                                  "the call does not follow the last emitted step")
            match = _ROWS_RE.search(observation)
            previous["observed"] = True
            previous["observation"] = observation
            previous["observed_rows"] = int(match.group(1)) if match else None
            if previous["kind"] == "final":
                return self._stop(trajectory, "final")
            if previous["observed_rows"] is not None and previous["observed_rows"] > ROW_CAP:
                return self._stop(trajectory, "row_cap_exceeded",
                                  f"step {previous['step_index']} returned more than {ROW_CAP} rows")
            relation = trajectory.materialized[-1]
            trajectory.prior.append({
                "step": relation.step_index,
                "table": relation.table,
                "from_node": relation.from_node,
                "observation": observation,
            })
        elif observation is not None:
            return self._stop(trajectory, "protocol_mismatch",
                              "an observation arrived before any step was emitted")
        step_index = len(trajectory.steps) + 1
        if step_index > self.step_budget:
            return self._stop(trajectory, "step_budget_exhausted")
        return self._step(trajectory, call, step_index)

    def _step(self, trajectory: Trajectory, call: dict[str, Any], step_index: int) -> dict[str, Any]:
        record: dict[str, Any] = {
            "step_index": step_index, "kind": None, "outcome": None,
            "issue_codes": [], "op_ids": [], "observed": False, "observed_rows": None,
        }
        call["step"] = record
        trajectory.steps.append(record)

        def refuse(reason: str, detail: str | None = None) -> dict[str, Any]:
            record["outcome"] = reason
            return self._stop(trajectory, reason, detail)

        context = step_context(self.pack.context, trajectory.materialized)
        state = chain_state(step_index, trajectory.prior, self.step_budget)
        messages = build_chain_prompt(trajectory.case, context, state)
        record["prompt"] = [{"role": m.role, "content": m.content} for m in messages]
        record["prompt_sha256"] = messages_sha256(messages)
        record["prompt_bytes"] = sum(len(m.content.encode("utf-8")) for m in messages)
        if record["prompt_bytes"] > MAX_PROMPT_BYTES:
            return refuse("prompt_budget_exceeded", f"{record['prompt_bytes']} bytes")

        call["state"] = "reply_requested"
        self._write_call(trajectory, call)
        self._write(trajectory, "trajectory.json", self._summary(trajectory))
        reply = trajectory.source.reply(step_index, messages, trajectory.seed)
        record["model"] = reply.record()
        if not reply.ok or reply.content is None:
            parse_phases = {"body_parse", "content_parse"}
            reason = "step_parse_failure" if reply.phase in parse_phases else "generation_failure"
            return refuse(reason, reply.error_code)
        record["candidate"] = reply.content

        validation = validate_step(
            reply.content, trajectory.case, context,
            step_index=step_index, step_budget=self.step_budget,
        )
        record["kind"] = validation.kind
        record["issue_codes"] = validation.issue_codes()
        record["validation"] = {
            "valid": validation.valid,
            "layer": validation.layer,
            "issues": [i.model_dump(mode="python") for i in validation.issues],
        }
        if not validation.valid:
            reason = "step_parse_failure" if validation.layer == "contract" else "step_invalid"
            return refuse(reason, ",".join(record["issue_codes"][:8]))
        if validation.kind in ("clarify", "reject"):
            record["reason"] = validation.step.reason
            return refuse(f"model_{validation.kind}")

        step = validation.step
        if validation.kind == "continue":
            relation = validation.materialized
            roots = [(f"s{step_index}_{relation.name}", relation.from_node)]
            split = {"roots": [relation.from_node], "not_run": [],
                     "downstream_of_text_node": []}
        else:
            split = execution_plan(step.nodes, step.outputs)
            roots = [(f"s{step_index}_r{n}", node_id)
                     for n, node_id in enumerate(split["roots"], start=1)]
        record["execution"] = split
        if not roots:
            return refuse("compile_refused", "NO_EXECUTION_ROOT")
        if len(roots) > MAX_ROOTS:
            return refuse("compile_refused", "TOO_MANY_ROOTS")
        if any(op_id in trajectory.op_ids for op_id, _ in roots):
            return refuse("compile_refused", "OP_ID_REUSED")

        compiled = []
        ops = []
        try:
            for op_id, node_id in roots:
                relation_sql = compile_relation(
                    step.nodes, node_id, validation.schemas,
                    self.pack.binding, trajectory.relations,
                )
                compiled.append({
                    "op_id": op_id, "node_id": node_id, "sql": relation_sql.sql,
                    "columns": relation_sql.columns, "order": relation_sql.order,
                    "ctes": relation_sql.ctes,
                })
                ops.append({
                    "id": op_id,
                    "op": "DataRetrievalOp",
                    "inputs": [],
                    "data_spec": {
                        "type": "lumid",
                        "mode": "sql",
                        "output_format": "jsonl",
                        "template": relation_sql.sql_template,
                    },
                })
        except CompileRefused as exc:
            record["compile_refused"] = {"code": exc.code, "detail": exc.detail}
            return refuse("compile_refused", exc.code)
        record["compiled"] = compiled
        record["op_ids"] = [op_id for op_id, _ in roots]
        record["outcome"] = "emitted"
        trajectory.op_ids.extend(record["op_ids"])
        if validation.kind == "continue":
            relation = validation.materialized
            trajectory.materialized.append(relation)
            trajectory.relations[relation.table] = ChainRelation(
                relation.table, list(step.nodes), relation.from_node, validation.schemas
            )
        return {"next": "subgraph", "ops": ops}


class _Server(http.server.HTTPServer):
    def __init__(self, engine: Engine, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.engine = engine
        self.expected_authorization = f"Bearer {token}".encode("utf-8")


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 30
    server_version = "chain-adapter"
    sys_version = ""

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        server: _Server = self.server  # type: ignore[assignment]
        header = (self.headers.get("Authorization") or "").encode("utf-8")
        if not hmac.compare_digest(header, server.expected_authorization):
            self._reply(401, {"error": "missing or wrong bearer"})
            return
        match = _PATH_RE.match(self.path)
        if match is None or match.group(1) not in server.engine.trajectories:
            self._reply(404, {"error": "unknown trajectory or path"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._reply(413, {"error": "missing or oversized body"})
            return
        raw = self.rfile.read(length)
        try:
            body = loads_strict(raw.decode("utf-8"))
        except (UnicodeDecodeError, CanonicalizationError, ValueError):
            self._reply(422, {"error": "body is not strict JSON"})
            return
        if not isinstance(body, dict):
            self._reply(422, {"error": "body is not a JSON object"})
            return
        try:
            text = server.engine.handle(match.group(1), body, raw)
        except Exception as exc:  # an adapter fault is a failed planner call
            sys.stderr.write(f"adapter fault: {type(exc).__name__}: {exc}\n")
            self._reply(500, {"error": f"adapter fault: {type(exc).__name__}"})
            return
        self._reply(200, {
            "id": f"chain-adapter-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", "chain-adapter"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
        })

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._reply(404, {"error": "unknown path"})

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("%s - [%s] %s\n" % (
            self.address_string(), self.log_date_time_string(), format % args))

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _local_http_source(config_path: Path, manifest_path: Path,
                       temperature: float, max_tokens: int) -> LocalHttpReplies:
    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpInferenceAdapter,
        ServingManifest,
    )

    config = LocalHttpConfig.model_validate(
        loads_strict(config_path.read_text(encoding="utf-8")))
    manifest = ServingManifest.model_validate(
        loads_strict(manifest_path.read_text(encoding="utf-8")))
    adapter = LocalHttpInferenceAdapter(config, serving_manifest=manifest, test_double=False)
    readiness = adapter.readiness()
    if readiness.state != "ready":
        raise SystemExit(f"local-http transport is not ready: {readiness.detail_code}")
    return LocalHttpReplies(adapter, temperature, max_tokens)


def build_trajectories(
    pack: Pack, specs: list[dict[str, Any]], base: Path, model_source: ReplySource | None
) -> dict[str, Trajectory]:
    trajectories: dict[str, Trajectory] = {}
    for spec in specs:
        trajectory_id = spec["id"]
        if not isinstance(trajectory_id, str) or not _TRAJECTORY_RE.match(trajectory_id):
            raise SystemExit(f"bad trajectory id {trajectory_id!r}")
        if trajectory_id in trajectories:
            raise SystemExit(f"duplicate trajectory id {trajectory_id!r}")
        case = pack.cases.get(spec["case_id"])
        if case is None:
            raise SystemExit(f"trajectory {trajectory_id}: unknown case {spec['case_id']!r}")
        mode = spec["mode"]
        if mode == "scripted":
            replies_path = base / spec["replies"]
            steps = loads_strict(replies_path.read_text(encoding="utf-8"))["steps"]
            source: ReplySource = ScriptedReplies(steps)
        elif mode == "model":
            if model_source is None:
                raise SystemExit(
                    f"trajectory {trajectory_id} needs --local-http-config and "
                    "--serving-manifest")
            source = model_source
        else:
            raise SystemExit(f"trajectory {trajectory_id}: unknown mode {mode!r}")
        seed = spec["seed"]
        if type(seed) is not int:
            raise SystemExit(f"trajectory {trajectory_id}: seed must be an integer")
        trajectories[trajectory_id] = Trajectory(trajectory_id, case, seed, mode, source)
    return trajectories


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="driver.api planner endpoint for chain trajectories")
    parser.add_argument("--pack-dir", required=True, type=Path)
    parser.add_argument("--trajectories", required=True, type=Path,
                        help='JSON: {"trajectories": [{"id", "case_id", "seed", "mode", "replies"?}]}')
    parser.add_argument("--record-dir", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--port-file", required=True, type=Path)
    parser.add_argument("--local-http-config", type=Path)
    parser.add_argument("--serving-manifest", type=Path)
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--max-tokens", type=int, default=8192)
    args = parser.parse_args(argv)

    token = args.token_file.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        parser.error("the token file must hold a bearer of at least 32 characters")
    pack = Pack.load(args.pack_dir)
    model_source = None
    if args.local_http_config is not None or args.serving_manifest is not None:
        if args.local_http_config is None or args.serving_manifest is None:
            parser.error("--local-http-config and --serving-manifest go together")
        model_source = _local_http_source(
            args.local_http_config, args.serving_manifest, args.temperature, args.max_tokens)
    specs = loads_strict(args.trajectories.read_text(encoding="utf-8"))["trajectories"]
    trajectories = build_trajectories(pack, specs, args.trajectories.parent, model_source)
    args.record_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = Engine(pack, trajectories, args.record_dir)
    server = _Server(engine, token)
    port = server.server_address[1]
    temporary = args.port_file.with_name(args.port_file.name + ".tmp")
    temporary.write_text(f"{port}\n", encoding="utf-8")
    os.replace(temporary, args.port_file)
    print(f"chain-adapter listening on 127.0.0.1:{port} for {len(trajectories)} "
          f"trajectories", flush=True)

    def stop(signum: int, frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
