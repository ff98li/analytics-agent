"""Shared alpha-rename normalization for workflow graphs.

This is the single trusted normalization used by both the static validator
and the scorer (plan r2 section 4.6-r2, amended by r3 section 1 for the
typed five-channel edge multiset).  The renamable domain is op node ids
only, renamed consistently across the five reference channels:
``ops[*].id``, ``ops[*].inputs[*]``, ``data_spec.params[*].node``,
``prompt.format_kwargs`` values, ``aggregate_table[*].node`` and
``outputs[*].ref``.  Workflow names, workflow input names, declared output
names and every non-reference payload field are catalog-fixed and always
compared exactly.

All functions here are pure: they operate on plain JSON-shaped mappings
and never read the registry, the scope or candidate metadata.  Malformed
shapes raise payload-free ``ValueError`` messages that public
validation/scoring boundaries convert into structured results.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from analytics_agent.catalog.canonical import canonical_sha256

REFERENCE_PLACEHOLDER = "__phase2_reference__"


def intrinsic_content(op: Any) -> dict[str, Any]:
    """Return the payload of *op* with identity and references removed.

    ``id`` and ``inputs`` are removed and the three in-payload reference
    fields (``data_spec.params[*].node``, ``prompt.format_kwargs`` values,
    ``aggregate_table[*].node``) are replaced by
    :data:`REFERENCE_PLACEHOLDER`.  Everything substantive — SQL text,
    modes, labels, paths, messages, config, ``prompt.template``,
    ``structural_outputs`` — is preserved, so two nodes match iff their
    intrinsic digests are equal, independent of consistent node renaming.
    """

    if not isinstance(op, dict):
        raise ValueError("op is not a mapping")
    intrinsic = copy.deepcopy(dict(op))
    intrinsic.pop("id", None)
    intrinsic.pop("inputs", None)
    data_spec = intrinsic.get("data_spec")
    if isinstance(data_spec, dict):
        params = data_spec.get("params")
        if isinstance(params, list):
            for param in params:
                if isinstance(param, dict) and "node" in param:
                    param["node"] = REFERENCE_PLACEHOLDER
    prompt = intrinsic.get("prompt")
    if isinstance(prompt, dict):
        format_kwargs = prompt.get("format_kwargs")
        if isinstance(format_kwargs, dict):
            prompt["format_kwargs"] = {
                key: REFERENCE_PLACEHOLDER for key in format_kwargs
            }
    aggregate_table = intrinsic.get("aggregate_table")
    if isinstance(aggregate_table, list):
        for row in aggregate_table:
            if isinstance(row, dict) and "node" in row:
                row["node"] = REFERENCE_PLACEHOLDER
    return intrinsic


def intrinsic_digest(op: Any) -> str:
    """Return the canonical SHA-256 digest of the op's intrinsic content."""

    return canonical_sha256(intrinsic_content(op))


@dataclass
class MatchResult:
    """Result of :func:`match_nodes` (validator-mode alpha matching).

    ``mapping`` is a partial bijection candidate id -> expected id.
    ``unmatched_candidate``/``unmatched_expected`` list ids with no unique
    counterpart (including ambiguous sides).  ``candidate_duplicates``
    lists candidate ids whose intrinsic content is shared with another
    candidate op; they are reported, never guessed into the mapping.
    """

    mapping: dict[str, str]
    unmatched_candidate: tuple[str, ...] = ()
    unmatched_expected: tuple[str, ...] = ()
    candidate_duplicates: tuple[str, ...] = ()


def _ordered_ids(ops: Any, side: str) -> list[str]:
    if not isinstance(ops, list):
        raise ValueError(f"{side} ops is not a list")
    ids: list[str] = []
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            raise ValueError(f"{side} op at index {index} is not a mapping")
        op_id = op.get("id")
        if not isinstance(op_id, str) or not op_id:
            raise ValueError(f"{side} op at index {index} has no string id")
        if op_id in ids:
            raise ValueError(f"{side} op id is duplicated")
        ids.append(op_id)
    return ids


def match_nodes(candidate_ops: Any, expected_ops: Any) -> MatchResult:
    """Match candidate ops to expected ops by exact intrinsic equality.

    Expected-side uniqueness is guaranteed for registry-validated templates
    by ``validate_registry()`` probe renders; if a caller nevertheless
    supplies duplicated expected intrinsics, the match fails closed on
    both sides instead of guessing.  Candidate duplicates are reported in
    ``candidate_duplicates`` and excluded from the mapping.
    """

    candidate_ids = _ordered_ids(candidate_ops, "candidate")
    expected_ids = _ordered_ids(expected_ops, "expected")

    candidate_groups: dict[str, list[str]] = {}
    for op_id, op in zip(candidate_ids, candidate_ops):
        candidate_groups.setdefault(intrinsic_digest(op), []).append(op_id)
    expected_groups: dict[str, list[str]] = {}
    for op_id, op in zip(expected_ids, expected_ops):
        expected_groups.setdefault(intrinsic_digest(op), []).append(op_id)

    mapping: dict[str, str] = {}
    for digest, candidate_group in candidate_groups.items():
        if len(candidate_group) > 1:
            continue
        expected_group = expected_groups.get(digest)
        if not expected_group or len(expected_group) > 1:
            continue
        mapping[candidate_group[0]] = expected_group[0]

    duplicates: set[str] = set()
    for group in candidate_groups.values():
        if len(group) > 1:
            duplicates.update(group)

    matched_candidate = set(mapping)
    matched_expected = set(mapping.values())
    return MatchResult(
        mapping=mapping,
        unmatched_candidate=tuple(
            op_id for op_id in candidate_ids if op_id not in matched_candidate
        ),
        unmatched_expected=tuple(
            op_id for op_id in expected_ids if op_id not in matched_expected
        ),
        candidate_duplicates=tuple(
            op_id for op_id in candidate_ids if op_id in duplicates
        ),
    )


def rewrite_workflow(workflow: Any, mapping: Mapping[str, str]) -> dict[str, Any]:
    """Rewrite the five reference channels of *workflow* through *mapping*.

    *mapping* maps candidate node ids to expected node ids.  References to
    workflow input names and any unmapped id are left unchanged; the
    caller's canonical byte comparison catches them.  The input workflow is
    deep-copied first and never mutated.
    """

    if not isinstance(workflow, dict):
        raise ValueError("workflow is not a mapping")
    if not isinstance(mapping, Mapping):
        raise ValueError("mapping is not a mapping")

    # The renamable domain is op node ids only; workflow input names are
    # catalog-fixed, so references to them are never rewritten even if a
    # mapping key collides.  Genuine input-name mismatches are caught by
    # the caller's canonical byte comparison.
    input_names = frozenset(workflow.get("inputs", {}) or ())

    def rewrite_ref(ref: Any) -> Any:
        if isinstance(ref, str) and ref in mapping and ref not in input_names:
            return mapping[ref]
        return ref

    rewritten = copy.deepcopy(dict(workflow))
    ops = rewritten.get("ops")
    if isinstance(ops, list):
        for op in ops:
            if not isinstance(op, dict):
                continue
            if "id" in op:
                op["id"] = rewrite_ref(op["id"])
            inputs = op.get("inputs")
            if isinstance(inputs, list):
                op["inputs"] = [rewrite_ref(ref) for ref in inputs]
            data_spec = op.get("data_spec")
            if isinstance(data_spec, dict):
                params = data_spec.get("params")
                if isinstance(params, list):
                    for param in params:
                        if isinstance(param, dict) and "node" in param:
                            param["node"] = rewrite_ref(param["node"])
            prompt = op.get("prompt")
            if isinstance(prompt, dict):
                format_kwargs = prompt.get("format_kwargs")
                if isinstance(format_kwargs, dict):
                    prompt["format_kwargs"] = {
                        key: rewrite_ref(value)
                        for key, value in format_kwargs.items()
                    }
            aggregate_table = op.get("aggregate_table")
            if isinstance(aggregate_table, list):
                for row in aggregate_table:
                    if isinstance(row, dict) and "node" in row:
                        row["node"] = rewrite_ref(row["node"])
    outputs = rewritten.get("outputs")
    if isinstance(outputs, list):
        for entry in outputs:
            if isinstance(entry, dict) and "ref" in entry:
                entry["ref"] = rewrite_ref(entry["ref"])
    return rewritten


def typed_edges(
    workflow: Any, node_keys: Mapping[str, tuple]
) -> tuple[tuple[str, ...], ...]:
    """Return the typed labelled five-channel edge multiset (plan r3 §1).

    Edge kinds, in workflow order: ``("input", dst_key, src_key)`` per
    ``ops[*].inputs`` entry; ``("param", dst_key, label, src_key)`` per
    ``data_spec.params[]`` entry; ``("fmt", dst_key, key, src_key)`` per
    ``prompt.format_kwargs`` item; ``("agg", dst_key, label, src_key)`` per
    ``aggregate_table[]`` row; ``("output", node_key, name)`` per declared
    output.  Duplicate references appear with multiplicity.

    Keys come from *node_keys* (node id -> role key).  Workflow input names
    key ``("input", name)`` with catalog-fixed exact matching; any other
    reference keys ``("unknown_ref", name)`` so a tampered or dangling
    reference can never collide with a legitimate node or input key.
    """

    if not isinstance(workflow, dict):
        raise ValueError("workflow is not a mapping")
    if not isinstance(node_keys, Mapping):
        raise ValueError("node_keys is not a mapping")
    inputs_field = workflow.get("inputs")
    if not isinstance(inputs_field, dict):
        raise ValueError("workflow inputs is not a mapping")
    input_names = frozenset(inputs_field)

    def node_key(op_id: Any) -> tuple:
        if not isinstance(op_id, str) or not op_id:
            raise ValueError("op id is not a string")
        if op_id not in node_keys:
            raise ValueError("op id missing from node_keys")
        return node_keys[op_id]

    def ref_key(ref: Any, channel: str) -> tuple:
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"non-string reference in {channel}")
        if ref in node_keys:
            return node_keys[ref]
        if ref in input_names:
            return ("input", ref)
        return ("unknown_ref", ref)

    edges: list[tuple[str, ...]] = []
    ops = workflow.get("ops")
    if not isinstance(ops, list):
        raise ValueError("workflow ops is not a list")
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("op is not a mapping")
        dst = node_key(op.get("id"))
        inputs = op.get("inputs")
        if inputs is not None:
            if not isinstance(inputs, list):
                raise ValueError("op inputs is not a list")
            for ref in inputs:
                edges.append(("input", dst, ref_key(ref, "ops.inputs")))
        data_spec = op.get("data_spec")
        if data_spec is not None:
            if not isinstance(data_spec, dict):
                raise ValueError("data_spec is not a mapping")
            params = data_spec.get("params")
            if params is not None:
                if not isinstance(params, list):
                    raise ValueError("data_spec.params is not a list")
                for param in params:
                    if not isinstance(param, dict):
                        raise ValueError("param is not a mapping")
                    label = param.get("label")
                    if not isinstance(label, str) or not label:
                        raise ValueError("param label is not a string")
                    edges.append(
                        (
                            "param",
                            dst,
                            label,
                            ref_key(param.get("node"), "data_spec.params.node"),
                        )
                    )
        prompt = op.get("prompt")
        if prompt is not None:
            if not isinstance(prompt, dict):
                raise ValueError("prompt is not a mapping")
            format_kwargs = prompt.get("format_kwargs")
            if format_kwargs is not None:
                if not isinstance(format_kwargs, dict):
                    raise ValueError("prompt.format_kwargs is not a mapping")
                for key, value in format_kwargs.items():
                    if not isinstance(key, str) or not key:
                        raise ValueError("format_kwargs key is not a string")
                    edges.append(
                        (
                            "fmt",
                            dst,
                            key,
                            ref_key(value, "prompt.format_kwargs"),
                        )
                    )
        aggregate_table = op.get("aggregate_table")
        if aggregate_table is not None:
            if not isinstance(aggregate_table, list):
                raise ValueError("aggregate_table is not a list")
            for row in aggregate_table:
                if not isinstance(row, dict):
                    raise ValueError("aggregate row is not a mapping")
                label = row.get("label")
                if not isinstance(label, str) or not label:
                    raise ValueError("aggregate label is not a string")
                edges.append(
                    (
                        "agg",
                        dst,
                        label,
                        ref_key(row.get("node"), "aggregate_table.node"),
                    )
                )
    outputs = workflow.get("outputs")
    if outputs is not None:
        if not isinstance(outputs, list):
            raise ValueError("workflow outputs is not a list")
        for entry in outputs:
            if not isinstance(entry, dict):
                raise ValueError("output entry is not a mapping")
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("output name is not a string")
            edges.append(
                ("output", ref_key(entry.get("ref"), "outputs.ref"), name)
            )
    return tuple(edges)