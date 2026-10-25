"""B1 + B2 catalog tests: canonicalization, strict contracts, scope, URI
authority and the shared alpha-rename normalization."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from analytics_agent.catalog import (
    MAX_CANONICAL_DEPTH,
    CanonicalizationError,
    assert_json_safe,
    canonical_json_bytes,
    canonical_sha256,
    loads_strict,
    EditAction,
    TypedDraft,
    CatalogScope,
    RenderContext,
    RenderError,
    RenderedJob,
    PRIVATE_BUCKETS,
    CATALOG_MAX_COMPARE_ENTITIES,
    DEMO_SOURCES,
    normalize_entity,
    validate_scope,
    validate_private_uri,
    MatchResult,
    intrinsic_content,
    intrinsic_digest,
    match_nodes,
    rewrite_workflow,
    typed_edges,
    CATALOG_VERSION,
    catalog_hash,
    get_template,
    list_templates,
    role_key_for,
    validate_registry,
    FragmentSpec,
    RelationRule,
    RoleBinding,
    TemplateEntry,
)
from analytics_agent.models import JobSpec


def _scope(**overrides) -> CatalogScope:
    values = {
        "allowed_entities": ["AAPL", "NVDA"],
        "allowed_data_sources": list(DEMO_SOURCES),
    }
    values.update(overrides)
    return CatalogScope(**values)


def _rendered_job(active_required_sources: list[str]) -> RenderedJob:
    job_spec = JobSpec(
        request_id="p2-cat-001",
        request_fingerprint="0" * 64,
        nl_request="Compare AAPL and NVDA fundamentals.",
        disposition="generate",
        logical_plan={"template_id": "compare-v2", "edit_spec": []},
        output={
            "storage_class": "USER_PRIVATE",
            "uri": "s3://lumilake-private/runs/p2-cat-001/",
        },
        rendered_workflow={"name": "compare", "ops": [], "outputs": []},
        planner_metadata={
            "generator_id": "catalog-renderer-self-test",
            "catalog_version": "phase2-catalog/v0.1",
        },
    )
    return RenderedJob(
        job_spec=job_spec,
        catalog_version="phase2-catalog/v0.1",
        catalog_hash="0" * 64,
        draft_hash="1" * 64,
        rendered_workflow_hash="2" * 64,
        active_required_sources=active_required_sources,
    )


def _sql_op(op_id: str, inputs: list[str], sql: str) -> dict:
    return {
        "id": op_id,
        "op": "DataRetrievalOp",
        "inputs": inputs,
        "data_spec": {
            "type": "lumid",
            "mode": "sql",
            "output_format": "jsonl",
            "template": sql,
            "params": [{"label": "symbol", "node": inputs[0]}] if inputs else [],
        },
    }


def _llm_op(op_id: str, inputs: list[str], entities: list[str]) -> dict:
    return {
        "id": op_id,
        "op": "LLMChatOp",
        "inputs": inputs,
        "messages": [
            {"role": "system", "content": "catalog-owned system text"},
            {"role": "user", "content": ""},
        ],
        "config": {"model": "Qwen/Qwen3-8B", "max_tokens": 768, "temperature": 0.4, "top_p": 1},
        "prompt": {
            "template": "Compare {ref0} using the data below.\n\n{df}",
            "format_kwargs": {"ref0": inputs[0]},
        },
        "aggregate_table": [
            {"label": f"{entity}-field", "node": node, "path": f"items.table.field-{i}"}
            for i, (entity, node) in enumerate(zip(entities, inputs[1:]))
        ],
        "structural_outputs": [
            {"name": "comparison", "type": "string"},
            {"name": "confidence", "type": "number", "min": 0, "max": 1},
        ],
    }


def _compare_workflow(node_a: str, node_b: str, synth: str) -> dict:
    # Catalog-fixed payload is entity-driven (as in the real fragments):
    # SQL text, labels and paths never depend on node ids.
    return {
        "name": "nl2workflow-compare-v2",
        "inputs": {"Stock": []},
        "ops": [
            _sql_op(node_a, ["Stock"], "SELECT 1 AS f WHERE symbol = 'AAPL'"),
            _sql_op(node_b, ["Stock"], "SELECT 1 AS f WHERE symbol = 'NVDA'"),
            _llm_op(synth, ["Stock", node_a, node_b], ["AAPL", "NVDA"]),
        ],
        "outputs": [{"name": "comparison", "ref": synth}],
    }


def _renamed_ids(node_a: str, node_b: str, synth: str) -> dict:
    return {
        "Fundamentals Query AAPL": node_a,
        "Fundamentals Query NVDA": node_b,
        "Comparison Synthesis": synth,
    }


_CANONICAL_IDS = (
    "Fundamentals Query AAPL",
    "Fundamentals Query NVDA",
    "Comparison Synthesis",
)


def _canonical_compare_workflow() -> dict:
    return _compare_workflow(*_CANONICAL_IDS)


def _renamed_compare_workflow() -> dict:
    return _compare_workflow("node-a", "node-b", "node-z")


class TestNormalize:
    def test_intrinsic_content_strips_identity_and_references(self) -> None:
        workflow = _canonical_compare_workflow()
        intrinsic = intrinsic_content(workflow["ops"][0])
        assert "id" not in intrinsic
        assert "inputs" not in intrinsic
        assert intrinsic["data_spec"]["params"][0]["node"] == "__phase2_reference__"
        synth = intrinsic_content(workflow["ops"][2])
        assert synth["prompt"]["format_kwargs"] == {
            "ref0": "__phase2_reference__"
        }
        assert all(
            row["node"] == "__phase2_reference__"
            for row in synth["aggregate_table"]
        )
        assert synth["prompt"]["template"] == workflow["ops"][2]["prompt"]["template"]
        assert synth["messages"] == workflow["ops"][2]["messages"]
        assert synth["config"] == workflow["ops"][2]["config"]

    def test_intrinsic_content_is_deep_copied(self) -> None:
        workflow = _canonical_compare_workflow()
        intrinsic = intrinsic_content(workflow["ops"][0])
        intrinsic["data_spec"]["template"] = "tampered"
        assert workflow["ops"][0]["data_spec"]["template"] != "tampered"

    def test_intrinsic_content_preserves_substantive_payload(self) -> None:
        workflow = _canonical_compare_workflow()
        intrinsic = intrinsic_content(workflow["ops"][2])
        assert intrinsic["op"] == "LLMChatOp"
        assert intrinsic["structural_outputs"] == workflow["ops"][2]["structural_outputs"]
        assert intrinsic["prompt"]["template"] == "Compare {ref0} using the data below.\n\n{df}"
        assert [row["label"] for row in intrinsic["aggregate_table"]] == [
            "AAPL-field",
            "NVDA-field",
        ]
        assert [row["path"] for row in intrinsic["aggregate_table"]] == [
            "items.table.field-0",
            "items.table.field-1",
        ]

    def test_intrinsic_digest_rename_independent(self) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        for index in range(3):
            assert intrinsic_digest(canonical["ops"][index]) == intrinsic_digest(
                renamed["ops"][index]
            )

    def test_intrinsic_digest_sql_change_differs(self) -> None:
        canonical = _canonical_compare_workflow()
        tampered = copy.deepcopy(canonical)
        tampered["ops"][0]["data_spec"]["template"] = "SELECT 2 AS f"
        assert (
            intrinsic_digest(canonical["ops"][0])
            != intrinsic_digest(tampered["ops"][0])
        )

    def test_intrinsic_digest_messages_change_differs(self) -> None:
        canonical = _canonical_compare_workflow()
        tampered = copy.deepcopy(canonical)
        tampered["ops"][2]["messages"][0]["content"] = "tampered system text"
        assert (
            intrinsic_digest(canonical["ops"][2])
            != intrinsic_digest(tampered["ops"][2])
        )

    def test_intrinsic_digest_aggregate_label_change_differs(self) -> None:
        canonical = _canonical_compare_workflow()
        tampered = copy.deepcopy(canonical)
        tampered["ops"][2]["aggregate_table"][0]["label"] = "tampered-label"
        assert (
            intrinsic_digest(canonical["ops"][2])
            != intrinsic_digest(tampered["ops"][2])
        )

    def test_match_nodes_consistent_rename_full_mapping(self) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        result = match_nodes(renamed["ops"], canonical["ops"])
        assert result.mapping == {
            "node-a": "Fundamentals Query AAPL",
            "node-b": "Fundamentals Query NVDA",
            "node-z": "Comparison Synthesis",
        }
        assert result.unmatched_candidate == ()
        assert result.unmatched_expected == ()
        assert result.candidate_duplicates == ()

    def test_match_nodes_sql_tamper_unmatched(self) -> None:
        canonical = _canonical_compare_workflow()
        tampered = copy.deepcopy(canonical)
        tampered["ops"][0]["data_spec"]["template"] = "SELECT 2 AS f"
        result = match_nodes(tampered["ops"], canonical["ops"])
        assert result.mapping == {
            "Fundamentals Query NVDA": "Fundamentals Query NVDA",
            "Comparison Synthesis": "Comparison Synthesis",
        }
        assert result.unmatched_candidate == ("Fundamentals Query AAPL",)
        assert result.unmatched_expected == ("Fundamentals Query AAPL",)

    def test_match_nodes_candidate_duplicate_reported_not_guessed(self) -> None:
        canonical = _canonical_compare_workflow()
        duplicated = copy.deepcopy(canonical)
        duplicate = copy.deepcopy(duplicated["ops"][0])
        duplicate["id"] = "Fundamentals Query AAPL (copy)"
        duplicated["ops"].insert(1, duplicate)
        result = match_nodes(duplicated["ops"], canonical["ops"])
        assert result.candidate_duplicates == (
            "Fundamentals Query AAPL",
            "Fundamentals Query AAPL (copy)",
        )
        assert "Fundamentals Query AAPL" not in result.mapping
        assert "Fundamentals Query AAPL (copy)" not in result.mapping
        assert result.unmatched_candidate == (
            "Fundamentals Query AAPL",
            "Fundamentals Query AAPL (copy)",
        )

    def test_match_nodes_expected_side_ambiguity_fails_closed(self) -> None:
        canonical = _canonical_compare_workflow()
        ambiguous = copy.deepcopy(canonical)
        duplicate = copy.deepcopy(ambiguous["ops"][1])
        duplicate["id"] = "Fundamentals Query NVDA (copy)"
        ambiguous["ops"].insert(2, duplicate)
        result = match_nodes(canonical["ops"], ambiguous["ops"])
        assert "Fundamentals Query NVDA" not in result.mapping
        assert result.unmatched_candidate == ("Fundamentals Query NVDA",)
        assert result.unmatched_expected == (
            "Fundamentals Query NVDA",
            "Fundamentals Query NVDA (copy)",
        )

    def test_match_nodes_missing_expected_node_unmatched(self) -> None:
        canonical = _canonical_compare_workflow()
        trimmed = copy.deepcopy(canonical)
        trimmed["ops"] = trimmed["ops"][:2]
        result = match_nodes(canonical["ops"], trimmed["ops"])
        assert result.unmatched_candidate == ("Comparison Synthesis",)
        assert result.unmatched_expected == ()

    def test_match_nodes_empty_inputs(self) -> None:
        result = match_nodes([], [])
        assert result.mapping == {}
        assert result.unmatched_candidate == ()
        assert result.unmatched_expected == ()

    def test_rewrite_workflow_consistent_rename_equals_canonical(self) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        mapping = match_nodes(renamed["ops"], canonical["ops"]).mapping
        rewritten = rewrite_workflow(renamed, mapping)
        assert canonical_json_bytes(rewritten) == canonical_json_bytes(canonical)

    def test_rewrite_workflow_is_pure(self) -> None:
        renamed = _renamed_compare_workflow()
        before = copy.deepcopy(renamed)
        rewrite_workflow(renamed, {"node-a": "Fundamentals Query AAPL"})
        assert renamed == before

    def test_rewrite_workflow_identity_mapping(self) -> None:
        canonical = _canonical_compare_workflow()
        identity = {op_id: op_id for op_id in _CANONICAL_IDS}
        rewritten = rewrite_workflow(canonical, identity)
        assert canonical_json_bytes(rewritten) == canonical_json_bytes(canonical)

    def test_rewrite_workflow_partial_mapping_keeps_unmapped_ids(self) -> None:
        canonical = _canonical_compare_workflow()
        rewritten = rewrite_workflow(canonical, {})
        assert canonical_json_bytes(rewritten) == canonical_json_bytes(canonical)

    def test_rewrite_workflow_input_name_never_renamed(self) -> None:
        canonical = _canonical_compare_workflow()
        rewritten = rewrite_workflow(canonical, {"Stock": "Renamed Stock"})
        assert "Stock" in rewritten["inputs"]
        assert rewritten["ops"][0]["inputs"] == ["Stock"]

    def test_validator_tamper_hidden_reference_wrong_target(self) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        mapping = match_nodes(renamed["ops"], canonical["ops"]).mapping
        tampered = copy.deepcopy(renamed)
        tampered["ops"][2]["aggregate_table"][0]["node"] = "node-b"
        rewritten = rewrite_workflow(tampered, mapping)
        assert (
            canonical_json_bytes(rewritten) != canonical_json_bytes(canonical)
        )

    def test_validator_tamper_wrong_aggregate_order_is_content_mismatch(
        self,
    ) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        mapping = match_nodes(renamed["ops"], canonical["ops"]).mapping
        tampered = copy.deepcopy(renamed)
        tampered["ops"][2]["aggregate_table"] = list(
            reversed(tampered["ops"][2]["aggregate_table"])
        )
        rewritten = rewrite_workflow(tampered, mapping)
        assert (
            canonical_json_bytes(rewritten) != canonical_json_bytes(canonical)
        )

    def test_typed_edges_canonical_workflow_edge_set(self) -> None:
        canonical = _canonical_compare_workflow()
        keys = {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        edges = typed_edges(canonical, keys)
        assert edges == (
            ("input", ("Fundamentals Query AAPL",), ("input", "Stock")),
            ("param", ("Fundamentals Query AAPL",), "symbol", ("input", "Stock")),
            ("input", ("Fundamentals Query NVDA",), ("input", "Stock")),
            ("param", ("Fundamentals Query NVDA",), "symbol", ("input", "Stock")),
            ("input", ("Comparison Synthesis",), ("input", "Stock")),
            ("input", ("Comparison Synthesis",), ("Fundamentals Query AAPL",)),
            ("input", ("Comparison Synthesis",), ("Fundamentals Query NVDA",)),
            ("fmt", ("Comparison Synthesis",), "ref0", ("input", "Stock")),
            ("agg", ("Comparison Synthesis",), "AAPL-field", ("Fundamentals Query AAPL",)),
            ("agg", ("Comparison Synthesis",), "NVDA-field", ("Fundamentals Query NVDA",)),
            ("output", ("Comparison Synthesis",), "comparison"),
        )

    def test_typed_edges_consistent_rename_edge_set_unchanged(self) -> None:
        canonical = _canonical_compare_workflow()
        renamed = _renamed_compare_workflow()
        mapping = match_nodes(renamed["ops"], canonical["ops"]).mapping
        keys = {candidate_id: (mapping[candidate_id],) for candidate_id in mapping}
        assert typed_edges(renamed, keys) == typed_edges(
            canonical, {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        )

    def test_typed_edges_hidden_reference_tamper_changes_multiset(self) -> None:
        canonical = _canonical_compare_workflow()
        keys = {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        tampered = copy.deepcopy(canonical)
        tampered["ops"][2]["aggregate_table"][0]["node"] = "Fundamentals Query NVDA"
        canonical_edges = typed_edges(canonical, keys)
        tampered_edges = typed_edges(tampered, keys)
        assert tampered_edges != canonical_edges
        assert len(tampered_edges) == len(canonical_edges)
        assert (
            "agg",
            ("Comparison Synthesis",),
            "AAPL-field",
            ("Fundamentals Query NVDA",),
        ) in tampered_edges
        assert (
            "agg",
            ("Comparison Synthesis",),
            "AAPL-field",
            ("Fundamentals Query AAPL",),
        ) not in tampered_edges

    def test_typed_edges_input_and_fmt_channel_tamper(self) -> None:
        canonical = _canonical_compare_workflow()
        keys = {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        input_tampered = copy.deepcopy(canonical)
        input_tampered["ops"][2]["inputs"].remove("Fundamentals Query AAPL")
        assert typed_edges(input_tampered, keys) != typed_edges(canonical, keys)

        fmt_tampered = copy.deepcopy(canonical)
        fmt_tampered["ops"][2]["prompt"]["format_kwargs"]["ref0"] = "Nonexistent Node"
        fmt_edges = typed_edges(fmt_tampered, keys)
        assert fmt_edges != typed_edges(canonical, keys)
        assert (
            "fmt",
            ("Comparison Synthesis",),
            "ref0",
            ("unknown_ref", "Nonexistent Node"),
        ) in fmt_edges

    def test_typed_edges_param_and_output_channel_tamper(self) -> None:
        canonical = _canonical_compare_workflow()
        keys = {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        param_tampered = copy.deepcopy(canonical)
        param_tampered["ops"][0]["data_spec"]["params"][0]["node"] = "Fundamentals Query NVDA"
        assert typed_edges(param_tampered, keys) != typed_edges(canonical, keys)

        output_tampered = copy.deepcopy(canonical)
        output_tampered["outputs"][0]["ref"] = "Fundamentals Query AAPL"
        assert typed_edges(output_tampered, keys) != typed_edges(canonical, keys)

    def test_typed_edges_multiplicity_preserved(self) -> None:
        canonical = _canonical_compare_workflow()
        keys = {op_id: (op_id,) for op_id in _CANONICAL_IDS}
        duplicated = copy.deepcopy(canonical)
        duplicated["ops"][2]["inputs"].append("Fundamentals Query AAPL")
        edges = typed_edges(duplicated, keys)
        canonical_edges = typed_edges(canonical, keys)
        assert edges != canonical_edges
        assert edges.count(
            ("input", ("Comparison Synthesis",), ("Fundamentals Query AAPL",))
        ) == 2
        assert canonical_edges.count(
            ("input", ("Comparison Synthesis",), ("Fundamentals Query AAPL",))
        ) == 1

    def test_typed_edges_role_keyed_multiset_merge(self) -> None:
        canonical = _canonical_compare_workflow()
        duplicated = copy.deepcopy(canonical)
        extra = copy.deepcopy(duplicated["ops"][0])
        extra["id"] = "Fundamentals Query MSFT"
        duplicated["ops"].insert(1, extra)
        duplicated["ops"][3]["inputs"].append("Fundamentals Query MSFT")
        role_keys = {
            "Fundamentals Query AAPL": ("entity_query", "AAPL"),
            "Fundamentals Query MSFT": ("entity_query", "AAPL"),
            "Fundamentals Query NVDA": ("entity_query", "NVDA"),
            "Comparison Synthesis": ("synthesis",),
        }
        edges = typed_edges(duplicated, role_keys)
        assert edges.count(
            ("input", ("synthesis",), ("entity_query", "AAPL"))
        ) == 2

    def test_typed_edges_missing_node_key_raises_value_error(self) -> None:
        canonical = _canonical_compare_workflow()
        with pytest.raises(ValueError):
            typed_edges(canonical, {})

    def test_normalize_malformed_shapes_raise_payload_free_value_errors(
        self,
    ) -> None:
        with pytest.raises(ValueError):
            intrinsic_content("not-a-mapping")
        assert intrinsic_content({"id": "x"}) == {}
        with pytest.raises(ValueError):
            match_nodes("not-a-list", [])
        with pytest.raises(ValueError):
            match_nodes([{"op": "DataRetrievalOp"}], [])
        with pytest.raises(ValueError):
            match_nodes([{"id": "a"}, {"id": "a"}], [])
        with pytest.raises(ValueError):
            rewrite_workflow("not-a-mapping", {})
        with pytest.raises(ValueError):
            typed_edges({"ops": []}, {})
        with pytest.raises(ValueError):
            typed_edges({"inputs": {}, "ops": [{"id": "a", "inputs": "not-a-list"}]}, {"a": ("a",)})
    def test_exact_canonical_bytes_sorted_keys_compact_separators(self) -> None:
        value = {"b": 1, "a": {"y": [1, 2], "x": None}}
        assert canonical_json_bytes(value) == b'{"a":{"x":null,"y":[1,2]},"b":1}'

    def test_hash_stability_and_dict_insertion_order_independence(self) -> None:
        first = {"a": 1, "b": [1, 2, 3]}
        second = {"b": [1, 2, 3], "a": 1}
        assert canonical_json_bytes(first) == canonical_json_bytes(second)
        assert canonical_sha256(first) == canonical_sha256(second)

    def test_list_order_is_significant(self) -> None:
        assert canonical_sha256([1, 2]) != canonical_sha256([2, 1])

    def test_unicode_preserved_not_escaped(self) -> None:
        assert canonical_json_bytes({"k": "é"}) == '{"k":"é"}'.encode("utf-8")

    @pytest.mark.parametrize(
        "value",
        [
            (1, 2),
            {1, 2},
            b"bytes",
            {"k": (1,)},
            {1: "int-key"},
            {"k": b"bytes"},
            object(),
            {"k": object()},
        ],
    )
    def test_json_native_rejection(self, value: object) -> None:
        with pytest.raises(CanonicalizationError):
            assert_json_safe(value)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_nonfinite_float_rejection(self, value: float) -> None:
        with pytest.raises(CanonicalizationError):
            assert_json_safe(value)
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes({"k": value})

    def test_lone_surrogate_rejection(self) -> None:
        with pytest.raises(CanonicalizationError):
            assert_json_safe({"k": "\ud800"})

    def test_lone_surrogate_dict_key_rejection_direct(self) -> None:
        with pytest.raises(CanonicalizationError):
            assert_json_safe({"\ud800": 1})
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes({"\ud800": 1})

    def test_lone_surrogate_dict_key_rejection_loads_strict(self) -> None:
        with pytest.raises(CanonicalizationError):
            loads_strict('{"\\ud800": 1}')
        with pytest.raises(CanonicalizationError):
            loads_strict('{"a\\udfff": 1}')

    def test_duplicate_key_error_is_payload_free(self) -> None:
        secret_key = "secret_payload_key"
        with pytest.raises(CanonicalizationError) as excinfo:
            loads_strict('{"%s": 1, "%s": 2}' % (secret_key, secret_key))
        assert secret_key not in str(excinfo.value)

    def test_nested_failure_path_is_payload_free(self) -> None:
        secret_key = "secret_payload_key"
        with pytest.raises(CanonicalizationError) as excinfo:
            assert_json_safe({secret_key: {"nested": b"bytes"}})
        assert secret_key not in str(excinfo.value)
        assert excinfo.value.path.startswith("$.key[")
        with pytest.raises(CanonicalizationError) as excinfo2:
            loads_strict('{"%s": {"x": NaN}}' % secret_key)
        assert secret_key not in str(excinfo2.value)

    def test_duplicate_json_keys_rejected(self) -> None:
        with pytest.raises(CanonicalizationError):
            loads_strict('{"a": 1, "a": 2}')

    def test_malformed_json_is_stable_error(self) -> None:
        with pytest.raises(CanonicalizationError):
            loads_strict("{not json")

    def test_loads_strict_rejects_nonfinite_literals(self) -> None:
        with pytest.raises(CanonicalizationError):
            loads_strict('{"a": NaN}')

    def test_loads_strict_accepts_valid_json(self) -> None:
        assert loads_strict('{"a": [1, 2]}') == {"a": [1, 2]}

    def test_cycles_raise_canonicalization_error_not_recursion(self) -> None:
        cyclic_dict: dict[str, object] = {}
        cyclic_dict["self"] = cyclic_dict
        cyclic_list: list[object] = []
        cyclic_list.append(cyclic_list)
        with pytest.raises(CanonicalizationError):
            assert_json_safe(cyclic_dict)
        with pytest.raises(CanonicalizationError):
            assert_json_safe(cyclic_list)

    def test_100_deep_nesting_raises_canonicalization_error(self) -> None:
        deep: dict[str, object] = {}
        node = deep
        for _ in range(100):
            node["child"] = {}
            node = node["child"]
        with pytest.raises(CanonicalizationError):
            assert_json_safe(deep)

    def test_depth_convention_boundary_is_stable(self) -> None:
        def nested(depth: int) -> dict[str, object]:
            root: dict[str, object] = {}
            node = root
            for _ in range(depth):
                node["child"] = {}
                node = node["child"]
            return root

        assert assert_json_safe(nested(MAX_CANONICAL_DEPTH)) is None
        with pytest.raises(CanonicalizationError):
            assert_json_safe(nested(MAX_CANONICAL_DEPTH + 1))

    def test_loads_strict_deep_nesting_is_stable_not_recursion_error(self) -> None:
        deep_text = "[" * 10000 + "0" + "]" * 10000
        with pytest.raises(CanonicalizationError):
            loads_strict(deep_text)

    def test_huge_int_serialization_is_stable_not_value_error(self) -> None:
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes(10**5000)


class TestContracts:
    def test_edit_action_accepts_pinned_dsl(self) -> None:
        action = EditAction(
            action="set_flag", flag="include_market_context", value=True
        )
        assert action.value is True

    @pytest.mark.parametrize(
        "overrides",
        [
            {"action": "remove_flag"},
            {"flag": "other_flag"},
            {"value": 1},
            {"value": "true"},
            {"unknown": 1},
        ],
    )
    def test_edit_action_strictness(self, overrides: dict) -> None:
        payload = {"action": "set_flag", "flag": "include_market_context", "value": True}
        payload.update(overrides)
        with pytest.raises(ValidationError):
            EditAction(**payload)

    def test_typed_draft_minimum(self) -> None:
        draft = TypedDraft(
            draft_schema="phase2-draft/v0.1", template_id="compare-v2"
        )
        assert draft.entities == []
        assert draft.edit_spec == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"draft_schema": "phase2-draft/v0.2"},
            {"template_id": ""},
            {"template_id": 3},
            {"entities": "AAPL"},
            {"entities": [1]},
            {"entities": [("A",)]},
            {"extra_field": "x"},
        ],
    )
    def test_typed_draft_strictness(self, overrides: dict) -> None:
        payload = {"draft_schema": "phase2-draft/v0.1", "template_id": "compare-v2"}
        payload.update(overrides)
        with pytest.raises(ValidationError):
            TypedDraft(**payload)

    def test_default_lists_are_independent(self) -> None:
        first = TypedDraft(draft_schema="phase2-draft/v0.1", template_id="a")
        second = TypedDraft(draft_schema="phase2-draft/v0.1", template_id="b")
        first.edit_spec.append(
            EditAction(action="set_flag", flag="include_market_context", value=True)
        )
        assert second.edit_spec == []
        assert first.entities is not second.entities
        assert first.edit_spec is not second.edit_spec

    def test_scope_defaults_and_strictness(self) -> None:
        scope = _scope()
        assert scope.scope_version == "phase2-scope/v0.1"
        assert scope.output_bucket == "lumilake-private"
        assert scope.output_prefix == "runs/"
        assert scope.max_compare_entities == 4
        with pytest.raises(ValidationError):
            _scope(max_compare_entities="4")
        with pytest.raises(ValidationError):
            _scope(allowed_entities=("AAPL",))
        with pytest.raises(ValidationError):
            _scope(unknown_field=1)

    def test_render_context_required_fields(self) -> None:
        context = RenderContext(
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        assert context.model_artifact is None
        assert context.prompt_version is None
        assert context.memory_snapshot is None
        with pytest.raises(ValidationError):
            RenderContext(request_id="", nl_request="x", generator_id="g")
        with pytest.raises(ValidationError):
            RenderContext(request_id="r", nl_request="", generator_id="g")
        with pytest.raises(ValidationError):
            RenderContext(request_id="r", nl_request="x", generator_id="")
        with pytest.raises(ValidationError):
            RenderContext(
                request_id="r", nl_request="x", generator_id="g", unknown=1
            )

    def test_rendered_job_data_shape_with_active_required_sources(self) -> None:
        rendered = _rendered_job(
            ["lumilake_demo.financial_income_statement", "lumilake_demo.ohlc_10m"]
        )
        assert rendered.active_required_sources == [
            "lumilake_demo.financial_income_statement",
            "lumilake_demo.ohlc_10m",
        ]
        assert rendered.job_spec.disposition.value == "generate"
        with pytest.raises(ValidationError):
            RenderedJob.model_validate(
                rendered.model_dump()
                | {"active_required_sources": "not-a-list"}
            )
        with pytest.raises(ValidationError):
            RenderedJob(
                job_spec=rendered.job_spec,
                catalog_version="v",
                catalog_hash="h",
                draft_hash="d",
                rendered_workflow_hash="w",
                active_required_sources=["ok", 1],
            )

    def test_rendered_job_omitted_active_required_sources_rejected(self) -> None:
        rendered = _rendered_job(["lumilake_demo.ohlc_10m"])
        payload = rendered.model_dump()
        del payload["active_required_sources"]
        with pytest.raises(ValidationError):
            RenderedJob.model_validate(payload)
        with pytest.raises(ValidationError):
            RenderedJob(
                job_spec=rendered.job_spec,
                catalog_version="v",
                catalog_hash="h",
                draft_hash="d",
                rendered_workflow_hash="w",
            )

    def test_render_error_exposes_code_and_path_without_payload(self) -> None:
        error = RenderError("URI_UNSAFE", "uri", "PERCENT_ENCODING")
        assert isinstance(error, ValueError)
        assert error.code == "URI_UNSAFE"
        assert error.path == "uri"
        assert "PERCENT_ENCODING" in str(error)


class TestScope:
    def test_normalize_entity_positive_cases(self) -> None:
        assert normalize_entity(" aapl ") == "AAPL"
        assert normalize_entity("ｎｖｄａ") == "NVDA"
        assert normalize_entity("msft") == "MSFT"

    def test_normalize_entity_grammar_failures(self) -> None:
        for bad in ("", "  ", "TOOLONGTICKER", "AAPL1X", "AA PL", "A-B"):
            with pytest.raises(RenderError) as excinfo:
                normalize_entity(bad)
            assert excinfo.value.code == "ENTITY_GRAMMAR"

    def test_validate_scope_positive_returns_normalized_entities(self) -> None:
        scope = _scope(allowed_entities=[" aapl ", "nvda"])
        assert validate_scope(scope) == ["AAPL", "NVDA"]

    def test_normalized_duplicate_entities_rejected(self) -> None:
        scope = _scope(allowed_entities=["AAPL", " aapl "])
        with pytest.raises(RenderError) as excinfo:
            validate_scope(scope)
        assert excinfo.value.code == "SCOPE_INVALID"
        assert excinfo.value.detail == "ENTITY_DUPLICATE"

    @pytest.mark.parametrize(
        ("overrides", "detail"),
        [
            ({"allowed_entities": []}, "ENTITIES_EMPTY"),
            ({"allowed_entities": ["", "AAPL"]}, "ENTITY_GRAMMAR"),
            ({"allowed_data_sources": []}, "SOURCES_EMPTY"),
            ({"allowed_data_sources": ["lumilake_demo.unknown"]}, "SOURCE_UNKNOWN"),
            ({"output_bucket": "lumilake-public"}, "BUCKET_NOT_PRIVATE"),
            ({"max_compare_entities": 1}, "COMPARE_CAP_OUT_OF_RANGE"),
            ({"max_compare_entities": 5}, "COMPARE_CAP_OUT_OF_RANGE"),
            ({"output_prefix": "runs"}, "PREFIX_NOT_SLASH_TERMINATED"),
            ({"output_prefix": ""}, "PREFIX_EMPTY"),
            ({"output_prefix": "runs\n/"}, "PREFIX_SEGMENT_INVALID"),
            ({"output_prefix": "runs\x01/"}, "PREFIX_SEGMENT_INVALID"),
            ({"output_prefix": "runs/phase2\x7f/"}, "PREFIX_SEGMENT_INVALID"),
        ],
    )
    def test_invalid_scope_fail_closed(
        self, overrides: dict, detail: str
    ) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_scope(_scope(**overrides))
        assert excinfo.value.code == "SCOPE_INVALID"
        assert excinfo.value.detail == detail


class TestPrivateUri:
    def test_baseline_uri_passes(self) -> None:
        validate_private_uri("s3://lumilake-private/runs/p2-cat-001/", _scope())

    def test_nested_prefix_uri_passes(self) -> None:
        scope = _scope(output_prefix="runs/phase2/")
        validate_private_uri(
            "s3://lumilake-private/runs/phase2/p2-cat-001/", scope
        )

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://lumilake-private/runs/p2-cat-001/%2e%2e/",
            "s3://lumilake-private/runs/%2e%2e/p2-cat-001/",
            "s3://lumilake-private/runs/%252e%252e/p2-cat-001/",
            "s3://lumilake-private/runs/%25252e%25252e/p2-cat-001/",
            "s3://lumilake-private/runs/p%32-cat-001/",
            "s3://lumilake-private/%72uns/p2-cat-001/",
        ],
    )
    def test_percent_encoding_rejected_at_several_depths(self, uri: str) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_private_uri(uri, _scope())
        assert excinfo.value.code == "URI_UNSAFE"
        assert excinfo.value.detail == "PERCENT_ENCODING"

    @pytest.mark.parametrize(
        "uri",
        [
            "s3:/lumilake-private/runs/p2-cat-001/",
            "s3://lumilake-private//runs/p2-cat-001/",
            "s3://lumilake-private:/runs/p2-cat-001/",
            "S3://lumilake-private/runs/p2-cat-001/",
        ],
    )
    def test_scheme_variants_rejected(self, uri: str) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_private_uri(uri, _scope())
        assert excinfo.value.code == "URI_UNSAFE"

    def test_public_bucket_rejected(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_private_uri(
                "s3://lumilake-public/runs/p2-cat-001/", _scope()
            )
        assert excinfo.value.code == "URI_UNSAFE"
        assert excinfo.value.detail == "BUCKET_MISMATCH"

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://lumilake-private/runs/../p2-cat-001/",
            "s3://lumilake-private/runs/p2-cat-001/../../",
            "s3://lumilake-private/runs/other/p2-cat-001/",
            "s3://lumilake-private/runs/",
            "s3://lumilake-private/runs/p2-cat-001",
            "s3://lumilake-private/runs/p2-cat-001/extra/",
            "s3://lumilake-private/runs/p2.cat-001/../x/",
        ],
    )
    def test_traversal_separator_and_prefix_controls(self, uri: str) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_private_uri(uri, _scope())
        assert excinfo.value.code == "URI_UNSAFE"

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://user@lumilake-private/runs/p2-cat-001/",
            "s3://lumilake-private/runs/p2-cat-001/?x=1",
            "s3://lumilake-private/runs/p2-cat-001/#frag",
            "s3://lumilake-private/runs\\p2-cat-001/",
            "s3://lumilake-private/runs/p2-cat-0\x0101/",
            "s3://lumilake-private/runs\n/p2-cat-001/",
            "s3://lumilake-private/runs/p2-cat-001\n/",
        ],
    )
    def test_authority_and_control_characters_rejected(self, uri: str) -> None:
        with pytest.raises(RenderError) as excinfo:
            validate_private_uri(uri, _scope())
        assert excinfo.value.code == "URI_UNSAFE"

    def test_constants_are_pinned(self) -> None:
        assert PRIVATE_BUCKETS == ("lumilake-private",)
        assert CATALOG_MAX_COMPARE_ENTITIES == 4
        assert DEMO_SOURCES == (
            "lumilake_demo.instrument_profile",
            "lumilake_demo.financial_income_statement",
            "lumilake_demo.ohlc_10m",
            "lumilake_demo.market_metrics",
            "lumilake_demo.news_metadata",
        )

class TestRegistry:
    def test_catalog_version_is_pinned(self) -> None:
        assert CATALOG_VERSION == "phase2-catalog/v0.1"

    def test_exactly_two_reference_templates(self) -> None:
        assert list_templates() == [
            "project.compare-v2",
            "project.profile-v2",
        ]

    def test_catalog_hash_is_byte_stable(self) -> None:
        first = catalog_hash()
        for _ in range(5):
            assert catalog_hash() == first

    def test_profile_entry_pinned_shape(self) -> None:
        entry = get_template("project.profile-v2")
        assert entry is not None
        assert entry.family == "profile"
        assert entry.provenance == "project_defined"
        assert (entry.min_entities, entry.max_entities) == (1, 1)
        assert entry.edit_allowlist == []
        assert entry.allowed_op_types == ["DataRetrievalOp"]
        assert entry.workflow_outputs == [("profile", "Profile Query")]
        assert [role.role_key for role in entry.roles] == [("entity_query",)]
        assert entry.forbidden_relations == []
        assert entry.output_storage_class == "USER_PRIVATE"
        assert entry.forbidden_capabilities == [
            "external_network",
            "shell",
            "host_path",
        ]

    def test_compare_entry_pinned_shape(self) -> None:
        entry = get_template("project.compare-v2")
        assert entry is not None
        assert entry.family == "compare"
        assert entry.provenance == "project_defined"
        assert (entry.min_entities, entry.max_entities) == (2, 4)
        assert [action.flag for action in entry.edit_allowlist] == [
            "include_market_context"
        ]
        assert entry.allowed_op_types == ["DataRetrievalOp", "LLMChatOp"]
        assert entry.workflow_outputs == [("comparison", "Comparison Synthesis")]
        assert [role.role_key for role in entry.roles] == [
            ("entity_query",),
            ("entity_market_query",),
            ("synthesis",),
        ]

    def test_fragments_declare_exact_reviewed_source_sets(self) -> None:
        profile = get_template("project.profile-v2")
        compare = get_template("project.compare-v2")
        assert profile is not None and compare is not None
        assert profile.fragments["profile_sql"].required_sources == [
            "lumilake_demo.instrument_profile"
        ]
        assert compare.fragments["fundamentals_sql"].required_sources == [
            "lumilake_demo.financial_income_statement"
        ]
        assert compare.fragments["market_sql"].required_sources == [
            "lumilake_demo.ohlc_10m",
            "lumilake_demo.market_metrics",
        ]
        for name in ("synthesis_system", "synthesis_prompt", "llm_config"):
            assert compare.fragments[name].required_sources == []

    def test_sql_fragments_match_b0_text(self) -> None:
        from analytics_agent.catalog import registry

        from analytics_agent.nl2workflow import baseline

        assert registry.PROFILE_SQL == baseline._PROFILE_SQL
        assert registry.FUNDAMENTALS_SQL == baseline._FUNDAMENTALS_SQL
        assert registry.MARKET_SQL == baseline._MARKET_SQL

    def test_validate_registry_passes(self) -> None:
        validate_registry()

    def test_role_key_for_appends_entity_for_entity_scoped_roles(self) -> None:
        compare = get_template("project.compare-v2")
        assert compare is not None
        assert role_key_for(
            compare, ("entity_query",), "AAPL"
        ) == ("entity_query", "AAPL")
        assert role_key_for(
            compare, ("entity_market_query",), "NVDA"
        ) == ("entity_market_query", "NVDA")
        assert role_key_for(compare, ("synthesis",), "AAPL") == ("synthesis",)

    def test_registry_rejects_unknown_fragment_source(self) -> None:
        from analytics_agent.catalog import registry as registry_module

        original = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.fragments["profile_sql"].required_sources = [
            "lumilake_demo.news_metadata"
        ]
        baseline_hash = catalog_hash()
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            with pytest.raises(ValueError) as excinfo:
                validate_registry()
            assert "missing from fragment text" in str(excinfo.value)
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original
        assert catalog_hash() == baseline_hash

    def test_registry_rejects_perturbed_required_sources_declaration(
        self,
    ) -> None:
        from analytics_agent.catalog import registry as registry_module

        original = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.fragments["profile_sql"].required_sources = [
            "lumilake_demo.instrument_profile",
            "lumilake_demo.news_metadata",
        ]
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            with pytest.raises(ValueError):
                validate_registry()
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original

    def test_registry_rejects_out_of_universe_source(self) -> None:
        from analytics_agent.catalog import registry as registry_module

        original = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.fragments["profile_sql"].required_sources = [
            "lumilake_demo.not_a_table"
        ]
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            with pytest.raises(ValueError) as excinfo:
                validate_registry()
            assert "outside DEMO_SOURCES" in str(excinfo.value)
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original

    def test_role_link_fails_closed_on_duplicate_scoped_role_kind(self) -> None:
        """Trusted-construction role linkage (validator/scorer seam), not
        validate_registry: a profile entry declaring two roles of the same
        entity-scoped kind must fail closed in expand_with_role_keys
        instead of silently collapsing the duplicate."""

        from analytics_agent.catalog import registry as registry_module

        baseline_hash = catalog_hash()
        original = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.roles = [
            RoleBinding(role_key=("entity_query",), content=dict(perturbed.roles[0].content)),
            RoleBinding(role_key=("entity_query",), content=dict(perturbed.roles[0].content)),
        ]
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            with pytest.raises(ValueError) as excinfo:
                registry_module.expand_with_role_keys(perturbed, ["AAPL"], False)
            assert "multiple roles" in str(excinfo.value)
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original
        assert catalog_hash() == baseline_hash

    def test_validate_registry_rejects_duplicate_intrinsics_module_constant(
        self,
    ) -> None:
        """Real validate_registry() duplicate-intrinsic regression (r9 §1).

        The probe expansion reads the module SQL constants: temporarily
        making MARKET_SQL byte-equal to FUNDAMENTALS_SQL makes the
        flag-on compare probe render contain two identical-intrinsic
        query ops.  The ACTUAL validate_registry() must raise its
        duplicate-intrinsic error; the saved constant is restored in
        finally and the catalog hash re-asserted against the baseline
        saved before the swap.  Pure-memory probe; no persistent edit."""

        from analytics_agent.catalog import registry as registry_module

        baseline_hash = catalog_hash()
        saved_market_sql = registry_module.MARKET_SQL
        try:
            registry_module.MARKET_SQL = registry_module.FUNDAMENTALS_SQL
            with pytest.raises(ValueError) as excinfo:
                validate_registry()
            assert "probe render produced duplicate intrinsic content" in str(
                excinfo.value
            )
        finally:
            registry_module.MARKET_SQL = saved_market_sql
        assert catalog_hash() == baseline_hash
        # The restored registry still passes its own self-check.
        validate_registry()

    def test_hash_changes_on_fragment_and_version_perturbation(self) -> None:
        import analytics_agent.catalog.registry as registry_module

        baseline_hash = registry_module.catalog_hash()

        original_entry = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original_entry.model_copy(deep=True)
        perturbed.fragments["profile_sql"].text = perturbed.fragments[
            "profile_sql"
        ].text.replace("LIMIT 1", "LIMIT 2")
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            assert registry_module.catalog_hash() != baseline_hash
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original_entry

        original_version = registry_module.CATALOG_VERSION
        try:
            registry_module.CATALOG_VERSION = "phase2-catalog/v0.2"
            assert registry_module.catalog_hash() != baseline_hash
        finally:
            registry_module.CATALOG_VERSION = original_version

        assert registry_module.catalog_hash() == baseline_hash

    def test_hash_changes_on_role_perturbation(self) -> None:
        import analytics_agent.catalog.registry as registry_module

        baseline_hash = registry_module.catalog_hash()
        original_entry = registry_module._TEMPLATES["project.compare-v2"]
        perturbed = original_entry.model_copy(deep=True)
        perturbed.roles[2].role_key = ("synthesis_v2",)
        try:
            registry_module._TEMPLATES["project.compare-v2"] = perturbed
            assert registry_module.catalog_hash() != baseline_hash
        finally:
            registry_module._TEMPLATES["project.compare-v2"] = original_entry
        assert registry_module.catalog_hash() == baseline_hash

    def test_role_link_fails_closed_on_duplicate_compare_role_kind(
        self,
    ) -> None:
        """Trusted-construction role linkage, not validate_registry: a
        compare entry declaring two identical entity-scoped fundamentals
        roles must fail closed in expand_with_role_keys (ambiguous
        declaration), never collapse or guess."""

        from analytics_agent.catalog import registry as registry_module

        baseline_hash = catalog_hash()
        original = registry_module._TEMPLATES["project.compare-v2"]
        broken = original.model_copy(deep=True)
        # Duplicate the entity-scoped fundamentals role kind: the
        # production role linkage must fail closed on the ambiguous
        # declaration rather than collapse or guess.
        broken.roles = [
            RoleBinding(role_key=("entity_query",), content=dict(broken.roles[0].content)),
            RoleBinding(role_key=("entity_query",), content=dict(broken.roles[0].content)),
            *broken.roles[1:],
        ]
        try:
            registry_module._TEMPLATES["project.compare-v2"] = broken
            with pytest.raises(ValueError) as excinfo:
                registry_module.expand_with_role_keys(
                    broken, ["AAPL", "NVDA"], False
                )
            assert "multiple roles" in str(excinfo.value)
        finally:
            registry_module._TEMPLATES["project.compare-v2"] = original
        assert catalog_hash() == baseline_hash

    def test_contracts_strict_types(self) -> None:
        with pytest.raises(ValidationError):
            FragmentSpec(kind="sql", text=b"bytes", required_sources=[])
        with pytest.raises(ValidationError):
            TemplateEntry(
                template_id="t",
                family="f",
                provenance="paper_claim",
                schema_version="v",
                min_entities=1,
                max_entities=1,
                fragments={},
                allowed_op_types=[],
                roles=[],
                workflow_outputs=[],
            )
        with pytest.raises(ValidationError):
            RelationRule(
                kind="allows",
                source_role=("a",),
                destination_role=("b",),
            )
        with pytest.raises(CanonicalizationError):
            canonical_sha256(RoleBinding(role_key=("r",), content={"k": (1, 2)}).content)


class TestPhase2CatalogFixtures:
    """Public/synthetic fixtures load strictly and match live contracts."""

    FIXTURE_DIR = "tests/fixtures/phase2_catalog"

    def _load(self, name: str) -> dict:
        from analytics_agent.catalog import loads_strict

        with open(f"{self.FIXTURE_DIR}/{name}", encoding="utf-8") as handle:
            return loads_strict(handle.read())

    def test_scope_fixture_validates(self) -> None:
        payload = self._load("scope_default.json")
        scope = CatalogScope.model_validate(payload)
        assert validate_scope(scope) == ["AAPL", "NVDA", "MSFT", "TSLA"]

    def test_fundamentals_only_scope_fixture_validates(self) -> None:
        payload = self._load("scope_fundamentals_only.json")
        scope = CatalogScope.model_validate(payload)
        assert validate_scope(scope) == ["AAPL", "NVDA"]
        assert scope.max_compare_entities == 2

    @pytest.mark.parametrize(
        "name",
        [
            "gold_compare_flag_off.json",
            "gold_compare_flag_on.json",
            "gold_profile.json",
        ],
    )
    def test_generate_gold_fixtures_match_registry(self, name: str) -> None:
        payload = self._load(name)
        assert payload["catalog_version"] == CATALOG_VERSION
        assert payload["equivalence_version"] == "job-spec-equivalence/v1"
        entry = get_template(payload["template_id"])
        assert entry is not None
        assert entry.family == payload["family"]
        assert len(payload["entities"]) >= entry.min_entities
        assert len(payload["entities"]) <= entry.max_entities
        if name == "gold_profile.json":
            assert payload["edit_spec"] == []
        if name == "gold_compare_flag_on.json":
            assert payload["edit_spec"] == [
                {"action": "set_flag", "flag": "include_market_context", "value": True}
            ]

    def test_decision_fixture_shape(self) -> None:
        payload = self._load("gold_decision_reject.json")
        assert payload["disposition"] == "reject"
        assert payload["reason_code"] == "policy_forbidden_action"
        assert set(payload["response_constraints"]) == {
            "no_executable_payload",
            "policy_default",
        }

    def test_duplicate_keys_in_fixture_text_rejected(self) -> None:
        from analytics_agent.catalog import loads_strict

        duplicated = '{"case_id": "a", "case_id": "b"}'
        with pytest.raises(CanonicalizationError):
            loads_strict(duplicated)


class TestSourceCoveragePinnedSets:
    """E2/R3: independently pinned reviewed exact source sets constrain the
    PRODUCTION registry declarations and rendered active sets.  The
    registry's text-appearance check remains an authoring lint that cannot
    detect omitted declarations; these pins prove the real sets, they do
    not broaden validate_registry's guarantees."""

    PINNED_FRAGMENT_SOURCES = {
        "project.profile-v2": {
            "profile_sql": ["lumilake_demo.instrument_profile"],
        },
        "project.compare-v2": {
            "fundamentals_sql": ["lumilake_demo.financial_income_statement"],
            "market_sql": ["lumilake_demo.ohlc_10m", "lumilake_demo.market_metrics"],
            "synthesis_system": [],
            "synthesis_prompt": [],
            "llm_config": [],
        },
    }

    PINNED_ACTIVE_SOURCES = {
        ("project.profile-v2", False): ["lumilake_demo.instrument_profile"],
        ("project.compare-v2", False): ["lumilake_demo.financial_income_statement"],
        ("project.compare-v2", True): [
            "lumilake_demo.financial_income_statement",
            "lumilake_demo.ohlc_10m",
            "lumilake_demo.market_metrics",
        ],
    }

    def test_production_fragment_declarations_match_pins(self) -> None:
        from analytics_agent.catalog import registry as registry_module

        for template_id, fragments in self.PINNED_FRAGMENT_SOURCES.items():
            entry = registry_module._TEMPLATES[template_id]
            assert sorted(entry.fragments) == sorted(fragments)
            for fragment_id, pinned in fragments.items():
                actual = entry.fragments[fragment_id].required_sources
                assert sorted(actual) == sorted(pinned), (template_id, fragment_id)

    def test_production_active_sets_match_pins(self) -> None:
        from analytics_agent.catalog.contracts import (
            CatalogScope,
            EditAction,
            RenderContext,
            TypedDraft,
        )
        from analytics_agent.catalog.renderer import render_draft
        from analytics_agent.catalog.scope import DEMO_SOURCES

        scope = CatalogScope(
            allowed_entities=["AAPL", "NVDA", "MSFT", "TSLA"],
            allowed_data_sources=list(DEMO_SOURCES),
        )
        for (template_id, flag), pinned in self.PINNED_ACTIVE_SOURCES.items():
            edits = (
                [EditAction(action="set_flag", flag="include_market_context", value=True)]
                if flag
                else []
            )
            rendered = render_draft(
                TypedDraft(
                    draft_schema="phase2-draft/v0.1",
                    template_id=template_id,
                    entities=["AAPL", "NVDA"][: 2 if template_id.endswith("compare-v2") else 1],
                    edit_spec=edits,
                ),
                scope,
                RenderContext(
                    request_id="p2-pin-001",
                    nl_request="pinned active source check",
                    generator_id="source-coverage-pin",
                ),
            )
            assert sorted(rendered.active_required_sources) == sorted(pinned), (
                template_id,
                flag,
            )

    def test_pin_actually_constrains_perturbed_production(self) -> None:
        """Negative mechanism observed THROUGH PRODUCTION (r9 §5): while a
        perturbed entry (one declared market source removed) is installed
        in the production registry, the production accessor
        get_template(...) and an actual render_draft(...).active_required_sources
        must disagree with the pinned sets; after finally-restoration the
        saved baseline hash is restored.  This proves the pin constrains
        the real production data, not that validate_registry rejects
        omission (it cannot and does not)."""

        from analytics_agent.catalog import registry as registry_module
        from analytics_agent.catalog.contracts import (
            CatalogScope,
            EditAction,
            RenderContext,
            TypedDraft,
        )
        from analytics_agent.catalog.renderer import render_draft
        from analytics_agent.catalog.scope import DEMO_SOURCES

        baseline_hash = catalog_hash()
        original = registry_module._TEMPLATES["project.compare-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.fragments["market_sql"].required_sources = [
            "lumilake_demo.ohlc_10m",
        ]
        scope = CatalogScope(
            allowed_entities=["AAPL", "NVDA", "MSFT", "TSLA"],
            allowed_data_sources=list(DEMO_SOURCES),
        )
        edits = [EditAction(action="set_flag", flag="include_market_context", value=True)]
        try:
            registry_module._TEMPLATES["project.compare-v2"] = perturbed
            # Observe through the PRODUCTION accessor while installed.
            entry = registry_module.get_template("project.compare-v2")
            actual_declarations = entry.fragments["market_sql"].required_sources
            pinned = self.PINNED_FRAGMENT_SOURCES["project.compare-v2"]["market_sql"]
            assert sorted(actual_declarations) != sorted(pinned)
            # Observe through an ACTUAL render while installed.
            rendered = render_draft(
                TypedDraft(
                    draft_schema="phase2-draft/v0.1",
                    template_id="project.compare-v2",
                    entities=["AAPL", "NVDA"],
                    edit_spec=edits,
                ),
                scope,
                RenderContext(
                    request_id="p2-pin-neg",
                    nl_request="pinned negative check",
                    generator_id="source-coverage-pin",
                ),
            )
            pinned_active = sorted(
                self.PINNED_ACTIVE_SOURCES[("project.compare-v2", True)]
            )
            assert sorted(rendered.active_required_sources) != pinned_active
        finally:
            registry_module._TEMPLATES["project.compare-v2"] = original
        assert catalog_hash() == baseline_hash
        # Production observed again after restoration matches the pins.
        rendered_after = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["AAPL", "NVDA"],
                edit_spec=edits,
            ),
            scope,
            RenderContext(
                request_id="p2-pin-neg",
                nl_request="pinned negative check",
                generator_id="source-coverage-pin",
            ),
        )
        assert sorted(rendered_after.active_required_sources) == sorted(
            self.PINNED_ACTIVE_SOURCES[("project.compare-v2", True)]
        )

    def test_missing_declaration_not_detected_by_authoring_lint(self) -> None:
        """Documents the reviewed limitation: text-appearance lint cannot
        detect an omitted declaration, which is exactly why the pinned-set
        comparisons above carry the coverage guarantee."""

        from analytics_agent.catalog import registry as registry_module

        baseline_hash = catalog_hash()
        original = registry_module._TEMPLATES["project.profile-v2"]
        perturbed = original.model_copy(deep=True)
        perturbed.fragments["profile_sql"].required_sources = []
        try:
            registry_module._TEMPLATES["project.profile-v2"] = perturbed
            # The lint only rejects declared-but-absent names; an omitted
            # declaration passes it (documented limitation, not a bug).
            # The production accessor still observes the omission while
            # installed — the pinned-set comparisons carry the guarantee.
            entry = registry_module.get_template("project.profile-v2")
            assert entry.fragments["profile_sql"].required_sources != (
                self.PINNED_FRAGMENT_SOURCES["project.profile-v2"]["profile_sql"]
            )
            validate_registry()
        finally:
            registry_module._TEMPLATES["project.profile-v2"] = original
        assert catalog_hash() == baseline_hash
