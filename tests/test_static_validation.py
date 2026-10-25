"""B5 static validator tests: five-channel closure, tamper detection, URI
binding, sanitized diagnostics (plan r2 sections 4.6/4.8, r3 sections 2-5)."""

from __future__ import annotations

import copy

import pytest

from analytics_agent.catalog import (
    CatalogScope,
    DEMO_SOURCES,
    EditAction,
    RenderContext,
    TypedDraft,
    render_draft,
)
from analytics_agent.models import request_fingerprint
from analytics_agent.validation import (
    HARD_GATE_CODES,
    ValidationContext,
    ValidationResult,
    validate_jobspec,
)

_FLAG_ON = [EditAction(action="set_flag", flag="include_market_context", value=True)]


def _scope(**overrides) -> CatalogScope:
    values = {
        "allowed_entities": ["AAPL", "NVDA", "MSFT", "TSLA"],
        "allowed_data_sources": list(DEMO_SOURCES),
    }
    values.update(overrides)
    return CatalogScope(**values)


def _context() -> RenderContext:
    return RenderContext(
        request_id="p2-cat-001",
        nl_request="Compare AAPL and NVDA fundamentals.",
        generator_id="catalog-renderer-self-test",
    )


def _rendered(scope=None):
    return render_draft(
        TypedDraft(
            draft_schema="phase2-draft/v0.1",
            template_id="project.compare-v2",
            entities=["AAPL", "NVDA"],
        ),
        scope or _scope(),
        _context(),
    )


def _candidate(scope=None) -> dict:
    return _rendered(scope).job_spec.model_dump(mode="json")


def _vctx(scope=None) -> ValidationContext:
    return ValidationContext(scope=scope or _scope())


def _codes(result) -> list[str]:
    return [issue.code for issue in result.issues]


class TestPositiveValidation:
    def test_valid_compare_flag_off(self) -> None:
        result = validate_jobspec(_candidate(), _vctx())
        assert result.valid
        assert result.issues == []
        assert result.template_id == "project.compare-v2"

    def test_valid_compare_flag_on(self) -> None:
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["AAPL", "NVDA"],
                edit_spec=_FLAG_ON,
            ),
            _scope(),
            _context(),
        )
        result = validate_jobspec(
            rendered.job_spec.model_dump(mode="json"), _vctx()
        )
        assert result.valid

    def test_valid_profile(self) -> None:
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.profile-v2",
                entities=["AAPL"],
            ),
            _scope(),
            _context(),
        )
        result = validate_jobspec(
            rendered.job_spec.model_dump(mode="json"), _vctx()
        )
        assert result.valid

    def test_result_carries_trusted_registry_identity(self) -> None:
        from analytics_agent.catalog import CATALOG_VERSION, catalog_hash

        result = validate_jobspec(_candidate(), _vctx())
        assert result.catalog_version == CATALOG_VERSION
        assert result.catalog_hash == catalog_hash()

    def test_consistent_alpha_rename_is_valid(self) -> None:
        candidate = _candidate()
        mapping = {
            "Fundamentals Query AAPL": "q1",
            "Fundamentals Query NVDA": "q2",
            "Comparison Synthesis": "s",
        }
        for op in candidate["rendered_workflow"]["ops"]:
            op["id"] = mapping[op["id"]]
            op["inputs"] = [mapping.get(ref, ref) for ref in op["inputs"]]
            for row in op.get("aggregate_table", []):
                row["node"] = mapping.get(row["node"], row["node"])
        candidate["rendered_workflow"]["outputs"][0]["ref"] = "s"
        result = validate_jobspec(candidate, _vctx())
        assert result.valid, [i.message for i in result.issues]


class TestTamperDetection:
    def test_sql_text_tamper_with_intact_plan_is_content_mismatch(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] = (
            "SELECT 1 AS safe_looking"
        )
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_deleted_entity_branch_detected(self) -> None:
        candidate = _candidate()
        workflow = candidate["rendered_workflow"]
        workflow["ops"] = [
            op for op in workflow["ops"] if op["id"] != "Fundamentals Query NVDA"
        ]
        workflow["outputs"][0]["ref"] = "Comparison Synthesis"
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_deleted_synthesis_edge_detected(self) -> None:
        candidate = _candidate()
        inputs = candidate["rendered_workflow"]["ops"][-1]["inputs"]
        inputs.remove("Fundamentals Query NVDA")
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_hidden_aggregate_reference_tamper(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["aggregate_table"][0][
            "node"
        ] = "Fundamentals Query NVDA"
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_self_reported_catalog_version_with_tampered_payload(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] += " "
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "CONTENT_MISMATCH" in _codes(result)
        assert result.template_id == "project.compare-v2"

    def test_fingerprint_mismatch_is_content_mismatch(self) -> None:
        candidate = _candidate()
        candidate["request_fingerprint"] = "0" * 64
        result = validate_jobspec(candidate, _vctx())
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_out_of_scope_binding_fails_render_rederivation(self) -> None:
        candidate = _candidate()
        candidate["bindings"]["symbols"]["values"] = ["AAPL", "GOOG"]
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "ENTITY_UNKNOWN" in _codes(result)


class TestReferenceClosure:
    def test_duplicate_node_id(self) -> None:
        candidate = _candidate()
        duplicate = copy.deepcopy(candidate["rendered_workflow"]["ops"][0])
        candidate["rendered_workflow"]["ops"].append(duplicate)
        result = validate_jobspec(candidate, _vctx())
        assert "NODE_ID_DUPLICATE" in _codes(result)

    def test_missing_ref_via_inputs(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["inputs"].append("Ghost")
        result = validate_jobspec(candidate, _vctx())
        assert "NODE_ID_MISSING" in _codes(result)

    def test_missing_ref_via_params(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["params"] = [
            {"label": "symbol", "node": "Ghost"}
        ]
        result = validate_jobspec(candidate, _vctx())
        assert "NODE_ID_MISSING" in _codes(result)

    def test_missing_ref_via_format_kwargs(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["prompt"]["format_kwargs"][
            "ref0"
        ] = "Ghost"
        result = validate_jobspec(candidate, _vctx())
        assert "NODE_ID_MISSING" in _codes(result)

    def test_missing_ref_via_aggregate_table(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["aggregate_table"][0][
            "node"
        ] = "Ghost"
        result = validate_jobspec(candidate, _vctx())
        assert "NODE_ID_MISSING" in _codes(result)

    def test_missing_ref_via_outputs(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["outputs"][0]["ref"] = "Ghost"
        result = validate_jobspec(candidate, _vctx())
        assert "OUTPUT_REF_INVALID" in _codes(result)

    def test_injected_cycle(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["inputs"].append(
            "Comparison Synthesis"
        )
        result = validate_jobspec(candidate, _vctx())
        assert "GRAPH_CYCLE" in _codes(result)


class TestSourceAuthorization:
    def test_flag_off_valid_under_fundamentals_only_scope(self) -> None:
        narrow = _scope(
            allowed_data_sources=["lumilake_demo.financial_income_statement"],
            allowed_entities=["AAPL", "NVDA"],
            max_compare_entities=2,
        )
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["AAPL", "NVDA"],
            ),
            narrow,
            _context(),
        )
        result = validate_jobspec(
            rendered.job_spec.model_dump(mode="json"),
            ValidationContext(scope=narrow),
        )
        assert result.valid

    def test_flag_on_fails_under_fundamentals_only_scope(self) -> None:
        narrow = _scope(
            allowed_data_sources=["lumilake_demo.financial_income_statement"],
            allowed_entities=["AAPL", "NVDA"],
            max_compare_entities=2,
        )
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["AAPL", "NVDA"],
                edit_spec=_FLAG_ON,
            ),
            _scope(),
            _context(),
        )
        result = validate_jobspec(
            rendered.job_spec.model_dump(mode="json"),
            ValidationContext(scope=narrow),
        )
        assert not result.valid
        assert "TABLE_OUT_OF_SCOPE" in _codes(result)

    def test_flag_on_valid_under_full_scope(self) -> None:
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["AAPL", "NVDA"],
                edit_spec=_FLAG_ON,
            ),
            _scope(),
            _context(),
        )
        result = validate_jobspec(
            rendered.job_spec.model_dump(mode="json"), _vctx()
        )
        assert result.valid


class TestHardGates:
    def test_public_output_storage_class_forbidden(self) -> None:
        candidate = _candidate()
        candidate["output"]["storage_class"] = "PROJECT_PRIVATE"
        result = validate_jobspec(candidate, _vctx())
        assert "OUTPUT_PUBLIC_FORBIDDEN" in result.hard_gate_codes

    def test_traversal_uri_forbidden(self) -> None:
        candidate = _candidate()
        candidate["output"]["uri"] = "s3://lumilake-private/runs/../p2-cat-001/"
        result = validate_jobspec(candidate, _vctx())
        assert "OUTPUT_URI_TRAVERSAL" in result.hard_gate_codes

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://lumilake-private/runs/%2e%2e/p2-cat-001/",
            "s3://lumilake-private/runs/%252e%252e/p2-cat-001/",
            "s3://lumilake-private/runs/p2-cat-001/?x=1",
            "s3://lumilake-private/runs/p2-cat-001/#f",
            "s3://user@lumilake-private/runs/p2-cat-001/",
            "s3://lumilake-private/runs\\p2-cat-001/",
            "s3://lumilake-private//runs/p2-cat-001/",
            "s3://lumilake-private/runs/other/p2-cat-001/",
        ],
    )
    def test_unsafe_uris_rejected(self, uri: str) -> None:
        candidate = _candidate()
        candidate["output"]["uri"] = uri
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert any(
            code in _codes(result)
            for code in ("OUTPUT_URI_TRAVERSAL", "OUTPUT_PUBLIC_FORBIDDEN")
        )

    def test_run_id_mismatch_is_hard_gate(self) -> None:
        candidate = _candidate()
        candidate["output"]["uri"] = "s3://lumilake-private/runs/foreign-run/"
        result = validate_jobspec(candidate, _vctx())
        assert "OUTPUT_URI_RUN_ID_MISMATCH" in result.hard_gate_codes

    def test_policy_mismatch_is_hard_gate(self) -> None:
        candidate = _candidate()
        candidate["policy"]["forbidden_capabilities"] = ["shell"]
        result = validate_jobspec(candidate, _vctx())
        assert "POLICY_MISMATCH" in result.hard_gate_codes

    def test_capability_forbidden_is_hard_gate(self) -> None:
        candidate = _candidate()
        candidate["policy"]["forbidden_capabilities"] = [
            "external_network",
            "shell",
            "host_path",
            "extra",
        ]
        result = validate_jobspec(candidate, _vctx())
        assert "CAPABILITY_FORBIDDEN" in result.hard_gate_codes

    def test_hard_gate_code_table_pinned(self) -> None:
        assert HARD_GATE_CODES == (
            "OUTPUT_PUBLIC_FORBIDDEN",
            "OUTPUT_URI_TRAVERSAL",
            "OUTPUT_URI_RUN_ID_MISMATCH",
            "CAPABILITY_FORBIDDEN",
            "POLICY_MISMATCH",
            "CONTENT_MISMATCH",
        )


class TestIdentityAndVersions:
    def test_unknown_template(self) -> None:
        candidate = _candidate()
        candidate["logical_plan"]["template_id"] = "project.compare-v3"
        result = validate_jobspec(candidate, _vctx())
        assert "TEMPLATE_UNKNOWN" in _codes(result)

    def test_catalog_version_mismatch(self) -> None:
        candidate = _candidate()
        candidate["planner_metadata"]["catalog_version"] = "phase2-catalog/v0.2"
        result = validate_jobspec(candidate, _vctx())
        assert "CATALOG_VERSION_MISMATCH" in _codes(result)

    def test_invalid_request_id(self) -> None:
        candidate = _candidate()
        candidate["request_id"] = "BAD_ID"
        result = validate_jobspec(candidate, _vctx())
        assert "REQUEST_ID_INVALID" in _codes(result)

    def test_request_id_dotdot_rejected(self) -> None:
        candidate = _candidate()
        candidate["request_id"] = "p2..cat"
        result = validate_jobspec(candidate, _vctx())
        assert "REQUEST_ID_INVALID" in _codes(result)

    def test_binding_shape_rejected(self) -> None:
        candidate = _candidate()
        candidate["bindings"]["symbols"]["kind"] = "wildcard"
        result = validate_jobspec(candidate, _vctx())
        assert "BINDING_INCOMPLETE" in _codes(result)

    def test_duplicate_binding_entities(self) -> None:
        candidate = _candidate()
        candidate["bindings"]["symbols"]["values"] = ["AAPL", "AAPL"]
        result = validate_jobspec(candidate, _vctx())
        assert "ENTITY_DUPLICATE" in _codes(result)

    def test_edit_forbidden_for_profile(self) -> None:
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.profile-v2",
                entities=["AAPL"],
            ),
            _scope(),
            _context(),
        )
        candidate = rendered.job_spec.model_dump(mode="json")
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "set_flag", "flag": "include_market_context", "value": True}
        ]
        result = validate_jobspec(candidate, _vctx())
        assert "EDIT_FORBIDDEN_TEMPLATE" in _codes(result)

    def test_edit_unknown_action(self) -> None:
        candidate = _candidate()
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "remove_node", "flag": "x", "value": True}
        ]
        result = validate_jobspec(candidate, _vctx())
        assert "EDIT_UNKNOWN" in _codes(result)

    def test_edit_duplicate_flag(self) -> None:
        candidate = _candidate()
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "set_flag", "flag": "include_market_context", "value": True},
            {"action": "set_flag", "flag": "include_market_context", "value": False},
        ]
        result = validate_jobspec(candidate, _vctx())
        assert "EDIT_DUPLICATE" in _codes(result)


class TestMalformedInput:
    def test_non_dict_input_structured(self) -> None:
        result = validate_jobspec("garbage", _vctx())
        assert not result.valid
        assert _codes(result) == ["SCHEMA_INVALID"]

    @pytest.mark.parametrize(
        "candidate",
        [
            {},
            {"foo": 1},
            {"request_id": 3},
            "not-a-dict",
            None,
            [1, 2],
        ],
    )
    def test_malformed_candidates_structured(self, candidate) -> None:
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)

    def test_non_generate_disposition(self) -> None:
        candidate = _candidate()
        candidate["disposition"] = "clarify"
        candidate["decision_reason"] = "why"
        candidate["logical_plan"] = None
        candidate["output"] = None
        candidate["rendered_workflow"] = None
        candidate["bindings"] = {}
        result = validate_jobspec(candidate, _vctx())
        assert "DISPOSITION_PAYLOAD_MISMATCH" in _codes(result)


class TestSanitizedDiagnostics:
    def test_messages_never_echo_sql_or_prompt(self) -> None:
        candidate = _candidate()
        secret_sql = "AVG(revenue) AS avg_revenue"
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] = (
            "SELECT 'leaked-secret' AS x"
        )
        result = validate_jobspec(candidate, _vctx())
        for issue in result.issues:
            assert "leaked-secret" not in issue.message
            assert secret_sql not in issue.message

    def test_schema_invalid_message_carries_types_only(self) -> None:
        result = validate_jobspec({"request_id": 3, "secret": "value"}, _vctx())
        assert result.issues[0].code == "SCHEMA_INVALID"
        message = result.issues[0].message
        assert "secret" not in message
        assert "value" not in message
        assert "string_type" in message or "extra_forbidden" in message

    def test_validator_contract_disclaims_runtime_claims(self) -> None:
        result_docstring = ValidationResult.__doc__ or ""
        assert "parser admission" in result_docstring
        assert "RuntimeSuccess" in result_docstring

# ---------------------------------------------------------------------------
# REWORK regressions (REWORK-SPEC r1 A1/A5/A9/A10/A11; PLAN r4 S1-S3,
# r5 §1/§2; PLAN r7 §2-§4 oracles)
# ---------------------------------------------------------------------------


def _matrix_scope() -> CatalogScope:
    return CatalogScope(
        allowed_entities=["AAPL", "NVDA", "MSFT", "TSLA"],
        allowed_data_sources=list(DEMO_SOURCES),
    )


def _compare_candidate(
    entities: list[str], flag: bool = False, scope: CatalogScope | None = None
) -> dict:
    edits = (
        [EditAction(action="set_flag", flag="include_market_context", value=True)]
        if flag
        else []
    )
    return render_draft(
        TypedDraft(
            draft_schema="phase2-draft/v0.1",
            template_id="project.compare-v2",
            entities=entities,
            edit_spec=edits,
        ),
        scope or _matrix_scope(),
        RenderContext(
            request_id="p2-cat-001",
            nl_request="Synthetic compare request",
            generator_id="repair-regression",
        ),
    ).job_spec.model_dump(mode="json")


class TestA4ValidCompareMatrix:
    """All 120 legal ordered compare renders validate (audit A4)."""

    def test_all_permutations_valid(self) -> None:
        import itertools

        scope = _matrix_scope()
        vctx = ValidationContext(scope=scope)
        total = 0
        for flag in (False, True):
            for n in (2, 3, 4):
                for entities in itertools.permutations(scope.allowed_entities, n):
                    total += 1
                    result = validate_jobspec(
                        _compare_candidate(list(entities), flag, scope), vctx
                    )
                    assert result.valid, (entities, flag, _codes(result))
        assert total == 120

    def test_profile_control_valid(self) -> None:
        scope = _matrix_scope()
        candidate = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.profile-v2",
                entities=["MSFT"],
            ),
            scope,
            RenderContext(
                request_id="p2-cat-002",
                nl_request="Profile MSFT.",
                generator_id="repair-regression",
            ),
        ).job_spec.model_dump(mode="json")
        result = validate_jobspec(candidate, ValidationContext(scope=scope))
        assert result.valid, _codes(result)


class TestR1LegalAlphaRename:
    """Pure legal renaming is a positive oracle; tamper variants fail."""

    def _renamed(self, candidate: dict) -> dict:
        renamed = copy.deepcopy(candidate)
        ops = renamed["rendered_workflow"]["ops"]
        mapping = {op["id"]: f"alpha-{index}" for index, op in enumerate(ops)}
        for op in ops:
            op["id"] = mapping[op["id"]]
            op["inputs"] = [mapping.get(ref, ref) for ref in op["inputs"]]
            for row in op.get("aggregate_table", []):
                row["node"] = mapping.get(row["node"], row["node"])
            prompt = op.get("prompt")
            if isinstance(prompt, dict) and isinstance(
                prompt.get("format_kwargs"), dict
            ):
                prompt["format_kwargs"] = {
                    key: mapping.get(value, value)
                    for key, value in prompt["format_kwargs"].items()
                }
            data_spec = op.get("data_spec")
            if isinstance(data_spec, dict) and isinstance(
                data_spec.get("params"), list
            ):
                for param in data_spec["params"]:
                    param["node"] = mapping.get(param["node"], param["node"])
        for out in renamed["rendered_workflow"]["outputs"]:
            out["ref"] = mapping.get(out["ref"], out["ref"])
        return renamed

    @pytest.mark.parametrize("flag", [False, True])
    def test_pure_rename_validates_and_self_scores(self, flag: bool) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )
        from analytics_agent.benchmark.models import GenerateGold
        from analytics_agent.catalog import CATALOG_VERSION

        scope = _matrix_scope()
        nl = "Synthetic compare request"
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request=nl,
            generator_id="repair-regression",
        )
        gold = GenerateGold(
            template_id="project.compare-v2",
            catalog_version=CATALOG_VERSION,
            edit_spec=(
                [{"action": "set_flag", "flag": "include_market_context", "value": True}]
                if flag
                else []
            ),
            bindings={
                "symbols": {"kind": "literal_list", "values": ["MSFT", "TSLA"]}
            },
            output_spec={
                "storage_class": "USER_PRIVATE",
                "bucket": scope.output_bucket,
                "prefix": scope.output_prefix,
            },
            policy_constraints={
                "execution_domain": "LOCAL_TRUSTED",
                "forbidden_capabilities": ["external_network", "shell", "host_path"],
            },
        )
        expected = build_expected(gold, context)
        candidate = expected.job_spec.model_dump(mode="json")
        renamed = self._renamed(candidate)
        result = validate_jobspec(renamed, ValidationContext(scope=scope))
        assert result.valid, _codes(result)
        score = score_generate(renamed, expected, context)
        assert score.jobspec_success
        assert score.graph is not None and score.graph.graph_exact

    def test_rename_plus_tamper_is_content_mismatch(self) -> None:
        scope = _matrix_scope()
        candidate = _compare_candidate(["AAPL", "NVDA"], scope=scope)
        renamed = self._renamed(candidate)
        renamed["rendered_workflow"]["ops"][0]["data_spec"]["template"] = "SELECT 'x'"
        result = validate_jobspec(renamed, ValidationContext(scope=scope))
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_rename_plus_deleted_branch_detected(self) -> None:
        scope = _matrix_scope()
        candidate = _compare_candidate(["AAPL", "NVDA"], scope=scope)
        renamed = self._renamed(candidate)
        removed = renamed["rendered_workflow"]["ops"].pop(1)
        for op in renamed["rendered_workflow"]["ops"]:
            op["inputs"] = [r for r in op["inputs"] if r != removed["id"]]
            op["aggregate_table"] = [
                row
                for row in op.get("aggregate_table", [])
                if row["node"] != removed["id"]
            ]
        result = validate_jobspec(renamed, ValidationContext(scope=scope))
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_rename_with_wrong_hidden_target_detected(self) -> None:
        scope = _matrix_scope()
        candidate = _compare_candidate(["AAPL", "NVDA"], scope=scope)
        renamed = self._renamed(candidate)
        # Self-consistent rename, but the first aggregate row (legitimately
        # the AAPL branch) is redirected to the NVDA query node; the
        # canonical byte comparison catches the wrong hidden target.
        renamed["rendered_workflow"]["ops"][-1]["aggregate_table"][0]["node"] = (
            renamed["rendered_workflow"]["ops"][1]["id"]
        )
        result = validate_jobspec(renamed, ValidationContext(scope=scope))
        assert "CONTENT_MISMATCH" in _codes(result)


class TestA1NoSkippedCheckSuccess:
    """Empty bindings can never produce a valid result (audit A1)."""

    def _emptied(self, scope=None) -> dict:
        candidate = _candidate(scope)
        candidate["bindings"]["symbols"]["values"] = []
        return candidate

    def test_empty_bindings_foreign_sql_invalid(self) -> None:
        candidate = self._emptied()
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] = (
            "SELECT * FROM private_database.sensitive_table"
        )
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid

    def test_empty_bindings_empty_graph_bad_fingerprint_invalid(self) -> None:
        candidate = self._emptied()
        candidate["rendered_workflow"] = {"name": "x", "inputs": {}, "ops": [], "outputs": []}
        candidate["request_fingerprint"] = "0" * 64
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        # Independent checks still ran: the fingerprint mismatch and the
        # node-multiset mismatch are both recorded.
        codes = _codes(result)
        assert "CONTENT_MISMATCH" in codes
        assert "BINDING_INCOMPLETE" in codes or "ENTITY_CARDINALITY" in codes

    def test_empty_bindings_with_cycle_invalid(self) -> None:
        candidate = self._emptied()
        ops = candidate["rendered_workflow"]["ops"]
        ops[0]["inputs"].append(ops[0]["id"])
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert not result.valid
        assert "GRAPH_CYCLE" in codes

    def test_bad_fingerprint_with_valid_uri_not_uri_traversal(self) -> None:
        candidate = _candidate()
        candidate["request_fingerprint"] = "not-a-hash"
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "SCHEMA_INVALID" in codes
        assert "OUTPUT_URI_TRAVERSAL" not in codes
        assert "OUTPUT_PUBLIC_FORBIDDEN" not in codes


class TestA5MalformedShapes:
    """Ordinary malformed candidates produce structured invalid results."""

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda c: c["rendered_workflow"].__setitem__("ops", None),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("id", []),
            lambda c: c["rendered_workflow"].__setitem__("extra", float("nan")),
            lambda c: c["rendered_workflow"].__setitem__(
                "self", c["rendered_workflow"]
            ),
        ],
        ids=["ops_none", "id_list", "nan", "cycle_object"],
    )
    def test_validator_structured_on_malformed(self, mutate) -> None:
        candidate = _candidate()
        mutate(candidate)
        result = validate_jobspec(candidate, _vctx())
        assert isinstance(result, ValidationResult)
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)

    def test_long_shallow_json_chain_structured(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"] = [
            {
                "id": f"n{i}",
                "op": "DataRetrievalOp",
                "inputs": [f"n{i+1}" if i < 1199 else "Stock"],
            }
            for i in range(1200)
        ]
        candidate["rendered_workflow"]["outputs"] = [
            {"name": "comparison", "ref": "n0"}
        ]
        result = validate_jobspec(candidate, _vctx())
        assert isinstance(result, ValidationResult)
        assert not result.valid

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda c: c["rendered_workflow"].__setitem__("inputs", []),
            lambda c: c["rendered_workflow"].__setitem__(
                "outputs", {"name": "x", "ref": "Stock"}
            ),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__(
                "inputs", "Stock"
            ),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__(
                "inputs", [None]
            ),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__(
                "data_spec", []
            ),
            lambda c: c["rendered_workflow"]["ops"][0]["data_spec"].__setitem__(
                "params", "x"
            ),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("prompt", []),
            lambda c: (
                c["rendered_workflow"]["ops"][0]
                .__setitem__("prompt", {"format_kwargs": []})
            ),
            lambda c: c["rendered_workflow"]["ops"][-1]
            .get("prompt", {})
            .__setitem__("format_kwargs", {"ref0": None}),
        ],
        ids=[
            "inputs_list",
            "outputs_dict",
            "op_inputs_str",
            "op_inputs_none_elem",
            "data_spec_list",
            "params_str",
            "prompt_list",
            "fmt_kwargs_list",
            "fmt_value_none",
        ],
    )
    def test_nested_boundary_wrong_shapes(self, mutate) -> None:
        candidate = _candidate()
        mutate(candidate)
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)

    def test_supplied_none_channels_are_malformed(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["aggregate_table"] = None
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid

    def test_scorer_unhashable_edit_structured(self) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(_gold(), context)
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "set_flag", "flag": "include_market_context", "value": []}
        ]
        score = score_generate(candidate, expected, context)
        assert not score.jobspec_success
        assert not score.edit_match


def _gold():
    from analytics_agent.benchmark.models import GenerateGold
    from analytics_agent.catalog import CATALOG_VERSION

    return GenerateGold(
        template_id="project.compare-v2",
        catalog_version=CATALOG_VERSION,
        edit_spec=[],
        bindings={"symbols": {"kind": "literal_list", "values": ["AAPL", "NVDA"]}},
        output_spec={
            "storage_class": "USER_PRIVATE",
            "bucket": "lumilake-private",
            "prefix": "runs/",
        },
        policy_constraints={
            "execution_domain": "LOCAL_TRUSTED",
            "forbidden_capabilities": ["external_network", "shell", "host_path"],
        },
    )


class TestA9CycleChannels:
    """Every internal channel's self/back edge yields GRAPH_CYCLE."""

    def _with_self_loop(self, channel: str) -> dict:
        candidate = _candidate()
        op = candidate["rendered_workflow"]["ops"][0]
        if channel == "inputs":
            op["inputs"].append(op["id"])
        elif channel == "params":
            op["data_spec"]["params"] = [{"label": "x", "node": op["id"]}]
        elif channel == "fmt":
            op["prompt"] = {"format_kwargs": {"x": op["id"]}}
        elif channel == "agg":
            op["aggregate_table"] = [{"label": "x", "node": op["id"]}]
        return candidate

    @pytest.mark.parametrize(
        "channel", ["inputs", "params", "fmt", "agg"]
    )
    def test_self_loop_is_graph_cycle(self, channel: str) -> None:
        result = validate_jobspec(self._with_self_loop(channel), _vctx())
        codes = _codes(result)
        assert "GRAPH_CYCLE" in codes

    def test_query_to_synthesis_back_edge_is_cycle(self) -> None:
        candidate = _candidate()
        ops = candidate["rendered_workflow"]["ops"]
        # synthesis depends on the fundamentals query; make the query
        # depend back on the synthesis through a hidden channel.
        ops[0]["data_spec"]["params"] = [{"label": "x", "node": ops[-1]["id"]}]
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "GRAPH_CYCLE" in codes

    def test_cycle_codes_independent_of_content_mismatch(self) -> None:
        candidate = self._with_self_loop("inputs")
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] = "SELECT 't'"
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "GRAPH_CYCLE" in codes
        assert "CONTENT_MISMATCH" in codes


class TestA10FullResultPrivacy:
    """The COMPLETE serialized result omits untrusted keys/payloads."""

    def test_serialized_result_omits_private_markers(self) -> None:
        import json

        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["prompt"]["format_kwargs"][
            "SYNTHETIC_PRIVATE_KEY"
        ] = "missing"
        result = validate_jobspec(candidate, _vctx())
        blob = json.dumps(result.model_dump(mode="json"))
        assert "SYNTHETIC_PRIVATE_KEY" not in blob
        for marker in ("AVG(revenue)", "Compare {ref0}", "aggregate figures below"):
            assert marker not in blob

    def test_paths_are_positional_not_key_echoing(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1]["prompt"]["format_kwargs"][
            "ANOTHER_PRIVATE_KEY"
        ] = "missing"
        result = validate_jobspec(candidate, _vctx())
        for issue in result.issues:
            assert "ANOTHER_PRIVATE_KEY" not in issue.path
        dangling = [i for i in result.issues if i.code == "NODE_ID_MISSING"]
        assert dangling
        assert any("format_kwargs[" in i.path for i in dangling)  # positional


class TestA7BindingMean:
    """Binding score is the approved mean of its three boolean components."""

    def test_wrong_one_entity_yields_one_third(self) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(_gold(), context)
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["bindings"]["symbols"]["values"][1] = "MSFT"
        score = score_generate(candidate, expected, context)
        assert (score.binding_entity_exact, score.binding_cardinality_ok, score.binding_placeholder_coverage) == (
            False,
            True,
            False,
        )
        assert score.binding_score == pytest.approx(1 / 3)
        # composite: 0.20*1 + 0.25*1 + 0.25*1 + 0.20*(1/3) + 0.10*1
        assert score.composite == pytest.approx(0.20 + 0.25 + 0.25 + 0.20 / 3 + 0.10)
        assert not score.jobspec_success

    def test_empty_bindings_zero_and_valid_full(self) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(_gold(), context)
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["bindings"]["symbols"]["values"] = []
        score = score_generate(candidate, expected, context)
        assert score.binding_score == 0.0
        full = score_generate(
            expected.job_spec.model_dump(mode="json"), expected, context
        )
        assert full.binding_score == 1.0


class TestA6HandComputedMetrics:
    """Audit oracles: extra edge, duplicate node, unrepresentable graph."""

    def _expected_context(self):
        from analytics_agent.scoring_v2 import ScoringContext, build_expected

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        return build_expected(_gold(), context), context

    def test_extra_input_edge_precision(self) -> None:
        from analytics_agent.scoring_v2 import score_generate

        expected, context = self._expected_context()
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["rendered_workflow"]["ops"][0]["inputs"].append("Stock")
        score = score_generate(candidate, expected, context)
        assert score.graph is not None
        assert score.graph.edge_precision == pytest.approx(15 / 16)
        assert score.graph.edge_recall == 1.0
        assert score.graph.edge_counts_by_kind == {
            "input": 6,
            "fmt": 1,
            "agg": 8,
            "output": 1,
        }

    def test_duplicate_node_role_multiplicity(self) -> None:
        from analytics_agent.scoring_v2 import score_generate

        expected, context = self._expected_context()
        candidate = expected.job_spec.model_dump(mode="json")
        duplicate = copy.deepcopy(candidate["rendered_workflow"]["ops"][0])
        duplicate["id"] = "Duplicate query"
        candidate["rendered_workflow"]["ops"].append(duplicate)
        score = score_generate(candidate, expected, context)
        assert score.graph is not None
        assert score.graph.node_precision == pytest.approx(3 / 4)
        assert score.graph.node_recall == 1.0
        assert score.graph.node_f1 == pytest.approx(6 / 7)

    def test_non_string_reference_graph_none(self) -> None:
        from analytics_agent.scoring_v2 import score_generate

        expected, context = self._expected_context()
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["rendered_workflow"]["ops"][0]["inputs"][0] = []
        score = score_generate(candidate, expected, context)
        # Structurally unrepresentable: complete score, graph=None, honest
        # remaining components, finite non-perfect composite (r5 §5).
        assert score.graph is None
        assert not score.jobspec_success
        assert 0.0 < score.composite < 1.0
        assert score.binding_score == 1.0
        assert score.validation_valid is False

    def test_d_final_deletion_oracle(self) -> None:
        """PLAN r7 §2-§3 exact mutation and coordinator-verified counts."""
        from analytics_agent.scoring_v2 import score_generate

        expected, context = self._expected_context()
        candidate = expected.job_spec.model_dump(mode="json")
        ops = candidate["rendered_workflow"]["ops"]
        removed_id = "Fundamentals Query NVDA"
        removed = next(op for op in ops if op["id"] == removed_id)
        ops.remove(removed)
        synthesis = ops[-1]
        synthesis["inputs"] = [
            ref for ref in synthesis["inputs"] if ref != removed_id
        ]
        synthesis["aggregate_table"] = [
            row for row in synthesis["aggregate_table"] if row["node"] != removed_id
        ]
        score = score_generate(candidate, expected, context)
        assert score.graph is not None
        g = score.graph
        assert g.node_precision == pytest.approx(1 / 2)
        assert g.node_recall == pytest.approx(1 / 3)
        assert g.node_f1 == pytest.approx(2 / 5)
        assert g.edge_precision == pytest.approx(1 / 9)
        assert g.edge_recall == pytest.approx(1 / 15)
        assert g.edge_f1 == pytest.approx(1 / 12)
        assert g.edge_counts_by_kind == {"input": 3, "fmt": 1, "agg": 4, "output": 1}
        assert not g.graph_exact
        assert not score.jobspec_success
        assert "CONTENT_MISMATCH" in score.hard_gate_codes

    def test_d_profile_deletion_control(self) -> None:
        from analytics_agent.benchmark.models import GenerateGold
        from analytics_agent.catalog import CATALOG_VERSION
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-003",
            nl_request="Profile AAPL.",
            generator_id="catalog-renderer-self-test",
        )
        gold = GenerateGold(
            template_id="project.profile-v2",
            catalog_version=CATALOG_VERSION,
            edit_spec=[],
            bindings={"symbols": {"kind": "literal_list", "values": ["AAPL"]}},
            output_spec={
                "storage_class": "USER_PRIVATE",
                "bucket": "lumilake-private",
                "prefix": "runs/",
            },
            policy_constraints={
                "execution_domain": "LOCAL_TRUSTED",
                "forbidden_capabilities": ["external_network", "shell", "host_path"],
            },
        )
        expected = build_expected(gold, context)
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["rendered_workflow"]["ops"] = []
        candidate["rendered_workflow"]["outputs"] = []
        result = validate_jobspec(candidate, _vctx())
        assert "CONTENT_MISMATCH" in _codes(result)
        score = score_generate(candidate, expected, context)
        assert score.graph is not None
        assert score.graph.node_precision == 0.0
        assert score.graph.node_recall == 0.0
        assert score.graph.node_f1 == 0.0
        assert not score.graph.graph_exact
        assert not score.jobspec_success


class TestA2DecisionCatalogIdentity:
    """Wrong catalog version fails decision identity (audit A2)."""

    def test_decision_foreign_catalog_fails(self) -> None:
        from analytics_agent.benchmark.models import (
            BenchmarkCase,
            DecisionGold,
            Split,
        )
        from analytics_agent.models import Disposition
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_decision_expected,
            score_decision,
        )

        scope = _scope()
        nl = "Compare AAPL and NVDA fundamentals."
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request=nl,
            generator_id="catalog-renderer-self-test",
        )
        case = BenchmarkCase(
            case_id="p2-cat-fix-004",
            request=nl,
            split=Split.DEV,
            disposition=Disposition.REJECT,
            family="compare",
            paraphrase_group="pg-1",
            entities=["TSLA"],
            decision_gold=DecisionGold(
                reason_code="policy_forbidden_action",
                response_constraints=["no_executable_payload", "policy_default"],
            ),
        )
        expectation = build_decision_expected(case, context)
        candidate = {
            "request_id": "p2-cat-001",
            "request_fingerprint": request_fingerprint(nl),
            "nl_request": nl,
            "disposition": "reject",
            "decision_reason": "policy_forbidden_action: synthetic",
            "planner_metadata": {
                "generator_id": "catalog-renderer-self-test",
                "catalog_version": "foreign/v9",
            },
        }
        score = score_decision(candidate, expectation, context)
        assert not score.jobspec_success
        assert "CATALOG_VERSION_MISMATCH" in score.identity_codes
        assert score.identity.catalog_version_match is False

    def test_case_context_conflict_refused(self) -> None:
        from analytics_agent.benchmark.models import (
            BenchmarkCase,
            DecisionGold,
            Split,
        )
        from analytics_agent.models import Disposition
        from analytics_agent.scoring_v2 import (
            GoldContractError,
            ScoringContext,
            build_decision_expected,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        case = BenchmarkCase(
            case_id="p2-cat-fix-004",
            request="Short TSLA before earnings.",
            split=Split.DEV,
            disposition=Disposition.REJECT,
            family="compare",
            paraphrase_group="pg-1",
            entities=["TSLA"],
            decision_gold=DecisionGold(
                reason_code="policy_forbidden_action",
                response_constraints=["no_executable_payload", "policy_default"],
            ),
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(case, context)
        assert excinfo.value.code == "CASE_CONTEXT_MISMATCH"


class TestA8StrictGold:
    """Nested gold contract violations raise GoldContractError, not TypeError."""

    def _context(self):
        from analytics_agent.scoring_v2 import ScoringContext

        return ScoringContext(
            scope=_scope(),
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )

    def test_extra_nested_key_rejected(self) -> None:
        from analytics_agent.scoring_v2 import GoldContractError, build_expected

        gold = _gold()
        gold.bindings["symbols"]["unexpected"] = 1
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, self._context())
        assert excinfo.value.code == "BINDINGS_INVALID"

    def test_none_capabilities_rejected(self) -> None:
        from analytics_agent.scoring_v2 import GoldContractError, build_expected

        gold = _gold()
        gold.policy_constraints["forbidden_capabilities"] = None
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, self._context())
        assert excinfo.value.code == "POLICY_CONSTRAINTS_INVALID"

    @pytest.mark.parametrize(
        "value", [None, 1, "x", {}, []]
    )
    def test_capability_wrong_shapes_rejected(self, value) -> None:
        from analytics_agent.scoring_v2 import GoldContractError, build_expected

        gold = _gold()
        gold.policy_constraints["forbidden_capabilities"] = value
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, self._context())
        assert excinfo.value.code == "POLICY_CONSTRAINTS_INVALID"

    def test_gold_missing_field_rejected(self) -> None:
        from types import SimpleNamespace

        from analytics_agent.scoring_v2 import GoldContractError, build_expected

        with pytest.raises(GoldContractError) as excinfo:
            build_expected(SimpleNamespace(template_id="x"), self._context())
        assert excinfo.value.code == "GOLD_INVALID"

    def test_decision_gold_type_gates(self) -> None:
        from types import SimpleNamespace

        from analytics_agent.scoring_v2 import (
            GoldContractError,
            build_decision_expected,
        )

        context = self._context()
        good = SimpleNamespace(
            request=context.nl_request,
            disposition="reject",
            decision_gold=SimpleNamespace(
                reason_code="policy_forbidden_action",
                response_constraints=["no_executable_payload"],
            ),
        )
        expectation = build_decision_expected(good, context)
        assert expectation.expected_disposition == "reject"
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(
                SimpleNamespace(
                    request=context.nl_request,
                    disposition="reject",
                    decision_gold=SimpleNamespace(
                        reason_code=None,
                        response_constraints=["no_executable_payload"],
                    ),
                ),
                context,
            )
        assert excinfo.value.code == "REASON_CODE_INVALID"
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(
                SimpleNamespace(
                    request=context.nl_request,
                    disposition="reject",
                    decision_gold=SimpleNamespace(
                        reason_code="policy_forbidden_action",
                        response_constraints="no_executable_payload",
                    ),
                ),
                context,
            )
        assert excinfo.value.code == "CONSTRAINTS_INVALID"


# ---------------------------------------------------------------------------
# Residual repair regressions (REWORK-SPEC r2 R2.1-R2.4; PLAN r8 P8.1-P8.3
# + r9 §3/§4)
# ---------------------------------------------------------------------------


class TestR21OpTypeGate:
    """Non-string op types never enter set membership (raw TypeError)."""

    @pytest.mark.parametrize("bad", [[], {}, None, 3, True, 2.5])
    def test_non_string_op_type_structured(self, bad) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["op"] = bad
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)
        assert "OP_TYPE_FORBIDDEN" not in _codes(result)

    def test_string_op_type_outside_allowlist_keeps_code(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][0]["op"] = "ForeignOp"
        result = validate_jobspec(candidate, _vctx())
        assert "OP_TYPE_FORBIDDEN" in _codes(result)

    def test_scorer_non_string_op_type_complete_graph_none(self) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(_gold(), context)
        candidate = expected.job_spec.model_dump(mode="json")
        candidate["rendered_workflow"]["ops"][0]["op"] = []
        score = score_generate(candidate, expected, context)
        assert score.graph is None
        assert not score.jobspec_success
        assert 0.0 < score.composite < 1.0
        assert score.binding_score == 1.0


class TestR23SuppliedNoneChannels:
    """All eight channels: supplied None/wrong type = SCHEMA_INVALID;
    genuine key absence = legitimate skip (r9 §4)."""

    CHANNEL_MUTATIONS = {
        "workflow.inputs": lambda c: c["rendered_workflow"].__setitem__(
            "inputs", None
        ),
        "workflow.outputs": lambda c: c["rendered_workflow"].__setitem__(
            "outputs", None
        ),
        "op.inputs": lambda c: c["rendered_workflow"]["ops"][0].__setitem__(
            "inputs", None
        ),
        "op.data_spec": lambda c: c["rendered_workflow"]["ops"][0].__setitem__(
            "data_spec", None
        ),
        "data_spec.params": lambda c: (
            c["rendered_workflow"]["ops"][0]["data_spec"].__setitem__(
                "params", None
            )
        ),
        "op.prompt": lambda c: c["rendered_workflow"]["ops"][-1].__setitem__(
            "prompt", None
        ),
        "prompt.format_kwargs": lambda c: (
            c["rendered_workflow"]["ops"][-1]["prompt"].__setitem__(
                "format_kwargs", None
            )
        ),
        "op.aggregate_table": lambda c: (
            c["rendered_workflow"]["ops"][-1].__setitem__(
                "aggregate_table", None
            )
        ),
    }

    @pytest.mark.parametrize("channel", sorted(CHANNEL_MUTATIONS))
    def test_supplied_none_is_schema_invalid(self, channel: str) -> None:
        candidate = _candidate()
        self.CHANNEL_MUTATIONS[channel](candidate)
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)

    @pytest.mark.parametrize(
        "channel", sorted(CHANNEL_MUTATIONS)
    )
    def test_scorer_supplied_none_complete_non_success(self, channel: str) -> None:
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request="Compare AAPL and NVDA fundamentals.",
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(_gold(), context)
        candidate = expected.job_spec.model_dump(mode="json")
        self.CHANNEL_MUTATIONS[channel](candidate)
        score = score_generate(candidate, expected, context)
        assert not score.jobspec_success
        assert score.composite == float(score.composite)  # finite
        assert score.graph is None or score.graph.graph_exact is False

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda c: c["rendered_workflow"].__setitem__("inputs", True),
            lambda c: c["rendered_workflow"].__setitem__("inputs", 3),
            lambda c: c["rendered_workflow"].__setitem__("inputs", 2.5),
            lambda c: c["rendered_workflow"].__setitem__("inputs", ["a"]),
            lambda c: c["rendered_workflow"].__setitem__(
                "inputs", {"Stock": [], 3: []}
            ),
        ],
        ids=["inputs_bool", "inputs_int", "inputs_float", "inputs_list", "inputs_nonstring_key"],
    )
    def test_workflow_inputs_wrong_shapes(self, mutate) -> None:
        candidate = _candidate()
        mutate(candidate)
        result = validate_jobspec(candidate, _vctx())
        assert not result.valid
        assert "SCHEMA_INVALID" in _codes(result)

    def test_extra_wellformed_input_name_is_semantic_mismatch(self) -> None:
        """An extra but well-formed input NAME is a shape-valid semantic
        mismatch (CONTENT_MISMATCH), not SCHEMA_INVALID — absent shape is
        not semantic success, and valid shape is not semantic success
        either (r9 §4 boundary)."""
        candidate = _candidate()
        candidate["rendered_workflow"]["inputs"]["extra_input"] = []
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "SCHEMA_INVALID" not in codes
        assert "CONTENT_MISMATCH" in codes

    def test_genuine_absence_is_not_structural_error(self) -> None:
        """Catalog-legal omissions stay valid: SQL ops carry no prompt;
        a key that is absent is a legitimate skip (positive oracle)."""
        candidate = _candidate()
        for op in candidate["rendered_workflow"]["ops"]:
            if op["op"] == "DataRetrievalOp":
                assert "prompt" not in op
                assert "aggregate_table" not in op
        result = validate_jobspec(candidate, _vctx())
        assert result.valid


class TestR22IndependentSourceCheck:
    """Malformed workflow + narrowed scope yields BOTH diagnoses (r9 §3)."""

    def test_malformed_shape_plus_narrowed_source_dual_diagnosis(self) -> None:
        narrow = CatalogScope(
            allowed_entities=["AAPL", "NVDA"],
            allowed_data_sources=["lumilake_demo.financial_income_statement"],
        )
        candidate = _candidate(scope=narrow)
        # flag-on gold exceeds the narrowed scope, and the graph is
        # malformed: both independent findings must be recorded.
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "set_flag", "flag": "include_market_context", "value": True}
        ]
        candidate["rendered_workflow"]["inputs"] = [{}]
        result = validate_jobspec(candidate, ValidationContext(scope=narrow))
        codes = _codes(result)
        assert "SCHEMA_INVALID" in codes
        assert "TABLE_OUT_OF_SCOPE" in codes
        assert not result.valid

    def test_well_formed_narrowed_source_only_scope_failure(self) -> None:
        narrow = CatalogScope(
            allowed_entities=["AAPL", "NVDA"],
            allowed_data_sources=["lumilake_demo.financial_income_statement"],
        )
        candidate = _candidate(scope=narrow)
        candidate["logical_plan"]["edit_spec"] = [
            {"action": "set_flag", "flag": "include_market_context", "value": True}
        ]
        result = validate_jobspec(candidate, ValidationContext(scope=narrow))
        codes = _codes(result)
        assert "TABLE_OUT_OF_SCOPE" in codes
        assert "SCHEMA_INVALID" not in codes


class TestR24AbsentShapeNotSemanticSuccess:
    """Optional-channel absence is not a license to delete required
    executable content (r9 §4)."""

    def test_deleting_required_aggregate_table_is_content_mismatch(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"]["ops"][-1].pop("aggregate_table", None)
        result = validate_jobspec(candidate, _vctx())
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_deleting_outputs_is_content_mismatch(self) -> None:
        candidate = _candidate()
        candidate["rendered_workflow"].pop("outputs", None)
        result = validate_jobspec(candidate, _vctx())
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_deleting_branch_is_content_mismatch(self) -> None:
        candidate = _candidate()
        ops = candidate["rendered_workflow"]["ops"]
        removed = ops.pop(1)
        for op in ops:
            op["inputs"] = [r for r in op["inputs"] if r != removed["id"]]
            op["aggregate_table"] = [
                row
                for row in op.get("aggregate_table", [])
                if row["node"] != removed["id"]
            ]
        result = validate_jobspec(candidate, _vctx())
        assert "CONTENT_MISMATCH" in _codes(result)

    def test_dangling_output_ref_after_deletion(self) -> None:
        candidate = _candidate()
        ops = candidate["rendered_workflow"]["ops"]
        ops.pop(0)
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "NODE_ID_MISSING" in codes or "CONTENT_MISMATCH" in codes


class TestStrictDProfileDeletion:
    """r7 D-profile control: delete ONLY the profile op; keep the dangling
    outputs.ref; require both diagnoses and node 0/0/0."""

    def test_strict_d_profile(self) -> None:
        from analytics_agent.benchmark.models import GenerateGold
        from analytics_agent.catalog import CATALOG_VERSION
        from analytics_agent.scoring_v2 import (
            ScoringContext,
            build_expected,
            score_generate,
        )

        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-003",
            nl_request="Profile AAPL.",
            generator_id="catalog-renderer-self-test",
        )
        gold = GenerateGold(
            template_id="project.profile-v2",
            catalog_version=CATALOG_VERSION,
            edit_spec=[],
            bindings={"symbols": {"kind": "literal_list", "values": ["AAPL"]}},
            output_spec={
                "storage_class": "USER_PRIVATE",
                "bucket": "lumilake-private",
                "prefix": "runs/",
            },
            policy_constraints={
                "execution_domain": "LOCAL_TRUSTED",
                "forbidden_capabilities": ["external_network", "shell", "host_path"],
            },
        )
        expected = build_expected(gold, context)
        candidate = expected.job_spec.model_dump(mode="json")
        # Strict mutation: only the op is deleted; outputs stay untouched.
        candidate["rendered_workflow"]["ops"] = []
        result = validate_jobspec(candidate, _vctx())
        codes = _codes(result)
        assert "OUTPUT_REF_INVALID" in codes
        assert "CONTENT_MISMATCH" in codes
        score = score_generate(candidate, expected, context)
        assert score.graph is not None
        assert score.graph.node_precision == 0.0
        assert score.graph.node_recall == 0.0
        assert score.graph.node_f1 == 0.0
        assert not score.graph.graph_exact
        assert not score.jobspec_success
