"""Prompt of one chain step.

Same two-message skeleton and ``key: value`` serialization as the v1 planner
prompt, with a chain system text, the ``dynamic-chain-step/v1`` skeleton, the
compiler's fixed semantics and the chain state.  The v1 prompt builder and its
constants are read, never changed.
"""

from __future__ import annotations

import hashlib
from typing import Any

from analytics_agent.dynamic.models import ContextPackage, GenerationInput
from analytics_agent.dynamic.planner import (
    _context_description,
    _operator_vocabulary_description,
)
from analytics_agent.inference.base import InferenceMessage

from analytics_agent.chain.sqlcompile import ROW_CAP
from analytics_agent.chain.step import STEP_BUDGET

PROMPT_VERSION = "dynamic-chain-planner/v2"

CHAIN_SYSTEM_INSTRUCTION = (
    "You are a workflow planner for a local lakehouse analytics agent. The "
    "request is answered by a chain of steps. In each step you read the "
    "request, the neutral schema package, the typed operator vocabulary, the "
    "allowed input literals, the required outputs and the chain state, and "
    "you reply with one step plan: a typed logical workflow DAG as strict "
    "JSON conforming to the dynamic-chain-step/v1 contract. The reply is "
    "that step plan object itself: its top-level keys are disposition, "
    "continuation, nodes, materialize, outputs, unsupported, unresolved and "
    "private_scope. Never put it under output_contract or any other outer "
    'key. A step with continuation "continue" materializes exactly one '
    "intermediate relation and binds no outputs; it is executed, and a later "
    "step reads its result only by scanning the table "
    "chain.s<step>_<name>, which the schema package and the chain state "
    "list. Each step is a new graph: node ids of earlier steps do not exist "
    "in it, so inputs may name only nodes of the same step, and every "
    'branch starts from a scan node. A step with continuation "final" '
    "materializes nothing, binds every declared output need exactly once and "
    "ends the chain. The last allowed step must be final, and a first step "
    "may already be final when no intermediate result is needed. Only use "
    "operators from the vocabulary with the exact parameter shapes "
    "described: every node's params object carries an 'op' field equal to "
    "the node's op, and aggregate measures carry their declared_type. "
    "summarize and synthesize may appear only in a final step. A value seen "
    "in an observation is not an allowed literal; to use an earlier result, "
    "scan its chain table and join it. If the request is ambiguous, reply "
    "with disposition clarify and a reason. If the request is out of policy, "
    "reply with disposition reject and a reason. Never invent tables or "
    "columns outside the schema package. Output JSON only, no prose, no code "
    "fences."
)

OUTPUT_CONTRACT_HINT = (
    "disposition generate requires non-empty nodes and a continuation; a "
    "continue step has empty outputs and exactly one materialize entry; a "
    "final step has no materialize entry and outputs binding every required "
    "output; clarify/reject carry only a reason; unsupported/unresolved "
    "lists keep representation gaps explicit; private_scope is private|local"
)

EXECUTION_SEMANTICS = [
    "The materialized relation of a continue step, and each relational input "
    "of the final step's outputs, is compiled to one read-only SQL statement "
    "and executed on the data.",
    f"A relation that returns no row ends the chain as a failure, and so does "
    f"a relation of more than {ROW_CAP} rows: filter or aggregate before "
    "materializing.",
    "Timestamps are UTC. divide is floating-point division and yields null on "
    "a zero divisor or a null operand.",
    "Text comparisons, sort keys and first/last order keys use byte order; "
    "nulls sort last.",
    "An aggregate without group_by over an empty input yields no row.",
    "Sort ties are broken by all columns in declared order. limit keeps rows "
    "in the order of a sort node that is its direct input, otherwise in that "
    "all-column order.",
    "An observation shows a few rows after result encoding: columns named "
    "date or starting with timestamp appear as epoch milliseconds (UTC), "
    "numbers keep 10 decimals, and all-digit text appears as a number. The "
    "declared column types of the chain table are unchanged and are the ones "
    "to plan with.",
]


def step_output_contract() -> dict[str, Any]:
    return {
        "schema_version": "dynamic-chain-step/v1",
        "disposition": "generate|clarify|reject",
        "continuation": "continue|final (generate only)",
        "nodes": [
            {
                "node_id": "<id pattern [a-z0-9][a-z0-9_-]{0,63}>",
                "op": "<operator>",
                "inputs": ["<upstream node_id>..."],
                "params": "<operator params carrying params.op>",
            }
        ],
        "materialize": [
            {"name": "<continue step only: [a-z][a-z0-9_]{0,23}>", "from": "<node_id>"}
        ],
        "outputs": [
            {
                "name": "<final step only: output need name>",
                "from": "<node_id>",
                "field": "<field>",
                "nullable": "<bool>",
            }
        ],
        "unsupported": ["<text>..."],
        "unresolved": ["<text>..."],
        "private_scope": "private|local",
    }


def chain_state(
    step_index: int,
    prior: list[dict[str, Any]],
    step_budget: int = STEP_BUDGET,
) -> dict[str, Any]:
    """Model-visible state: where the chain stands and what earlier steps left.

    ``prior`` holds one entry per executed step with ``step``, ``table`` and
    Lumilake's observation text for the round that ran it.  The node id that
    produced the relation is not shown: it does not exist in a later step.
    ``read_with`` is the scan node that reads the relation there.
    """

    return {
        "step_index": step_index,
        "step_budget": step_budget,
        "steps_after_this_one": step_budget - step_index,
        "must_be_final": step_index >= step_budget,
        "materialized": [
            {
                "step": entry["step"],
                "table": entry["table"],
                "read_with": {
                    "node_id": "<new id>",
                    "op": "scan",
                    "inputs": [],
                    "params": {"op": "scan", "table": entry["table"]},
                },
                "provenance": (
                    f"intermediate result computed by step {entry['step']} "
                    "on the executor's data"
                ),
                "observation": entry["observation"],
            }
            for entry in prior
        ],
    }


def build_chain_prompt(
    generation_input: GenerationInput,
    context: ContextPackage,
    state: dict[str, Any],
) -> list[InferenceMessage]:
    """Deterministic prompt of one step; ``context`` already lists chain tables."""

    vocabulary = dict(_operator_vocabulary_description())
    vocabulary["output_contract_hint"] = OUTPUT_CONTRACT_HINT
    payload = {
        "output_contract": step_output_contract(),
        "operator_vocabulary": vocabulary,
        "execution_semantics": list(EXECUTION_SEMANTICS),
        "schema_package": _context_description(context),
        "allowed_inputs": [
            {
                "name": entry.name,
                "type": entry.type,
                "binding": entry.binding.model_dump(mode="python", warnings=False),
            }
            for entry in generation_input.allowed_inputs
        ],
        "required_outputs": [
            {
                "name": need.name,
                "description": need.description,
                "format": need.format,
                "nullable": need.nullable,
            }
            for need in generation_input.output_needs
        ],
        "policy": generation_input.policy.model_dump(mode="python", warnings=False),
        "chain_state": state,
        "request": generation_input.request,
    }
    serialized = (
        "{\n" + ",\n".join(f"{key}: {value}" for key, value in payload.items()) + "\n}"
    )
    return [
        InferenceMessage(role="system", content=CHAIN_SYSTEM_INSTRUCTION),
        InferenceMessage(role="user", content=serialized),
    ]


def messages_sha256(messages: list[InferenceMessage]) -> str:
    hasher = hashlib.sha256()
    for message in messages:
        hasher.update(message.role.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(message.content.encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


__all__ = [
    "CHAIN_SYSTEM_INSTRUCTION",
    "EXECUTION_SEMANTICS",
    "OUTPUT_CONTRACT_HINT",
    "PROMPT_VERSION",
    "build_chain_prompt",
    "chain_state",
    "messages_sha256",
    "step_output_contract",
]
