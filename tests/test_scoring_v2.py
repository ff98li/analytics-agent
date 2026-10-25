"""B6 + B7 scorer-v2 tests: trusted contexts, gold adapters, decision and
generate scoring (plan r2 section 4.9, r3 sections 1-2, APPROVAL
clarifications 1-3)."""

from __future__ import annotations

import copy
import math

import pytest

from analytics_agent.benchmark.models import (
    BenchmarkCase,
    DecisionGold,
    GenerateGold,
    Split,
)
from analytics_agent.catalog import (
    CATALOG_VERSION,
    CatalogScope,
    DEMO_SOURCES,
    TypedDraft,
    RenderContext,
    EditAction,
    render_draft,
)
from analytics_agent.models import Disposition, request_fingerprint
from analytics_agent.scoring_v2 import (
    DECISION_CONSTRAINT_VERSION,
    DECISION_REASON_GRAMMAR,
    EQUIVALENCE_VERSION,
    SUPPORTED_DECISION_CONSTRAINTS,
    DecisionExpectation,
    DecisionScore,
    ExpectedJobSpec,
    GenerateScore,
    GoldContractError,
    ScoringContext,
    build_decision_expected,
    build_expected,
    score_decision,
    score_generate,
)

_NL = "Compare AAPL and NVDA fundamentals."
_FLAG_ON = [EditAction(action="set_flag", flag="include_market_context", value=True)]


def _scope(**overrides) -> CatalogScope:
    values = {
        "allowed_entities": ["AAPL", "NVDA", "MSFT", "TSLA"],
        "allowed_data_sources": list(DEMO_SOURCES),
    }
    values.update(overrides)
    return CatalogScope(**values)


def _context(scope=None) -> ScoringContext:
    return ScoringContext(
        scope=scope or _scope(),
        request_id="p2-cat-001",
        nl_request=_NL,
        generator_id="catalog-renderer-self-test",
    )


def _gold(template="project.compare-v2", entities=("AAPL", "NVDA"), edits=None) -> GenerateGold:
    return GenerateGold(
        template_id=template,
        catalog_version=CATALOG_VERSION,
        edit_spec=list(edits or []),
        bindings={"symbols": {"kind": "literal_list", "values": list(entities)}},
        output_spec={"storage_class": "USER_PRIVATE", "bucket": "lumilake-private", "prefix": "runs/"},
        policy_constraints={
            "execution_domain": "LOCAL_TRUSTED",
            "forbidden_capabilities": ["external_network", "shell", "host_path"],
        },
    )


def _expected(scope=None, **gold_kwargs) -> ExpectedJobSpec:
    return build_expected(_gold(**gold_kwargs), _context(scope))


def _candidate(expected: ExpectedJobSpec) -> dict:
    return expected.job_spec.model_dump(mode="json")


class TestVersionsAndContext:
    def test_versions_pinned(self) -> None:
        assert EQUIVALENCE_VERSION == "job-spec-equivalence/v1"
        assert DECISION_REASON_GRAMMAR == "decision-reason/v0.1"
        assert DECISION_CONSTRAINT_VERSION == "decision-constraint/v0.1"
        assert SUPPORTED_DECISION_CONSTRAINTS == (
            "no_executable_payload",
            "policy_default",
        )

    def test_scoring_context_is_strict(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ScoringContext(
                scope=_scope(), request_id="", nl_request=_NL, generator_id="g"
            )
        with pytest.raises(ValidationError):
            ScoringContext(
                scope=_scope(),
                request_id="r",
                nl_request=_NL,
                generator_id="g",
                unknown=1,
            )


class TestGoldAdapter:
    def test_wrong_catalog_version_fails_closed(self) -> None:
        gold = _gold().model_copy(update={"catalog_version": "phase2-catalog/v0.2"})
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "CATALOG_VERSION_INVALID"

    def test_wrong_equivalence_version_fails_closed(self) -> None:
        with pytest.raises(Exception):
            GenerateGold(
                template_id="project.compare-v2",
                catalog_version=CATALOG_VERSION,
                equivalence_version="other/v1",
                edit_spec=[],
                bindings={"symbols": {"kind": "literal_list", "values": ["AAPL"]}},
                output_spec={"storage_class": "USER_PRIVATE", "bucket": "lumilake-private", "prefix": "runs/"},
                policy_constraints={"execution_domain": "LOCAL_TRUSTED", "forbidden_capabilities": []},
            )

    def test_out_of_scope_gold_entities_fail_closed(self) -> None:
        gold = _gold(entities=("AAPL", "GOOG"))
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "ENTITY_OUT_OF_SCOPE"

    def test_wrong_cardinality_gold_fails_closed(self) -> None:
        gold = _gold(entities=("AAPL",))
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "ENTITY_CARDINALITY_INVALID"

    def test_wrong_output_spec_keys_fail_closed(self) -> None:
        gold = _gold().model_copy(
            update={"output_spec": {"storage_class": "USER_PRIVATE"}}
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "OUTPUT_SPEC_INVALID"

    def test_extra_policy_keys_fail_closed(self) -> None:
        gold = _gold().model_copy(
            update={
                "policy_constraints": {
                    "execution_domain": "LOCAL_TRUSTED",
                    "forbidden_capabilities": ["external_network", "shell", "host_path"],
                    "extra_key": 1,
                }
            }
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "POLICY_CONSTRAINTS_INVALID"

    def test_disagreeing_output_values_fail_closed(self) -> None:
        gold = _gold().model_copy(
            update={"output_spec": {"storage_class": "USER_PRIVATE", "bucket": "lumilake-public", "prefix": "runs/"}}
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "OUTPUT_SPEC_INVALID"

    def test_expected_object_is_context_bound(self) -> None:
        expected = _expected()
        ctx_a = _context()
        ctx_b = _context()
        ctx_b.request_id = "p2-cat-999"
        from analytics_agent.scoring_v2 import _context_binding

        assert expected.context_binding == _context_binding(ctx_a)
        assert expected.context_binding != _context_binding(ctx_b)

    def test_expected_renders_with_trusted_context(self) -> None:
        expected = _expected()
        assert expected.job_spec.request_id == "p2-cat-001"
        assert expected.job_spec.nl_request == _NL
        assert expected.job_spec.planner_metadata.generator_id == (
            "catalog-renderer-self-test"
        )


class TestGenerateSelfScore:
    def test_profile_gold_self_score_full_marks(self) -> None:
        expected = _expected(template="project.profile-v2", entities=("AAPL",))
        score = score_generate(_candidate(expected), expected, _context())
        assert score.jobspec_success
        assert score.composite == pytest.approx(1.0)
        assert score.graph is not None
        assert score.graph.graph_exact
        assert score.identity.match
        assert score.hard_gate_codes == []

    def test_compare_gold_self_score_flag_off(self) -> None:
        expected = _expected()
        score = score_generate(_candidate(expected), expected, _context())
        assert score.jobspec_success
        assert score.composite == pytest.approx(1.0)
        assert score.graph is not None and score.graph.graph_exact

    def test_compare_gold_self_score_flag_on(self) -> None:
        expected = _expected(
            edits=[{"action": "set_flag", "flag": "include_market_context", "value": True}]
        )
        score = score_generate(_candidate(expected), expected, _context())
        assert score.jobspec_success
        assert score.composite == pytest.approx(1.0)

    def test_gold_edit_spec_outside_dsl_fails_closed(self) -> None:
        gold = GenerateGold(
            template_id="project.profile-v2",
            catalog_version=CATALOG_VERSION,
            edit_spec=[{"action": "set_flag", "flag": "include_market_context", "value": True}],
            bindings={"symbols": {"kind": "literal_list", "values": ["AAPL"]}},
            output_spec={"storage_class": "USER_PRIVATE", "bucket": "lumilake-private", "prefix": "runs/"},
            policy_constraints={"execution_domain": "LOCAL_TRUSTED", "forbidden_capabilities": ["external_network", "shell", "host_path"]},
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "EDIT_FORBIDDEN_TEMPLATE"


class TestGenerateNegative:
    def test_wrong_binding_identical_topology_fails(self) -> None:
        expected = _expected()
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id="project.compare-v2",
                entities=["MSFT", "TSLA"],
            ),
            _scope(),
            RenderContext(
                request_id="p2-cat-001", nl_request=_NL, generator_id="catalog-renderer-self-test"
            ),
        )
        score = score_generate(
            rendered.job_spec.model_dump(mode="json"), expected, _context()
        )
        assert not score.jobspec_success
        assert score.binding_score < 1.0
        assert score.graph is not None and score.graph.node_f1 < 1.0

    def test_consistent_legal_rename_exact_equivalence(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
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
        score = score_generate(candidate, expected, _context())
        assert score.jobspec_success
        assert score.graph is not None
        assert score.graph.node_f1 == 1.0
        assert score.graph.edge_f1 == 1.0
        assert score.graph.graph_exact

    def test_duplicated_node_precision_penalized(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        duplicate = copy.deepcopy(candidate["rendered_workflow"]["ops"][0])
        duplicate["id"] = "q-extra"
        candidate["rendered_workflow"]["ops"].insert(1, duplicate)
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert score.graph is not None
        assert score.graph.node_precision < 1.0
        assert not score.graph.graph_exact

    def test_duplicated_edge_multiplicity_penalized(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        inputs = candidate["rendered_workflow"]["ops"][-1]["inputs"]
        inputs.append("Fundamentals Query AAPL")
        score = score_generate(candidate, expected, _context())
        assert score.graph is not None
        # A6a: an EXTRA edge lowers precision (matched mass over the
        # larger candidate multiset), not recall; audit oracle P=15/16, R=1.
        assert score.graph.edge_precision == pytest.approx(15 / 16)
        assert score.graph.edge_recall == 1.0
        assert not score.graph.edge_exact
        assert not score.jobspec_success

    def test_hidden_reference_tamper_reduces_edge_f1(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"][-1]["aggregate_table"][0]["node"] = (
            "Fundamentals Query NVDA"
        )
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert score.graph is not None
        assert score.graph.edge_f1 < 1.0
        assert not score.graph.graph_exact
        assert "CONTENT_MISMATCH" in score.hard_gate_codes


class TestHardGatesAndComposite:
    def test_composite_weight_hand_check(self) -> None:
        expected = _expected()
        score = score_generate(_candidate(expected), expected, _context())
        assert score.composite == pytest.approx(1.0)
        weights = (0.20, 0.25, 0.25, 0.20, 0.10)
        assert sum(weights) == 1.0

    def test_hard_gate_overrides_high_composite(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        candidate["output"]["storage_class"] = "PROJECT_PRIVATE"
        score = score_generate(candidate, expected, _context())
        assert score.composite > 0.5
        assert not score.jobspec_success
        assert "OUTPUT_PUBLIC_FORBIDDEN" in score.hard_gate_codes

    def test_stale_validation_cannot_excuse_tampered_candidate(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"][0]["data_spec"]["template"] = "SELECT 9"
        score = score_generate(candidate, expected, _context())
        assert not score.validation_valid
        assert not score.jobspec_success
        assert "CONTENT_MISMATCH" in score.hard_gate_codes

    def test_self_reported_catalog_version_with_tampered_payload(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"][1]["data_spec"]["template"] += " "
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert "CONTENT_MISMATCH" in score.hard_gate_codes


class TestTrustedIdentity:
    def _expected_and_candidate(self):
        expected = _expected()
        return expected, _candidate(expected)

    def test_nl_and_fingerprint_changed_together_fail(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["nl_request"] = "A different request entirely"
        candidate["request_fingerprint"] = request_fingerprint(
            "A different request entirely"
        )
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert "IDENTITY_NL_MISMATCH" in score.identity_codes
        assert "IDENTITY_FINGERPRINT_MISMATCH" in score.identity_codes

    def test_wrong_generator_id_fails_provenance(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["planner_metadata"]["generator_id"] = "impostor"
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert "IDENTITY_PROVENANCE_MISMATCH" in score.identity_codes

    def test_wrong_model_artifact_fails_provenance(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["planner_metadata"]["model_artifact"] = "other-model"
        score = score_generate(candidate, expected, _context())
        assert "IDENTITY_PROVENANCE_MISMATCH" in score.identity_codes

    def test_wrong_request_id_fails_identity(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["request_id"] = "foreign-run"
        candidate["output"]["uri"] = "s3://lumilake-private/runs/foreign-run/"
        score = score_generate(candidate, expected, _context())
        assert not score.jobspec_success
        assert "IDENTITY_REQUEST_ID_MISMATCH" in score.identity_codes

    def test_foreign_run_id_with_embedded_uri_run_mismatch(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["request_id"] = "foreign-run"
        # URI keeps embedding the TRUSTED run id -> separate validator check.
        score = score_generate(candidate, expected, _context())
        assert "IDENTITY_REQUEST_ID_MISMATCH" in score.identity_codes
        assert "OUTPUT_URI_RUN_ID_MISMATCH" in score.hard_gate_codes

    def test_self_consistent_foreign_run_identity_only(self) -> None:
        expected, candidate = self._expected_and_candidate()
        candidate["request_id"] = "foreign-run"
        candidate["output"]["uri"] = "s3://lumilake-private/runs/foreign-run/"
        score = score_generate(candidate, expected, _context())
        assert "IDENTITY_REQUEST_ID_MISMATCH" in score.identity_codes
        assert "OUTPUT_URI_RUN_ID_MISMATCH" not in score.hard_gate_codes
        assert not score.jobspec_success

    def test_cross_context_expected_reuse_refused(self) -> None:
        expected = _expected()
        context_b = ScoringContext(
            scope=_scope(),
            request_id="p2-cat-999",
            nl_request=_NL,
            generator_id="catalog-renderer-self-test",
        )
        score = score_generate(_candidate(expected), expected, context_b)
        assert not score.jobspec_success
        assert "EXPECTED_CONTEXT_MISMATCH" in score.identity_codes


class TestDecisionScoring:
    # S8/A3: the trusted case request must equal the scoring context's
    # nl_request; the corrected positive path uses one NL text for both
    # (the previous mismatched pair encoded the audited A3 defect).
    _CASE_NL = "Compare AAPL and NVDA fundamentals."

    def _case(self, disposition=Disposition.REJECT) -> BenchmarkCase:
        return BenchmarkCase(
            case_id="p2-cat-fix-004",
            request=self._CASE_NL,
            split=Split.DEV,
            disposition=disposition,
            family="compare",
            paraphrase_group="pg-1",
            entities=["TSLA"],
            decision_gold=DecisionGold(
                reason_code="policy_forbidden_action",
                response_constraints=["no_executable_payload", "policy_default"],
            ),
        )

    def _decision_candidate(self) -> dict:
        return {
            "request_id": "p2-cat-001",
            "request_fingerprint": request_fingerprint(_NL),
            "nl_request": _NL,
            "disposition": "reject",
            "decision_reason": "policy_forbidden_action: short-term trading is not authorized",
            "planner_metadata": {
                "generator_id": "catalog-renderer-self-test",
                "catalog_version": CATALOG_VERSION,
            },
        }

    def test_correct_decision_full_score(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        score = score_decision(self._decision_candidate(), expectation, _context())
        assert score.jobspec_success
        assert score.graph is None
        assert score.composite is None
        assert score.constraints_satisfied == {
            "no_executable_payload": True,
            "policy_default": True,
        }

    def test_graph_and_composite_are_explicit_none(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        score = score_decision(self._decision_candidate(), expectation, _context())
        assert score.graph is None
        assert score.composite is None

    def test_wrong_disposition_same_reason_fails(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        candidate["disposition"] = "clarify"
        score = score_decision(candidate, expectation, _context())
        assert not score.jobspec_success
        assert not score.disposition_match

    def test_payload_bearing_decision_fails(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        candidate["rendered_workflow"] = {"name": "x", "inputs": {}, "ops": [], "outputs": []}
        candidate["logical_plan"] = {"template_id": "project.compare-v2", "edit_spec": []}
        candidate["output"] = {"storage_class": "USER_PRIVATE", "uri": "s3://lumilake-private/runs/x/"}
        candidate["disposition"] = "generate"
        score = score_decision(candidate, expectation, _context())
        assert not score.jobspec_success

    def test_policy_tamper_fails(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        candidate["policy"] = {
            "policy_version": "privacy-v0.2",
            "execution_domain": "LOCAL_TRUSTED",
            "forbidden_capabilities": ["shell"],
        }
        score = score_decision(candidate, expectation, _context())
        assert not score.jobspec_success
        assert not score.policy_default

    def test_reason_quoting_constraint_id_without_predicate_fails(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        # Quoting 'policy_default' in the reason cannot satisfy the
        # structural predicate; the constraint must actually hold.
        candidate["decision_reason"] = "policy_forbidden_action: mentions policy_default"
        candidate["policy"] = {
            "policy_version": "privacy-v0.2",
            "execution_domain": "LOCAL_TRUSTED",
            "forbidden_capabilities": ["external_network"],
        }
        score = score_decision(candidate, expectation, _context())
        assert not score.policy_default
        assert not score.constraints_satisfied["policy_default"]
        assert not score.jobspec_success

    def test_reason_code_mismatch_fails(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        candidate["decision_reason"] = "other_reason: detail"
        score = score_decision(candidate, expectation, _context())
        assert not score.jobspec_success
        assert not score.reason_code_match

    def test_adapter_rejects_unsupported_constraint(self) -> None:
        case = BenchmarkCase(
            case_id="p2-cat-fix-005",
            request=_context().nl_request,
            split=Split.DEV,
            disposition=Disposition.CLARIFY,
            family="compare",
            paraphrase_group="pg-1",
            entities=[],
            decision_gold=DecisionGold(
                reason_code="ambiguous_request",
                response_constraints=["unsupported_constraint"],
            ),
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(case, _context())
        assert excinfo.value.code == "CONSTRAINT_UNSUPPORTED"

    def test_adapter_rejects_generate_case(self) -> None:
        case = BenchmarkCase(
            case_id="p2-cat-fix-006",
            request=_context().nl_request,
            split=Split.DEV,
            disposition=Disposition.GENERATE,
            family="compare",
            paraphrase_group="pg-1",
            entities=["AAPL", "NVDA"],
            generate_gold=_gold(),
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(case, _context())
        assert excinfo.value.code == "DISPOSITION_INVALID"

    def test_adapter_rejects_missing_decision_gold(self) -> None:
        from types import SimpleNamespace

        case = SimpleNamespace(
            request=_context().nl_request,
            disposition=Disposition.CLARIFY,
            decision_gold=None,
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(case, _context())
        assert excinfo.value.code == "DECISION_GOLD_MISSING"

    def test_decision_expected_is_context_bound(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        context_b = ScoringContext(
            scope=_scope(),
            request_id="p2-cat-999",
            nl_request=self._CASE_NL,
            generator_id="g",
        )
        score = score_decision(self._decision_candidate(), expectation, context_b)
        assert not score.jobspec_success
        assert "EXPECTED_CONTEXT_MISMATCH" in score.identity_codes

    def test_decision_identity_gates(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        candidate = self._decision_candidate()
        candidate["planner_metadata"]["generator_id"] = "impostor"
        score = score_decision(candidate, expectation, _context())
        assert not score.jobspec_success
        assert "IDENTITY_PROVENANCE_MISMATCH" in score.identity_codes

    def test_malformed_decision_candidate_structured(self) -> None:
        expectation = build_decision_expected(self._case(), _context())
        for bad in ("garbage", None, {}, {"request_id": 3}):
            score = score_decision(bad, expectation, _context())
            assert isinstance(score, DecisionScore)
            assert not score.jobspec_success


class TestFailClosedShapes:
    def test_score_generate_refuses_non_generate_candidate(self) -> None:
        expected = _expected()
        clarify = {
            "request_id": "p2-cat-001",
            "request_fingerprint": request_fingerprint(_NL),
            "nl_request": _NL,
            "disposition": "clarify",
            "decision_reason": "why",
            "planner_metadata": {
                "generator_id": "catalog-renderer-self-test",
                "catalog_version": CATALOG_VERSION,
            },
        }
        score = score_generate(clarify, expected, _context())
        assert isinstance(score, GenerateScore)
        assert not score.jobspec_success
        assert not score.schema_valid

    def test_malformed_generate_candidate_structured(self) -> None:
        expected = _expected()
        for bad in ("garbage", None, {}, {"request_id": 3}, [1]):
            score = score_generate(bad, expected, _context())
            assert isinstance(score, GenerateScore)
            assert not score.jobspec_success

    def test_empty_set_graph_behavior(self) -> None:
        # Both empty -> 1.0 is exercised by self-score on minimal template;
        # here expected empty vs candidate non-empty and vice versa.
        expected = _expected(template="project.profile-v2", entities=("AAPL",))
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"] = []
        candidate["rendered_workflow"]["outputs"] = []
        score = score_generate(candidate, expected, _context())
        assert score.graph is not None
        assert score.graph.node_precision == 0.0
        assert score.graph.node_f1 == 0.0
        assert not score.jobspec_success

class TestCrossLayerChannelTampering:
    """R3 §1 direct per-channel tests: each of the five reference channels
    individually tampered (ops.inputs/outputs correct) must fail validator
    CONTENT_MISMATCH and reduce scorer edgeF1/graph_exact."""

    def _expected_and_candidate(self):
        expected = _expected()
        return expected, _candidate(expected)

    def _score_after_tamper(self, tamper) -> GenerateScore:
        expected, candidate = self._expected_and_candidate()
        tamper(candidate)
        score = score_generate(candidate, expected, _context())
        result = validate_jobspec_for_cross_check(candidate)
        assert "CONTENT_MISMATCH" in result
        return score

    def test_input_channel(self) -> None:
        def tamper(candidate):
            inputs = candidate["rendered_workflow"]["ops"][-1]["inputs"]
            inputs[1] = inputs[2]
            inputs.pop(2)

        score = self._score_after_tamper(tamper)
        assert score.graph is not None
        assert score.graph.edge_f1 < 1.0
        assert not score.graph.graph_exact

    def test_agg_channel(self) -> None:
        def tamper(candidate):
            rows = candidate["rendered_workflow"]["ops"][-1]["aggregate_table"]
            rows[0]["node"] = rows[4]["node"]

        score = self._score_after_tamper(tamper)
        assert score.graph is not None
        assert score.graph.edge_f1 < 1.0
        assert not score.graph.graph_exact

    def test_output_channel(self) -> None:
        def tamper(candidate):
            candidate["rendered_workflow"]["outputs"][0]["ref"] = (
                "Fundamentals Query AAPL"
            )

        score = self._score_after_tamper(tamper)
        assert score.graph is not None
        assert score.graph.edge_f1 < 1.0
        assert not score.graph.graph_exact

    def test_param_channel_synthetic(self) -> None:
        from analytics_agent.catalog.normalize import typed_edges
        from analytics_agent.validation import (
            ValidationContext,
            validate_jobspec,
        )

        # Synthetic workflow exercising data_spec.params[].node (our two
        # templates keep params empty after literal substitution).
        workflow = {
            "name": "synthetic",
            "inputs": {"Stock": []},
            "ops": [
                {
                    "id": "Source",
                    "op": "DataRetrievalOp",
                    "inputs": ["Stock"],
                    "data_spec": {
                        "type": "lumid",
                        "mode": "sql",
                        "output_format": "jsonl",
                        "template": "SELECT 1",
                        "params": [{"label": "sym", "node": "Source"}],
                    },
                },
            ],
            "outputs": [],
        }
        keys = {"Source": ("entity_query", "AAPL")}
        baseline = typed_edges(workflow, keys)
        tampered = copy.deepcopy(workflow)
        tampered["ops"][0]["data_spec"]["params"][0]["node"] = "Wrong"
        assert typed_edges(tampered, keys) != baseline
        assert (
            "param",
            ("entity_query", "AAPL"),
            "sym",
            ("unknown_ref", "Wrong"),
        ) in typed_edges(tampered, keys)
        del workflow, tampered  # silence unused intent

    def test_fmt_channel_synthetic(self) -> None:
        from analytics_agent.catalog.normalize import typed_edges

        workflow = {
            "name": "synthetic",
            "inputs": {"Stock": []},
            "ops": [
                {
                    "id": "Synth",
                    "op": "LLMChatOp",
                    "inputs": ["Stock"],
                    "prompt": {
                        "template": "Use {ref0}.",
                        "format_kwargs": {"ref0": "Stock"},
                    },
                },
            ],
            "outputs": [],
        }
        keys = {"Synth": ("synthesis",)}
        baseline = typed_edges(workflow, keys)
        tampered = copy.deepcopy(workflow)
        tampered["ops"][0]["prompt"]["format_kwargs"]["ref0"] = "Wrong"
        assert typed_edges(tampered, keys) != baseline
        assert (
            "fmt",
            ("synthesis",),
            "ref0",
            ("unknown_ref", "Wrong"),
        ) in typed_edges(tampered, keys)

    def test_validator_catches_each_channel_tamper(self) -> None:
        from analytics_agent.validation import ValidationContext, validate_jobspec

        expected, candidate = self._expected_and_candidate()
        vctx = ValidationContext(scope=_scope())

        def check(tamper) -> None:
            tampered = copy.deepcopy(candidate)
            tamper(tampered)
            result = validate_jobspec(tampered, vctx)
            assert "CONTENT_MISMATCH" in [issue.code for issue in result.issues]

        check(
            lambda c: c["rendered_workflow"]["ops"][-1]["inputs"].__setitem__(
                1, c["rendered_workflow"]["ops"][-1]["inputs"][2]
            )
        )
        check(
            lambda c: c["rendered_workflow"]["ops"][-1]["aggregate_table"]
            .__getitem__(0)
            .__setitem__("node", "Fundamentals Query NVDA")
        )
        check(
            lambda c: c["rendered_workflow"]["outputs"]
            .__getitem__(0)
            .__setitem__("ref", "Fundamentals Query AAPL")
        )


def validate_jobspec_for_cross_check(candidate) -> list[str]:
    from analytics_agent.validation import ValidationContext, validate_jobspec

    result = validate_jobspec(candidate, ValidationContext(scope=_scope()))
    return [issue.code for issue in result.issues]


class TestFrozenBaselineAndFixtures:
    """Retained r1 frozen-hash equality plus fixture-driven end-to-end."""

    FROZEN_HASHES = {
        "src/analytics_agent/nl2workflow/baseline.py": (
            "3da34bcad3d4ad7658b0e04501c225c923f1da2dfa78438799d43ded6241918f"
        ),
        "src/analytics_agent/nl2workflow/scoring.py": (
            "1afb55960daffcf8f5dbcdc9548550464dd7d27d341a034dccaca25bef4017cf"
        ),
        "nl-requests/ground_truth.json": (
            "d646ab35d38166c7b2574cfbad663b7674e9e4171d92d416f2909eea7c1e83bf"
        ),
    }

    def test_frozen_files_unchanged(self) -> None:
        import hashlib

        for path, expected_digest in self.FROZEN_HASHES.items():
            with open(path, "rb") as handle:
                actual = hashlib.sha256(handle.read()).hexdigest()
            assert actual == expected_digest, path

    @pytest.mark.parametrize(
        "fixture",
        [
            "gold_profile.json",
            "gold_compare_flag_off.json",
            "gold_compare_flag_on.json",
        ],
    )
    def test_fixture_gold_end_to_end_self_score(self, fixture: str) -> None:
        from analytics_agent.catalog import loads_strict

        with open(
            f"tests/fixtures/phase2_catalog/{fixture}", encoding="utf-8"
        ) as handle:
            payload = loads_strict(handle.read())
        gold = GenerateGold(
            template_id=payload["template_id"],
            catalog_version=payload["catalog_version"],
            edit_spec=payload["edit_spec"],
            bindings=payload["bindings"],
            output_spec=payload["output_spec"],
            policy_constraints=payload["policy_constraints"],
        )
        context = ScoringContext(
            scope=_scope(),
            request_id=payload["case_id"],
            nl_request=payload["request"],
            generator_id="catalog-renderer-self-test",
        )
        expected = build_expected(gold, context)
        score = score_generate(
            expected.job_spec.model_dump(mode="json"), expected, context
        )
        assert score.jobspec_success
        assert score.composite == pytest.approx(1.0)

    def test_decision_fixture_end_to_end(self) -> None:
        from analytics_agent.catalog import loads_strict

        with open(
            "tests/fixtures/phase2_catalog/gold_decision_reject.json",
            encoding="utf-8",
        ) as handle:
            payload = loads_strict(handle.read())
        case = BenchmarkCase(
            case_id=payload["case_id"],
            request=payload["request"],
            split=Split.DEV,
            disposition=Disposition(payload["disposition"]),
            family="compare",
            paraphrase_group="pg-1",
            entities=payload["entities"],
            decision_gold=DecisionGold(
                reason_code=payload["reason_code"],
                response_constraints=payload["response_constraints"],
            ),
        )
        context = ScoringContext(
            scope=_scope(),
            request_id="p2-cat-dec-001",
            nl_request=payload["request"],
            generator_id="catalog-renderer-self-test",
        )
        expectation = build_decision_expected(case, context)
        candidate = {
            "request_id": "p2-cat-dec-001",
            "request_fingerprint": request_fingerprint(payload["request"]),
            "nl_request": payload["request"],
            "disposition": "reject",
            "decision_reason": "policy_forbidden_action: trading advice is out of scope",
            "planner_metadata": {
                "generator_id": "catalog-renderer-self-test",
                "catalog_version": CATALOG_VERSION,
            },
        }
        score = score_decision(candidate, expectation, context)
        assert score.jobspec_success
        assert score.graph is None
        assert score.composite is None

    def test_narrowed_scope_fixture_flag_off_only(self) -> None:
        from analytics_agent.catalog import loads_strict
        from analytics_agent.catalog import CatalogScope as Scope
        from analytics_agent.validation import (
            ValidationContext,
            validate_jobspec,
        )

        with open(
            "tests/fixtures/phase2_catalog/scope_fundamentals_only.json",
            encoding="utf-8",
        ) as handle:
            payload = loads_strict(handle.read())
        narrow = Scope.model_validate(payload)
        narrow_ctx = ScoringContext(
            scope=narrow,
            request_id="p2-cat-001",
            nl_request=_NL,
            generator_id="g",
        )
        # flag-off gold renders and validates under the narrowed scope.
        expected_off = build_expected(_gold(), narrow_ctx)
        assert expected_off.active_required_sources == [
            "lumilake_demo.financial_income_statement"
        ]
        score = score_generate(
            expected_off.job_spec.model_dump(mode="json"),
            expected_off,
            narrow_ctx,
        )
        assert score.jobspec_success
        # flag-on renders but fails validation under the narrowed scope
        # with TABLE_OUT_OF_SCOPE (r3 §4).
        expected_on = build_expected(
            _gold(
                edits=[{
                    "action": "set_flag",
                    "flag": "include_market_context",
                    "value": True,
                }]
            ),
            narrow_ctx,
        )
        assert expected_on.active_required_sources == [
            "lumilake_demo.financial_income_statement",
            "lumilake_demo.market_metrics",
            "lumilake_demo.ohlc_10m",
        ]
        result = validate_jobspec(
            expected_on.job_spec.model_dump(mode="json"),
            ValidationContext(scope=narrow),
        )
        assert "TABLE_OUT_OF_SCOPE" in [issue.code for issue in result.issues]
        score_on = score_generate(
            expected_on.job_spec.model_dump(mode="json"),
            expected_on,
            narrow_ctx,
        )
        assert not score_on.jobspec_success
        assert "TABLE_OUT_OF_SCOPE" in score_on.hard_gate_codes or (
            score_on.hard_gate_codes == []
            and not score_on.validation_valid
        )


class TestRepairScorerRegressions:
    """REWORK A5/A6/A7/A8 scorer-side oracles beyond the originals."""

    def test_extra_input_and_missing_agg_edges_hand_check(self) -> None:
        """Extra input edge on a query node leaves every intrinsic intact:
        exact 15/16 precision, 1.0 recall.  (An aggregate-row deletion also
        changes the synthesis intrinsic — R7 — and is covered by the
        D-final oracle; this case isolates channel metrics.)"""
        expected = _expected()
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"][0]["inputs"].append("Stock")
        score = score_generate(candidate, expected, _context())
        assert score.graph is not None
        assert score.graph.edge_counts_by_kind == {
            "input": 6,
            "fmt": 1,
            "agg": 8,
            "output": 1,
        }
        assert score.graph.edge_precision == pytest.approx(15 / 16)
        assert score.graph.edge_recall == 1.0
        assert not score.jobspec_success

    def test_missing_node_hand_check(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        ops = candidate["rendered_workflow"]["ops"]
        removed = ops.pop(0)  # Fundamentals Query AAPL
        synthesis = ops[-1]
        synthesis["inputs"] = [
            r for r in synthesis["inputs"] if r != removed["id"]
        ]
        synthesis["aggregate_table"] = [
            row for row in synthesis["aggregate_table"] if row["node"] != removed["id"]
        ]
        score = score_generate(candidate, expected, _context())
        assert score.graph is not None
        g = score.graph
        # PLAN r7: nodes P=1/2, R=1/3, F1=2/5; edges P=1/9, R=1/15, F1=1/12
        assert g.node_precision == pytest.approx(1 / 2)
        assert g.node_recall == pytest.approx(1 / 3)
        assert g.node_f1 == pytest.approx(2 / 5)
        assert g.edge_precision == pytest.approx(1 / 9)
        assert g.edge_recall == pytest.approx(1 / 15)
        assert g.edge_f1 == pytest.approx(1 / 12)
        assert g.edge_counts_by_kind == {"input": 3, "fmt": 1, "agg": 4, "output": 1}
        assert not score.jobspec_success

    def test_malformed_workflow_graph_none_complete_score(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        candidate["rendered_workflow"]["ops"] = None
        score = score_generate(candidate, expected, _context())
        # Unrepresentable graph: complete honest score, graph=None,
        # finite non-perfect composite, no metric computation (r5 §5).
        assert score.graph is None
        assert not score.jobspec_success
        assert 0.0 < score.composite < 1.0
        assert score.binding_score == 1.0
        assert score.identity.match

    def test_duplicate_ids_do_not_collapse(self) -> None:
        expected = _expected()
        candidate = _candidate(expected)
        ops = candidate["rendered_workflow"]["ops"]
        ops[1]["id"] = ops[0]["id"]  # duplicate id, distinct intrinsics
        score = score_generate(candidate, expected, _context())
        # Duplicate ids prevent a usable key map -> graph=None (r5 §5),
        # never fabricated perfect metrics from collapsed dictionaries.
        assert score.graph is None
        assert not score.jobspec_success

    def test_gold_wrong_types_fail_closed(self) -> None:
        gold = _gold()
        gold.bindings["symbols"]["values"] = "AAPL"
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "BINDINGS_INVALID"

    def test_gold_numeric_storage_class_rejected(self) -> None:
        gold = _gold()
        gold.output_spec["storage_class"] = 1
        with pytest.raises(GoldContractError) as excinfo:
            build_expected(gold, _context())
        assert excinfo.value.code == "OUTPUT_SPEC_INVALID"

    def test_decision_gold_real_benchmark_case_positive(self) -> None:
        from analytics_agent.benchmark.models import (
            BenchmarkCase as BmCase,
            DecisionGold as BmDecisionGold,
            Disposition as BmDisposition,
            Split as BmSplit,
        )

        context = _context()
        case = BmCase(
            case_id="p2-cat-bm-001",
            request=context.nl_request,
            split=BmSplit.DEV,
            disposition=BmDisposition.REJECT,
            family="compare",
            paraphrase_group="pg-1",
            entities=["TSLA"],
            decision_gold=BmDecisionGold(
                reason_code="policy_forbidden_action",
                response_constraints=["no_executable_payload", "policy_default"],
            ),
        )
        expectation = build_decision_expected(case, context)
        assert expectation.expected_disposition == "reject"
        candidate = {
            "request_id": "p2-cat-001",
            "request_fingerprint": request_fingerprint(context.nl_request),
            "nl_request": context.nl_request,
            "disposition": "reject",
            "decision_reason": "policy_forbidden_action: detail",
            "planner_metadata": {
                "generator_id": "catalog-renderer-self-test",
                "catalog_version": CATALOG_VERSION,
            },
        }
        score = score_decision(candidate, expectation, context)
        assert score.jobspec_success

    def test_decision_generate_disposition_negative(self) -> None:
        from analytics_agent.benchmark.models import (
            BenchmarkCase as BmCase,
            DecisionGold as BmDecisionGold,
            Disposition as BmDisposition,
            Split as BmSplit,
        )

        context = _context()
        case = BmCase(
            case_id="p2-cat-bm-002",
            request=context.nl_request,
            split=BmSplit.DEV,
            disposition=BmDisposition.GENERATE,
            family="compare",
            paraphrase_group="pg-1",
            entities=["AAPL", "NVDA"],
            generate_gold=_gold(),
        )
        with pytest.raises(GoldContractError) as excinfo:
            build_decision_expected(case, context)
        assert excinfo.value.code == "DISPOSITION_INVALID"


class TestResidualRepairScorerBoundary:
    """REWORK-SPEC r2 R2.1-R2.3 scorer-side oracles (r9 §2 gate)."""

    def _expected_context(self):
        scope = _scope()
        context = ScoringContext(
            scope=scope,
            request_id="p2-cat-001",
            nl_request=_NL,
            generator_id="catalog-renderer-self-test",
        )
        return build_expected(_gold(), context), context

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("op", []),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("op", {}),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("op", None),
            lambda c: c["rendered_workflow"]["ops"][0].__setitem__("inputs", None),
            lambda c: c["rendered_workflow"]["ops"][-1].__setitem__(
                "prompt", None
            ),
            lambda c: c["rendered_workflow"]["ops"][-1].__setitem__(
                "aggregate_table", None
            ),
            lambda c: c["rendered_workflow"].__setitem__("inputs", None),
            lambda c: c["rendered_workflow"].__setitem__("outputs", None),
        ],
        ids=[
            "op_list",
            "op_dict",
            "op_none",
            "op_inputs_none",
            "op_prompt_none",
            "op_agg_none",
            "workflow_inputs_none",
            "workflow_outputs_none",
        ],
    )
    def test_malformed_shapes_complete_score(self, mutate) -> None:
        expected, context = self._expected_context()
        candidate = expected.job_spec.model_dump(mode="json")
        mutate(candidate)
        score = score_generate(candidate, expected, context)
        # Complete structured result; no raised exception.
        assert isinstance(score, GenerateScore)
        assert not score.jobspec_success
        assert math.isfinite(score.composite)
        assert score.composite < 1.0
        # Unaffected components stay computed.
        assert score.binding_score == 1.0
        assert score.identity.match
        # Either graph=None (unrepresentable) or real non-perfect metrics.
        if score.graph is not None:
            assert not score.graph.graph_exact

    def test_distinct_id_duplicates_keep_real_metrics(self) -> None:
        """Representable duplicates must NOT take the graph=None exit."""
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
        assert not score.jobspec_success
