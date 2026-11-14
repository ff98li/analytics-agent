"""The final step's text node as engine ops (release chain8).

A final step whose summarize node reads one execution root gets, in mode
``view``, one more retrieval: the prompt view ``s<k>_v1`` of that root (the
first rows of the final relation, long text cells cut).  In mode ``engine`` it
also gets an ``LLMChatOp`` ``s<k>_t1`` over the view, and the view is exported
so that the round's child result keeps it.  The guards below decide whether a
text node is executed; a refusal leaves the plan exactly as without a text
node and only records why.

Nothing here touches the step's compiled roots: the caller's records of the
roots stay as in mode ``off``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from analytics_agent.chain.sqlcompile import (
    VIEW_CELL_CHARS,
    VIEW_ROWS,
    CompiledRelation,
    CompileRefused,
)
from analytics_agent.chain.step import TEXT_OPS

TEXT_NODE_VERSION = "chain8-text-node/v1"
TEXT_MODES = ("off", "view", "engine")
TEXT_TEMPERATURE = 0.7
TEXT_MAX_TOKENS = 1024
TEXT_TIMEOUT_SECONDS = 180.0
TEXT_CHAT_TEMPLATE_KWARGS = {"enable_thinking": False}
# At most this many ops in one round (chain-trajectory.yaml).
TEXT_MAX_ROUND_OPS = 16
# An instruction that is one token could be read as an op id by the engine or
# as a column or step label by the worker, so it is not sent.
TEXT_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def escape_braces(text: str) -> str:
    """Double every brace: the worker runs str.format_map on every message."""

    return text.replace("{", "{{").replace("}", "}}")


class _SafeDict(dict):
    """A copy of the worker's mapping (graph_templates.py): unknown keys stay."""

    def __missing__(self, key):  # type: ignore[override]
        return "{" + key + "}"


@dataclass
class TextNodePlan:
    ops: list[dict[str, Any]] = field(default_factory=list)
    export: list[str] = field(default_factory=list)
    record: dict[str, Any] = field(default_factory=dict)


def _dump(model: Any) -> Any:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json", by_alias=True)
    return model


def plan_text_node(
    step: Any,
    split: dict[str, list[str]],
    roots: list[tuple[str, str]],
    *,
    step_index: int,
    seed: int,
    used_op_ids: list[str],
    compile_view: Callable[[str], CompiledRelation],
    mode: str,
    model: str,
    url_base: str | None,
    trajectory_id: str,
) -> TextNodePlan:
    """The ops of a final step's text node, or none with the reason.

    ``roots`` holds the step's (op id, node id) pairs; ``compile_view`` gives
    the prompt view of one root node.  Guards run in a fixed order; the first
    that fails decides the reason.  A record field is filled once the guards
    have reached the point where it is known; the rest stay null, except
    ``emitted_op_ids`` (always a list) and the fixed ``version``, ``mode``,
    ``view_row_limit`` and ``view_cell_chars``.
    """

    if mode not in ("view", "engine"):
        raise ValueError(f"text node mode must be view or engine, not {mode!r}")
    record: dict[str, Any] = {
        "version": TEXT_NODE_VERSION, "mode": mode, "status": "not_executed",
        "reason": None, "detail": None, "node_id": None, "op": None,
        "input_node": None, "input_op_id": None, "view_op_id": None, "text_op_id": None,
        "emitted_op_ids": [], "view_sql": None, "view_row_limit": VIEW_ROWS,
        "view_cell_chars": VIEW_CELL_CHARS, "instruction": None,
        "instruction_sha256": None, "system_content": None, "output_fields": None,
        "outputs": None, "request": None, "url": None, "timeout_sec": None,
    }

    def refuse(reason: str, detail: str | None = None) -> TextNodePlan:
        record["reason"] = reason
        record["detail"] = detail
        return TextNodePlan(ops=[], export=[], record=record)

    text_nodes = [node for node in step.nodes if node.op in TEXT_OPS]
    if len(text_nodes) != 1:
        return refuse("TEXT_NODE_COUNT", f"{len(text_nodes)} text nodes")
    node = text_nodes[0]
    record["node_id"] = node.node_id
    record["op"] = node.op
    if node.op != "summarize":
        return refuse("TEXT_NOT_SUMMARIZE", node.op)
    instruction = node.params.instruction
    record["instruction"] = instruction
    record["instruction_sha256"] = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
    record["output_fields"] = [_dump(item) for item in node.params.output_fields]
    record["outputs"] = [_dump(output) for output in step.outputs
                         if output.from_node == node.node_id]
    if len(node.inputs) != 1:
        return refuse("TEXT_INPUT_COUNT", f"{len(node.inputs)} inputs")
    input_node = node.inputs[0]
    record["input_node"] = input_node
    if input_node not in split["roots"]:
        return refuse("TEXT_INPUT_NOT_ROOT", input_node)
    input_op_id = {node_id: op_id for op_id, node_id in roots}[input_node]
    record["input_op_id"] = input_op_id
    if TEXT_IDENTIFIER_RE.match(instruction.strip()):
        return refuse("TEXT_INSTRUCTION_IDENTIFIER")
    system_content = escape_braces(instruction)
    if system_content.format_map(_SafeDict()) != instruction:
        return refuse("TEXT_BRACE_UNSAFE")
    record["system_content"] = system_content
    if len(roots) + 2 > TEXT_MAX_ROUND_OPS:
        return refuse("TEXT_NODE_BUDGET", f"{len(roots)} roots")
    view_op_id = f"s{step_index}_v1"
    text_op_id = f"s{step_index}_t1"
    record["view_op_id"] = view_op_id
    record["text_op_id"] = text_op_id
    taken = set(used_op_ids) | {op_id for op_id, _ in roots}
    collided = [op_id for op_id in (view_op_id, text_op_id) if op_id in taken]
    if collided:
        return refuse("TEXT_ID_COLLISION", ",".join(collided))
    try:
        view = compile_view(input_node)
    except CompileRefused as exc:
        return refuse("TEXT_VIEW_REFUSED", exc.code)
    record["view_sql"] = view.sql

    request = {
        "model": model,
        "temperature": TEXT_TEMPERATURE,
        "seed": seed,
        "max_tokens": TEXT_MAX_TOKENS,
        "chat_template_kwargs": dict(TEXT_CHAT_TEMPLATE_KWARGS),
    }
    ops: list[dict[str, Any]] = [{
        "id": view_op_id,
        "op": "DataRetrievalOp",
        "inputs": [],
        "data_spec": {
            "type": "lumid",
            "mode": "sql",
            "output_format": "jsonl",
            "template": view.sql_template,
        },
    }]
    export: list[str] = []
    url = None
    if mode == "engine":
        url = f"{url_base}/{trajectory_id}/engine/v1/chat/completions"
        ops.append({
            "id": text_op_id,
            "op": "LLMChatOp",
            "inputs": [view_op_id],
            "messages": [
                {"role": "system", "content": system_content},
                {"role": "user", "content": view_op_id},
            ],
            "config": {
                **request,
                "api": {"url": url, "timeout_sec": TEXT_TIMEOUT_SECONDS},
            },
        })
        export = [view_op_id]
    record["status"] = "emitted"
    record["emitted_op_ids"] = [op["id"] for op in ops]
    record["request"] = request
    record["url"] = url
    record["timeout_sec"] = TEXT_TIMEOUT_SECONDS
    return TextNodePlan(ops=ops, export=export, record=record)


__all__ = [
    "TEXT_CHAT_TEMPLATE_KWARGS",
    "TEXT_IDENTIFIER_RE",
    "TEXT_MAX_ROUND_OPS",
    "TEXT_MAX_TOKENS",
    "TEXT_MODES",
    "TEXT_NODE_VERSION",
    "TEXT_TEMPERATURE",
    "TEXT_TIMEOUT_SECONDS",
    "TextNodePlan",
    "escape_braces",
    "plan_text_node",
]
