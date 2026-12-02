"""Planner endpoint for Lumilake's ``driver.api`` (release chain1).

Lumilake calls ``POST /t/<trajectory>/v1/chat/completions`` once before the
first round and once after every executed round.  Each call advances one
trajectory by one step: build the step prompt, obtain one reply (one model
call through the product's local-http transport, or the next scripted
reply), validate it, compile it and answer with a subgraph of inline
DataRetrievalOps.  Every refusal on the way answers ``{"next": "STOP"}`` and
records why.

A reply is never changed.  With ``--max-rewrites`` above 0 (release chain3) a
reply that is not a strict JSON object, or that fails the step contract or the
graph validation, is sent back inside the same planner call: the step's two
messages unchanged, the refused reply as the assistant's message and one
repair message with what the validator reported.  Only the latest refused
reply travels.  No rewrite is asked when the reply source gave no usable text,
when the model chose clarify or reject in a valid step, when the compiler
refuses, when the rewrite equals the reply it replaces or (release chain7) any
earlier reply of the step, when the request would
pass the prompt limits, or later than ``--rewrite-start-limit`` seconds into
the planner call.  Lumilake still gets one answer per call.

The first reply of a step is asked with the trajectory's seed.  A rewrite is
asked with the same seed, or with ``--rewrite-seed`` when that is given
(release chain4); every reply records the seed it was asked with.

Lumilake fails the parent job on a failed round or a rejected subgraph and
then never calls again, so the adapter's records alone cannot tell how a
trajectory ended; the run script decides that from Lumilake's job records.

Single-threaded on purpose: the local-http transport's deadline guard needs
the main thread, and trajectories run one after another.

Release chain9: ``--memory off`` (the default) is chain7's adapter; no store is
opened, the module analytics_agent.chain.memory is not imported and no record
gains a key.  ``--memory on --memory-store FILE`` opens the store once at
start-up, before the HTTP server exists, chooses at most one worked example
per trajectory (analytics_agent.chain.memory.open_and_choose), closes the store
and writes the choices to <record dir>/memory.json.  Every step of a trajectory
with an example then carries one line ``worked_example: ...`` in its user
message, which a rewrite of the step resends unchanged; the call and trajectory
records say which block stood in which request.  On line L the five
``--memory-ranker*`` options name a ranking process instead of the store's own
ranking: ``open_and_choose`` then makes one call of it per privacy scope, and
``memory.json`` records the process and its calls.  They are all or none, only
with ``--memory on``, and absent when no ranker is asked for (the parser
namespace of a command line without them is the one of 5b08376).
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import http.server
import json
import math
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
from analytics_agent.inference.base import InferenceMessage, InferenceRequest

from analytics_agent.chain.diagnose import diagnose
from analytics_agent.chain.prompt import (
    PROMPT_VERSION,
    REPAIR_VERSION,
    build_chain_prompt,
    build_repair_message,
    build_rewrite_prompt,
    chain_state,
    messages_sha256,
    repair_issue_lines,
    repair_parse_line,
)
from analytics_agent.chain.sqlcompile import (
    COMPILER_VERSION,
    ROW_CAP,
    ChainRelation,
    CompileRefused,
    PhysicalBinding,
    compile_prompt_view,
    compile_relation,
    execution_plan,
)
from analytics_agent.chain.step import (
    STEP_BUDGET,
    TEXT_OPS,
    Materialized,
    step_context,
    validate_step,
)
from analytics_agent.chain.textnode import TEXT_MODES, TEXT_NODE_VERSION, plan_text_node

MAX_BODY_BYTES = 1 << 20
MAX_ROOTS = 16
# 16384 tokens of context minus 8192 for the reply, at about four bytes a token.
MAX_PROMPT_BYTES = 30 * 1024
# A rewrite request is also held to an estimate in tokens: the same 16384 minus
# 8192, less a margin of 64.
MAX_REWRITE_PROMPT_TOKENS = 16384 - 8192 - 64
# Two in releases chain3 and chain4, four since chain5: a step has at most five replies.
MAX_REWRITES = 4
# No rewrite starts later than this into one planner call. With the 300 s
# deadline of one model call the call ends within 840 s, below the 900 s
# Lumilake waits (chain-trajectory.yaml); test-stack-scripts.sh pins the sum.
REWRITE_START_LIMIT_SECONDS = 540.0
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
PARSE_PHASES = ("body_parse", "content_parse")
# Replies with a text that is not a strict JSON object; only these two failures
# of the reply source can be sent back.
REWRITABLE_PARSE_CODES = ("CONTENT_PARSE_FAILURE", "CONTENT_NOT_OBJECT")
NODES_HEADER = "AVAILABLE NODES (existing, immutable, reference by id):"
OBSERVATION_LEAD = "Here is the observation from the last round."
_ROWS_RE = re.compile(r"^rows=(\d+)$", re.M)
_TRAJECTORY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_PATH_RE = re.compile(r"^/t/([a-z0-9][a-z0-9_-]{0,31})/v1/chat/completions$")
# Release chain9. The same names as analytics_agent.chain.memory.MEMORY_MODES,
# written out so that mode off never imports that module.
MEMORY_MODE_NAMES = ("off", "on")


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
    # Release chain12: only a --thinking adapter writes these.
    thinking: bool = False
    reasoning_text: str | None = None
    reasoning_state: str | None = None

    def record(self) -> dict[str, Any]:
        record = {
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
        if self.thinking:
            record["reasoning_text"] = self.reasoning_text
            record["reasoning_state"] = self.reasoning_state
        return record


REASONING_TEXT_BYTES = 64 * 1024


def _reasoning_from_wire(raw: Any) -> tuple[str | None, str]:
    """(text, state) of reasoning in a recorded response, state present/absent/unreadable.

    Only the raw wire bytes are read: dynamic/ and inference/ are unchanged.
    A cut or unparsable capture is unreadable; a parsed message with neither
    reasoning field is absent. The text is kept up to 64 KiB of UTF-8.
    """
    if raw is None or not isinstance(getattr(raw, "wire_b64", None), str):
        return None, "unreadable"
    if getattr(raw, "wire_capture_truncated", False):
        return None, "unreadable"
    try:
        wire = base64.b64decode(raw.wire_b64, validate=True)
        body = json.loads(wire.decode("utf-8"))
        message = body["choices"][0]["message"]
    except Exception:
        return None, "unreadable"
    if not isinstance(message, dict):
        return None, "unreadable"
    found = False
    bad = False
    value = None
    encoded = None
    for key in ("reasoning", "reasoning_content"):
        if key not in message:
            continue
        found = True
        candidate = message.get(key)
        if candidate is None:
            continue
        if isinstance(candidate, str):
            try:
                encoded = candidate.encode("utf-8")[:REASONING_TEXT_BYTES]
            except UnicodeError:
                bad = True
                continue
            value = candidate
            break
        bad = True
    if not found:
        return None, "absent"
    if value is None:
        return (None, "unreadable") if bad else (None, "absent")
    return encoded.decode("utf-8", "ignore"), "present"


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

    def __init__(self, adapter: Any, temperature: float, max_tokens: int,
                 thinking: bool = False) -> None:
        self._adapter = adapter
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._thinking = thinking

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
                              latency_ms=int((time.monotonic() - started) * 1000),
                              thinking=self._thinking, reasoning_text=None,
                              reasoning_state="unreadable" if self._thinking else None)
        except Exception as exc:  # the transport's own contract failed
            return ModelReply("local_http", False,
                              error_code=f"ATTEMPT_INVALID:{type(exc).__name__}",
                              latency_ms=int((time.monotonic() - started) * 1000),
                              thinking=self._thinking, reasoning_text=None,
                              reasoning_state="unreadable" if self._thinking else None)
        elapsed = int((time.monotonic() - started) * 1000)
        trace = attempt.trace
        raw = attempt.raw_observation
        reasoning_text = reasoning_state = None
        if self._thinking:
            try:
                reasoning_text, reasoning_state = _reasoning_from_wire(raw)
            except Exception:
                reasoning_text, reasoning_state = None, "unreadable"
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
            thinking=self._thinking,
            reasoning_text=reasoning_text,
            reasoning_state=reasoning_state,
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


def _message_bytes(messages: list[InferenceMessage]) -> int:
    return sum(len(m.content.encode("utf-8")) for m in messages)


def _parse_refusal_line(error_code: str, text: str) -> str | None:
    """The repair line for a reply the transport could not read as a JSON
    object, or None when the recorded text does not bear the failure out.

    The transport keeps the error code only, so the text is parsed once more
    here: for the strict parser's own reason (it quotes nothing), and because
    the transport also reports a deadline that fires while it parses as a
    parse failure. A text that parses after all was not refused for its
    content and is not sent back. The reply itself is never changed.
    """

    try:
        value = loads_strict(text)
    except CanonicalizationError as exc:
        if error_code == "CONTENT_PARSE_FAILURE":
            return repair_parse_line(error_code, exc.reason)
        return None
    if error_code == "CONTENT_NOT_OBJECT" and not isinstance(value, dict):
        return repair_parse_line(error_code)
    return None


def _rewrite_token_estimate(
    first_model: dict[str, Any], reply: ModelReply, repair: str, thinking: bool = False
) -> int | None:
    """Prompt tokens of a rewrite: the step's first request as vLLM counted it,
    the refused reply as vLLM counted it, and the repair message at three
    bytes a token. None when a count is missing; the byte limit still holds.
    With thinking the reply is counted by the text sent back, not by
    completion_tokens, which includes the reasoning."""

    prompt_tokens = first_model.get("prompt_tokens")
    if thinking:
        if type(prompt_tokens) is not int or not isinstance(reply.raw_text, str):
            return None
        try:
            reply_tokens = math.ceil(len(reply.raw_text.encode("utf-8")) / 3)
        except UnicodeError:
            return None
    else:
        if type(prompt_tokens) is not int or type(reply.completion_tokens) is not int:
            return None
        reply_tokens = reply.completion_tokens
    return prompt_tokens + reply_tokens + math.ceil(len(repair.encode("utf-8")) / 3)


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
        max_rewrites: int = 0,
        rewrite_start_limit: float = REWRITE_START_LIMIT_SECONDS,
        rewrite_seed: int | None = None,
        monotonic: Any = time.monotonic,
        text_mode: str = "off",
        text_model: str | None = None,
        text_url_base: str | None = None,
        memory_mode: str = "off",
        memory_choices: dict[str, Any] | None = None,
        thinking: bool = False,
    ) -> None:
        if memory_mode not in MEMORY_MODE_NAMES:
            raise ValueError(f"memory_mode must be one of {', '.join(MEMORY_MODE_NAMES)}")
        if memory_mode == "off" and memory_choices is not None:
            raise ValueError("memory_mode off takes no memory_choices")
        if memory_mode == "on" and memory_choices is None:
            raise ValueError("memory_mode on needs memory_choices")
        if not 0 <= max_rewrites <= MAX_REWRITES:
            raise ValueError(f"max_rewrites must be 0..{MAX_REWRITES}")
        if rewrite_seed is not None and (type(rewrite_seed) is not int or rewrite_seed < 0):
            raise ValueError("rewrite_seed must be a non-negative integer or None")
        if text_mode not in TEXT_MODES:
            raise ValueError(f"text_mode must be one of {', '.join(TEXT_MODES)}")
        if text_mode in ("view", "engine") and not text_model:
            raise ValueError(f"text_mode {text_mode} needs text_model")
        if text_mode == "engine" and not text_url_base:
            raise ValueError("text_mode engine needs text_url_base")
        self.pack = pack
        self.trajectories = trajectories
        self.record_dir = record_dir
        self.step_budget = step_budget
        self.max_rewrites = max_rewrites
        self.rewrite_start_limit = rewrite_start_limit
        # None: a rewrite is asked with the trajectory's seed, as in chain3.
        self.rewrite_seed = rewrite_seed
        # Release chain8: off answers as chain7; view and engine add the final
        # step's text node (analytics_agent.chain.textnode).
        self.text_mode = text_mode
        self.text_model = text_model
        self.text_url_base = text_url_base
        # Release chain9: memory on imports the memory module here and only here.
        self.memory_mode = memory_mode
        self.thinking = thinking
        self.memory_choices: dict[str, Any] = {}
        if memory_mode == "on":
            from analytics_agent.chain import memory as memory_module

            self._memory = memory_module
            self.memory_choices = dict(memory_choices or {})
        self._clock = clock
        self._monotonic = monotonic
        self._call_started = monotonic()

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

    def _choice(self, trajectory: Trajectory) -> Any:
        """Memory on only: the trajectory's choice, or "no example" (NOT_CHOSEN)."""

        return (self.memory_choices.get(trajectory.trajectory_id)
                or self._memory.MemoryChoice.missing(trajectory.trajectory_id))

    def _summary(self, trajectory: Trajectory) -> dict[str, Any]:
        summary = self._summary_off(trajectory)
        if self.memory_mode == "on":
            for entry, step in zip(summary["steps"], trajectory.steps):
                memory = step.get("memory") or {}
                entry["memory"] = {key: memory.get(key) for key in (
                    "status", "shown_step", "block_sha256", "added_bytes")}
            summary["memory"] = self._choice(trajectory).record()
        return summary

    def _summary_off(self, trajectory: Trajectory) -> dict[str, Any]:
        summary = {
            "trajectory_id": trajectory.trajectory_id,
            "case_id": trajectory.case.case_id,
            "seed": trajectory.seed,
            "mode": trajectory.mode,
            "prompt_version": PROMPT_VERSION,
            "compiler_version": COMPILER_VERSION,
            "step_budget": self.step_budget,
            "max_rewrites": self.max_rewrites,
            "rewrite_start_limit_seconds": self.rewrite_start_limit,
            "rewrite_seed": self.rewrite_seed,
            "repair_version": REPAIR_VERSION,
            "planner_calls": trajectory.calls,
            "steps": [
                {
                    **{key: step.get(key) for key in (
                        "step_index", "kind", "outcome", "issue_codes", "op_ids",
                        "observed", "observed_rows", "rewrite_stop")},
                    "attempts": len(step.get("attempts") or []),
                }
                for step in trajectory.steps
            ],
            "adapter_stop_reason": trajectory.stop_reason,
            "adapter_stop_detail": trajectory.stop_detail,
        }
        if self.thinking:
            summary["thinking"] = True
        return summary

    # -- protocol --------------------------------------------------------
    def handle(self, trajectory_id: str, body: dict[str, Any], raw_body: bytes) -> str:
        self._call_started = self._monotonic()
        trajectory = self.trajectories[trajectory_id]
        digest = hashlib.sha256(raw_body).hexdigest()
        if digest in trajectory.replies:
            # A repeated request is answered from the record, never by a
            # second model call.
            return trajectory.replies[digest]
        trajectory.calls += 1
        call: dict[str, Any] = {
            "call": trajectory.calls,
            "received_at": self._clock(STAMP_FORMAT),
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
            if record.get("attempts"):
                # What the last attempt ended as is what the step ended as.
                record["attempts"][-1]["outcome"] = reason
            return self._stop(trajectory, reason, detail)

        context = step_context(self.pack.context, trajectory.materialized)
        state = chain_state(step_index, trajectory.prior, self.step_budget)
        block = None
        if self.memory_mode == "on":
            # Set before the byte check, so a step refused for its size still
            # names its block.
            block, record["memory"] = self._memory.block_for_step(
                self._choice(trajectory), step_index)
        if block is None:
            first = build_chain_prompt(trajectory.case, context, state)
        else:
            first = build_chain_prompt(trajectory.case, context, state, worked_example=block)
        # The step's prompt keys describe the first request; a rewrite adds two
        # messages to it, which its own attempt entry records.
        record["prompt"] = [{"role": m.role, "content": m.content} for m in first]
        record["prompt_sha256"] = messages_sha256(first)
        record["prompt_bytes"] = _message_bytes(first)
        record["attempts"] = []
        record["rewrite_stop"] = None
        if record["prompt_bytes"] > MAX_PROMPT_BYTES:
            return refuse("prompt_budget_exceeded", f"{record['prompt_bytes']} bytes")

        messages = first
        added: list[InferenceMessage] = []
        replaced_text: str | None = None
        while True:
            # The first reply is asked with the trajectory's seed, a rewrite
            # with --rewrite-seed when one is given.
            seed = trajectory.seed
            if record["attempts"] and self.rewrite_seed is not None:
                seed = self.rewrite_seed
            attempt: dict[str, Any] = {
                "attempt": len(record["attempts"]) + 1,
                "seed": seed,
                "requested_at": self._clock(STAMP_FORMAT),
                "prompt_sha256": messages_sha256(messages),
                "prompt_bytes": _message_bytes(messages),
                "added_messages": [{"role": m.role, "content": m.content} for m in added],
            }
            if self.memory_mode == "on":
                attempt["memory_block_sha256"] = record["memory"]["block_sha256"]
            record["attempts"].append(attempt)
            # The step's reply keys describe the last attempt only, so nothing
            # of an earlier one may stay while this one is under way.
            for key in ("model", "candidate", "validation", "reason"):
                record.pop(key, None)
            record["kind"] = None
            record["issue_codes"] = []
            call["state"] = "reply_requested"
            self._write_call(trajectory, call)
            self._write(trajectory, "trajectory.json", self._summary(trajectory))
            # Stamped again after the two writes: the summary pairs this moment
            # with the model server's request log.
            attempt["requested_at"] = self._clock(STAMP_FORMAT)
            reply = trajectory.source.reply(step_index, messages, seed)
            record["model"] = attempt["model"] = reply.record()

            validation = None
            report: list[str] | None = None  # what a rewrite would be told
            detail: str | None = None
            if not reply.ok or reply.content is None:
                verdict = ("step_parse_failure" if reply.phase in PARSE_PHASES
                           else "generation_failure")
                detail = reply.error_code
                if reply.raw_text and reply.error_code in REWRITABLE_PARSE_CODES:
                    line = _parse_refusal_line(reply.error_code, reply.raw_text)
                    if line is not None:
                        report = [line]
                        attempt["refusal_code"] = reply.error_code
            else:
                record["candidate"] = attempt["candidate"] = reply.content
                validation = validate_step(
                    reply.content, trajectory.case, context,
                    step_index=step_index, step_budget=self.step_budget,
                )
                record["kind"] = attempt["kind"] = validation.kind
                record["issue_codes"] = validation.issue_codes()
                attempt["issue_codes"] = list(record["issue_codes"])
                record["validation"] = attempt["validation"] = {
                    "valid": validation.valid,
                    "layer": validation.layer,
                    "issues": [i.model_dump(mode="python") for i in validation.issues],
                    "contract_errors": [dict(e) for e in validation.contract_errors],
                    "contract_error_count": validation.contract_error_count,
                }
                if not validation.valid:
                    verdict = ("step_parse_failure" if validation.layer == "contract"
                               else "step_invalid")
                    detail = ",".join(record["issue_codes"][:8])
                    report = repair_issue_lines(
                        validation.issues, validation.contract_errors,
                        validation.contract_error_count,
                        details=diagnose(validation.issues, validation.step,
                                         trajectory.case, context))
                    attempt["refusal_code"] = (record["issue_codes"] or [None])[0]
                elif validation.kind in ("clarify", "reject"):
                    verdict = f"model_{validation.kind}"
                    record["reason"] = validation.step.reason
                else:
                    verdict = "accepted"
            if not reply.raw_text:
                report = None  # nothing to send back as the assistant's message
            attempt["verdict"] = verdict
            attempt["report"] = report
            if verdict == "accepted":
                break

            # Refused. Ask again only for the three kinds that carry a report,
            # and only within the limits; otherwise this attempt decides the step.
            rewrite: list[InferenceMessage] | None = None
            # The reply texts of this step's earlier attempts, oldest first.
            earlier_texts = [entry["model"]["raw_text"] for entry in record["attempts"][:-1]]
            if report is None:
                stop = "not_rewritable"
            elif len(record["attempts"]) > self.max_rewrites:
                stop = "limit"
            elif replaced_text is not None and reply.raw_text == replaced_text:
                # The next request would equal this one: the same messages, and
                # the same seed, since every rewrite of a step is asked with one.
                stop = "identical"
            elif reply.raw_text in earlier_texts[:-1]:
                # Release chain7: a repeat of an earlier reply that is not the one
                # just before. The next request would equal a request already
                # made (the same two first messages, the same refused reply, the
                # same repair message, the same rewrite seed), so its reply is
                # already known.
                stop = "repeat"
                attempt["repeat_of"] = earlier_texts.index(reply.raw_text) + 1
            else:
                repair = build_repair_message(report)
                rewrite = build_rewrite_prompt(first, reply.raw_text, repair)
                estimate = _rewrite_token_estimate(
                    record["attempts"][0]["model"], reply, repair,
                    thinking=self.thinking)
                attempt["rewrite_request"] = {
                    "prompt_bytes": _message_bytes(rewrite),
                    "prompt_tokens_estimate": estimate,
                }
                if attempt["rewrite_request"]["prompt_bytes"] > MAX_PROMPT_BYTES:
                    stop = "prompt_bytes"
                elif estimate is not None and estimate > MAX_REWRITE_PROMPT_TOKENS:
                    stop = "prompt_tokens"
                elif self._monotonic() - self._call_started > self.rewrite_start_limit:
                    stop = "time"
                else:
                    stop = None
            if stop is not None or rewrite is None:
                record["rewrite_stop"] = stop
                return refuse(verdict, detail)
            attempt["outcome"] = verdict  # refused, and asked again
            replaced_text = reply.raw_text
            added = rewrite[2:]
            messages = rewrite

        assert validation is not None and validation.step is not None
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
        record["attempts"][-1]["outcome"] = "emitted"
        trajectory.op_ids.extend(record["op_ids"])
        if validation.kind == "continue":
            relation = validation.materialized
            trajectory.materialized.append(relation)
            trajectory.relations[relation.table] = ChainRelation(
                relation.table, list(step.nodes), relation.from_node, validation.schemas
            )
        if (self.text_mode != "off" and validation.kind == "final"
                and any(node.op in TEXT_OPS for node in step.nodes)):
            # The text node's ops come after the roots and never enter
            # record["execution"], record["compiled"] or record["op_ids"].
            try:
                plan = plan_text_node(
                    step, split, roots,
                    step_index=step_index,
                    seed=trajectory.seed,
                    used_op_ids=list(trajectory.op_ids),
                    compile_view=lambda node_id: compile_prompt_view(
                        step.nodes, node_id, validation.schemas,
                        self.pack.binding, trajectory.relations),
                    mode=self.text_mode,
                    model=self.text_model,
                    url_base=self.text_url_base,
                    trajectory_id=trajectory.trajectory_id,
                )
            except Exception as exc:
                # A fault here must not fail the planner call: the step is
                # answered as without a text node.
                record["text_node"] = {
                    "version": TEXT_NODE_VERSION, "mode": self.text_mode,
                    "status": "not_executed", "reason": "TEXT_INTERNAL_ERROR",
                    "detail": type(exc).__name__, "emitted_op_ids": [],
                }
                return {"next": "subgraph", "ops": ops}
            record["text_node"] = plan.record
            ops.extend(plan.ops)
            trajectory.op_ids.extend(plan.record["emitted_op_ids"])
            if plan.export:
                return {"next": "subgraph", "ops": ops, "export": plan.export}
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
                       temperature: float, max_tokens: int,
                       thinking: bool = False) -> LocalHttpReplies:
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
    return LocalHttpReplies(adapter, temperature, max_tokens, thinking=thinking)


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


def build_parser() -> argparse.ArgumentParser:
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
    parser.add_argument("--max-rewrites", type=int, default=0,
                        help=f"rewrites of a refused step within one planner call, 0..{MAX_REWRITES}")
    parser.add_argument("--rewrite-start-limit", type=float,
                        default=REWRITE_START_LIMIT_SECONDS, metavar="SECONDS",
                        help="no rewrite starts later than this into a planner call")
    parser.add_argument("--rewrite-seed", type=int, default=None, metavar="SEED",
                        help="seed of every rewrite; without it a rewrite is asked with "
                             "the trajectory's seed")
    parser.add_argument("--text-mode", choices=TEXT_MODES, default="off",
                        help="the final step's text node: off (as chain7), view (adds the "
                             "prompt view), engine (adds the view and an LLMChatOp)")
    parser.add_argument("--text-model", metavar="NAME",
                        help="model name of the text request (view and engine)")
    parser.add_argument("--text-url-base", metavar="URL",
                        help="base of the text request URL (engine); the trajectory id and "
                             "/engine/v1/chat/completions are appended")
    parser.add_argument("--memory", choices=MEMORY_MODE_NAMES, default="off",
                        help="off (as chain7): no store is opened and the prompt is unchanged; "
                             "on: one worked example per trajectory from --memory-store")
    parser.add_argument("--memory-store", type=Path, metavar="FILE",
                        help="the SQLite memory store read at start-up (memory on only)")
    # Release chain10, Part A: only a demonstration with the case's structure.
    parser.add_argument("--memory-same-structure", action="store_true",
                        default=argparse.SUPPRESS,
                        help="only a worked example with the case's structure (memory on only)")
    # Release chain9, line L: a ranking process names the pool's ranking instead
    # of the store.  default=SUPPRESS keeps vars(args) of a command line without
    # a ranker byte-identical to 5b08376's (design 3.6); read them with getattr.
    parser.add_argument("--memory-ranker", metavar="NAME", default=argparse.SUPPRESS,
                        help="name of the ranking process (memory on only; with the four below)")
    parser.add_argument("--memory-ranker-python", metavar="FILE", default=argparse.SUPPRESS,
                        help="the interpreter that runs the ranking script")
    parser.add_argument("--memory-ranker-script", metavar="FILE", default=argparse.SUPPRESS,
                        help="the ranking script, one file")
    parser.add_argument("--thinking", action="store_true", default=argparse.SUPPRESS,
                        help="count a refused reply by its text and keep its reasoning (release chain12)")
    parser.add_argument("--memory-ranker-workdir", metavar="DIR", default=argparse.SUPPRESS,
                        help="a directory the ranking process may write into")
    parser.add_argument("--memory-ranker-option", metavar="KEY=VALUE", action="append",
                        default=argparse.SUPPRESS,
                        help="an option for the ranking script, repeatable")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not 0 <= args.max_rewrites <= MAX_REWRITES:
        parser.error(f"--max-rewrites must be 0..{MAX_REWRITES}")
    if not args.rewrite_start_limit >= 0:
        parser.error("--rewrite-start-limit must not be negative")
    if args.rewrite_seed is not None and args.rewrite_seed < 0:
        parser.error("--rewrite-seed must not be negative")
    if args.text_mode in ("view", "engine") and not args.text_model:
        parser.error(f"--text-mode {args.text_mode} needs --text-model")
    if args.text_mode == "engine" and not args.text_url_base:
        parser.error("--text-mode engine needs --text-url-base")
    if args.memory == "on" and args.memory_store is None:
        parser.error("--memory on needs --memory-store")
    if args.memory != "on" and args.memory_store is not None:
        parser.error("--memory-store needs --memory on")
    same_structure = bool(getattr(args, "memory_same_structure", False))
    if same_structure and args.memory != "on":
        parser.error("--memory-same-structure needs --memory on")
    # The ranking process (release chain9, line L).  These five options are all
    # or none, and only with --memory on; absent, no attribute exists at all.
    ranker_name = getattr(args, "memory_ranker", None)
    ranker_python = getattr(args, "memory_ranker_python", None)
    ranker_script = getattr(args, "memory_ranker_script", None)
    ranker_workdir = getattr(args, "memory_ranker_workdir", None)
    ranker_options = getattr(args, "memory_ranker_option", None)
    ranker_given = [value is not None for value in
                    (ranker_name, ranker_python, ranker_script, ranker_workdir)]
    if any(ranker_given) and not all(ranker_given):
        parser.error("--memory-ranker, --memory-ranker-python, --memory-ranker-script and "
                     "--memory-ranker-workdir go together")
    if ranker_name is not None and args.memory != "on":
        parser.error("--memory-ranker needs --memory on")
    if ranker_options is not None and ranker_name is None:
        parser.error("--memory-ranker-option needs --memory-ranker")
    ranker = None
    if ranker_name is not None:
        from analytics_agent.chain.memory import RankerSpec

        option_values: dict[str, str] = {}
        for text in ranker_options or []:
            key, separator, value = text.partition("=")
            if not separator or not key:
                parser.error(f"--memory-ranker-option {text!r} is not KEY=VALUE")
            if key in option_values:
                parser.error(f"--memory-ranker-option {key} given twice")
            option_values[key] = value
        try:
            ranker = RankerSpec(ranker_name, ranker_python, ranker_script,
                                option_values, ranker_workdir)
        except ValueError as exc:
            parser.error(f"--memory-ranker invalid: {exc}")
    token = args.token_file.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        parser.error("the token file must hold a bearer of at least 32 characters")
    pack = Pack.load(args.pack_dir)
    model_source = None
    if args.local_http_config is not None or args.serving_manifest is not None:
        if args.local_http_config is None or args.serving_manifest is None:
            parser.error("--local-http-config and --serving-manifest go together")
        model_source = _local_http_source(
            args.local_http_config, args.serving_manifest, args.temperature, args.max_tokens,
            thinking=getattr(args, "thinking", False))
    specs = loads_strict(args.trajectories.read_text(encoding="utf-8"))["trajectories"]
    trajectories = build_trajectories(pack, specs, args.trajectories.parent, model_source)
    args.record_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    memory: dict[str, Any] = {}
    memory_note = ""
    if args.memory == "on":
        # Release chain9: the store is opened, read and closed here, on the main
        # thread, before the HTTP server exists. open_and_choose never raises.
        from analytics_agent.chain.memory import open_and_choose, write_memory_start

        start = open_and_choose(
            args.memory_store, context=pack.context, pack_cases=pack.cases,
            pack_dir=args.pack_dir,
            cases_by_trajectory={tid: t.case for tid, t in trajectories.items()},
            ranker=ranker, same_structure=same_structure)
        write_memory_start(args.record_dir, start)
        for line in start.lines():
            print(line, flush=True)
        memory = {"memory_mode": "on", "memory_choices": dict(start.choices)}
        chosen = sum(1 for choice in start.choices.values() if choice.status == "chosen")
        memory_note = f", memory on: {chosen} of {len(trajectories)} trajectories with an example"
    engine = Engine(pack, trajectories, args.record_dir, max_rewrites=args.max_rewrites,
                    rewrite_start_limit=args.rewrite_start_limit,
                    rewrite_seed=args.rewrite_seed, text_mode=args.text_mode,
                    text_model=args.text_model, text_url_base=args.text_url_base, **memory,
                    thinking=getattr(args, "thinking", False))
    server = _Server(engine, token)
    port = server.server_address[1]
    temporary = args.port_file.with_name(args.port_file.name + ".tmp")
    temporary.write_text(f"{port}\n", encoding="utf-8")
    os.replace(temporary, args.port_file)
    seed_note = "" if args.rewrite_seed is None else f", rewrite seed {args.rewrite_seed}"
    print(f"chain-adapter listening on 127.0.0.1:{port} for {len(trajectories)} "
          f"trajectories, max rewrites {args.max_rewrites}{seed_note}{memory_note}", flush=True)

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
