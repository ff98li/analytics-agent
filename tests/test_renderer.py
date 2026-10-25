"""B4 renderer tests: determinism, closed DSL, scope/cardinality, URI safety."""

from __future__ import annotations

import copy

import pytest

from analytics_agent.catalog import (
    CATALOG_VERSION,
    CatalogScope,
    DEMO_SOURCES,
    EditAction,
    RenderContext,
    RenderError,
    TypedDraft,
    catalog_hash,
    render_draft,
)
from analytics_agent.catalog.canonical import canonical_json_bytes, canonical_sha256


def _scope(**overrides) -> CatalogScope:
    values = {
        "allowed_entities": ["AAPL", "NVDA", "MSFT", "TSLA"],
        "allowed_data_sources": list(DEMO_SOURCES),
    }
    values.update(overrides)
    return CatalogScope(**values)


def _context(**overrides) -> RenderContext:
    values = {
        "request_id": "p2-cat-001",
        "nl_request": "Compare AAPL and NVDA fundamentals.",
        "generator_id": "catalog-renderer-self-test",
    }
    values.update(overrides)
    return RenderContext(**values)


def _draft(template_id: str, entities: list[str], edits: list | None = None) -> TypedDraft:
    return TypedDraft(
        draft_schema="phase2-draft/v0.1",
        template_id=template_id,
        entities=entities,
        edit_spec=edits or [],
    )


_FLAG_ON = [EditAction(action="set_flag", flag="include_market_context", value=True)]


class TestDeterminism:
    def test_profile_render_is_deterministic(self) -> None:
        first = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        second = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert (
            canonical_json_bytes(first.job_spec.rendered_workflow)
            == canonical_json_bytes(second.job_spec.rendered_workflow)
        )
        assert first.rendered_workflow_hash == second.rendered_workflow_hash
        assert first.draft_hash == second.draft_hash
        assert first.catalog_hash == second.catalog_hash

    def test_compare_flag_off_render_is_deterministic(self) -> None:
        draft = _draft("project.compare-v2", ["AAPL", "NVDA"])
        first = render_draft(draft, _scope(), _context())
        second = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert first.rendered_workflow_hash == second.rendered_workflow_hash
        assert first.job_spec.rendered_workflow == second.job_spec.rendered_workflow

    def test_compare_flag_on_render_is_deterministic(self) -> None:
        draft = _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON)
        first = render_draft(draft, _scope(), _context())
        second = render_draft(
            _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON),
            _scope(),
            _context(),
        )
        assert first.rendered_workflow_hash == second.rendered_workflow_hash

    def test_hashes_are_distinct_across_drafts(self) -> None:
        profile = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        compare = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert profile.draft_hash != compare.draft_hash
        assert profile.rendered_workflow_hash != compare.rendered_workflow_hash


class TestRenderedJobProvenance:
    def test_catalog_metadata_from_trusted_registry(self) -> None:
        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert rendered.catalog_version == CATALOG_VERSION
        assert rendered.catalog_hash == catalog_hash()
        assert rendered.job_spec.planner_metadata.catalog_version == CATALOG_VERSION
        assert rendered.job_spec.request_id == "p2-cat-001"
        assert rendered.job_spec.disposition.value == "generate"

    def test_fingerprint_computed_from_nl_request(self) -> None:
        from analytics_agent.models import request_fingerprint

        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert (
            rendered.job_spec.request_fingerprint
            == request_fingerprint("Compare AAPL and NVDA fundamentals.")
        )

    def test_output_uri_and_policy(self) -> None:
        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert rendered.job_spec.output.storage_class == "USER_PRIVATE"
        assert rendered.job_spec.output.uri == "s3://lumilake-private/runs/p2-cat-001/"
        assert rendered.job_spec.policy.execution_domain == "LOCAL_TRUSTED"
        assert rendered.job_spec.policy.forbidden_capabilities == [
            "external_network",
            "shell",
            "host_path",
        ]

    def test_bindings_are_ordered_entities(self) -> None:
        rendered = render_draft(
            _draft("project.compare-v2", ["NVDA", "AAPL"]), _scope(), _context()
        )
        assert rendered.job_spec.bindings == {
            "symbols": {"kind": "literal_list", "values": ["NVDA", "AAPL"]}
        }
        ids = [op["id"] for op in rendered.job_spec.rendered_workflow["ops"]]
        assert ids == [
            "Fundamentals Query NVDA",
            "Fundamentals Query AAPL",
            "Comparison Synthesis",
        ]

    def test_profile_active_required_sources(self) -> None:
        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert rendered.active_required_sources == [
            "lumilake_demo.instrument_profile"
        ]

    def test_compare_flag_off_active_required_sources(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert rendered.active_required_sources == [
            "lumilake_demo.financial_income_statement"
        ]

    def test_compare_flag_on_active_required_sources(self) -> None:
        rendered = render_draft(
            _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON),
            _scope(),
            _context(),
        )
        assert rendered.active_required_sources == [
            "lumilake_demo.financial_income_statement",
            "lumilake_demo.market_metrics",
            "lumilake_demo.ohlc_10m",
        ]


class TestCompareWireShape:
    """R3/R6 pinned wire-shape assertions (static shape only; no live
    parser/runtime acceptance is claimed)."""

    def _synthesis(self, rendered) -> dict:
        return rendered.job_spec.rendered_workflow["ops"][-1]

    def test_flag_off_ops_and_outputs(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        workflow = rendered.job_spec.rendered_workflow
        assert workflow["name"] == "nl2workflow-compare-v2"
        assert workflow["inputs"] == {"Stock": []}
        assert [op["id"] for op in workflow["ops"]] == [
            "Fundamentals Query AAPL",
            "Fundamentals Query NVDA",
            "Comparison Synthesis",
        ]
        assert workflow["outputs"] == [
            {"name": "comparison", "ref": "Comparison Synthesis"}
        ]

    def test_flag_on_ops(self) -> None:
        rendered = render_draft(
            _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON),
            _scope(),
            _context(),
        )
        ids = [op["id"] for op in rendered.job_spec.rendered_workflow["ops"]]
        assert ids == [
            "Fundamentals Query AAPL",
            "Fundamentals Query NVDA",
            "Market Query AAPL",
            "Market Query NVDA",
            "Comparison Synthesis",
        ]

    def test_synthesis_inputs_span_every_branch_flag_off(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert self._synthesis(rendered)["inputs"] == [
            "Stock",
            "Fundamentals Query AAPL",
            "Fundamentals Query NVDA",
        ]

    def test_synthesis_inputs_span_every_branch_flag_on(self) -> None:
        rendered = render_draft(
            _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON),
            _scope(),
            _context(),
        )
        assert self._synthesis(rendered)["inputs"] == [
            "Stock",
            "Fundamentals Query AAPL",
            "Fundamentals Query NVDA",
            "Market Query AAPL",
            "Market Query NVDA",
        ]

    def test_synthesis_messages_config_prompt_catalog_owned(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        synthesis = self._synthesis(rendered)
        assert synthesis["messages"][0]["role"] == "system"
        assert synthesis["messages"][0]["content"]
        assert synthesis["messages"][1] == {"role": "user", "content": ""}
        assert synthesis["config"] == {
            "model": "Qwen/Qwen3-8B",
            "max_tokens": 768,
            "temperature": 0.4,
            "top_p": 1,
        }
        assert "{df}" in synthesis["prompt"]["template"]
        assert "{ref0}" in synthesis["prompt"]["template"]
        assert synthesis["prompt"]["format_kwargs"] == {"ref0": "Stock"}

    def test_aggregate_table_labelled_rows_flag_off(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        rows = self._synthesis(rendered)["aggregate_table"]
        labels = [row["label"] for row in rows]
        assert labels == [
            "AAPL_avg_revenue",
            "AAPL_avg_net_income",
            "AAPL_avg_eps",
            "AAPL_latest_report",
            "NVDA_avg_revenue",
            "NVDA_avg_net_income",
            "NVDA_avg_eps",
            "NVDA_latest_report",
        ]
        assert all(row["path"].startswith("items.table.") for row in rows)
        assert all(
            row["node"] == f"Fundamentals Query {row['label'].split('_')[0]}"
            for row in rows
        )
        assert len(set(labels)) == len(labels)

    def test_aggregate_table_labelled_rows_flag_on(self) -> None:
        rendered = render_draft(
            _draft("project.compare-v2", ["AAPL", "NVDA"], _FLAG_ON),
            _scope(),
            _context(),
        )
        rows = self._synthesis(rendered)["aggregate_table"]
        market_rows = [row for row in rows if row["node"].startswith("Market Query")]
        assert len(market_rows) == 18
        assert all(row["path"].startswith("items.table.") for row in market_rows)
        labels = [row["label"] for row in rows]
        assert len(set(labels)) == len(labels)

    def test_structural_outputs_exact(self) -> None:
        rendered = render_draft(_draft("project.compare-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert self._synthesis(rendered)["structural_outputs"] == [
            {"name": "comparison", "type": "string"},
            {"name": "confidence", "type": "number", "min": 0, "max": 1},
            {"name": "key_differences", "type": "string"},
        ]

    def test_profile_wire_shape(self) -> None:
        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        workflow = rendered.job_spec.rendered_workflow
        assert workflow["name"] == "nl2workflow-profile-v2"
        assert workflow["inputs"] == {"Stock": []}
        op = workflow["ops"][0]
        assert op["id"] == "Profile Query"
        assert op["inputs"] == ["Stock"]
        assert op["data_spec"]["mode"] == "sql"
        assert op["data_spec"]["params"] == []
        assert "AAPL" in op["data_spec"]["template"]
        assert workflow["outputs"] == [{"name": "profile", "ref": "Profile Query"}]


class TestClosedEditDsl:
    def test_profile_with_edit_fails_closed(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.profile-v2", ["AAPL"], _FLAG_ON),
                _scope(),
                _context(),
            )
        assert excinfo.value.code == "EDIT_FORBIDDEN_TEMPLATE"

    def test_duplicate_flag_rejected(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft(
                    "project.compare-v2",
                    ["AAPL", "NVDA"],
                    _FLAG_ON + _FLAG_ON,
                ),
                _scope(),
                _context(),
            )
        assert excinfo.value.code == "EDIT_DUPLICATE"

    def test_unknown_template_fails_closed(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.compare-v3", ["AAPL"]), _scope(), _context())
        assert excinfo.value.code == "TEMPLATE_UNKNOWN"


class TestEntityFailures:
    def test_missing_entity_no_default_fallback(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.compare-v2", []), _scope(), _context())
        assert excinfo.value.code == "ENTITY_MISSING"

    def test_profile_cardinality_zero(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.profile-v2", []), _scope(), _context())
        assert excinfo.value.code == "ENTITY_MISSING"

    def test_profile_cardinality_two(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.profile-v2", ["AAPL", "NVDA"]), _scope(), _context())
        assert excinfo.value.code == "ENTITY_CARDINALITY"

    def test_compare_cardinality_one(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.compare-v2", ["AAPL"]), _scope(), _context())
        assert excinfo.value.code == "ENTITY_CARDINALITY"

    def test_compare_cardinality_over_scope_cap(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.compare-v2", ["AAPL", "NVDA", "MSFT", "TSLA"]),
                _scope(max_compare_entities=2),
                _context(),
            )
        assert excinfo.value.code == "ENTITY_CARDINALITY"

    def test_out_of_scope_entity(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.profile-v2", ["GOOG"]), _scope(), _context())
        assert excinfo.value.code == "ENTITY_UNKNOWN"

    def test_duplicate_entities_post_normalization(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.compare-v2", ["AAPL", " aapl "]),
                _scope(),
                _context(),
            )
        assert excinfo.value.code == "ENTITY_DUPLICATE"

    def test_wrong_grammar_entity(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(_draft("project.profile-v2", ["A-B"]), _scope(), _context())
        assert excinfo.value.code == "ENTITY_GRAMMAR"

    def test_entity_normalization_applied(self) -> None:
        rendered = render_draft(
            _draft("project.profile-v2", [" aapl "]), _scope(), _context()
        )
        assert rendered.job_spec.bindings["symbols"]["values"] == ["AAPL"]

    def test_scope_cardinality_narrowing_renders(self) -> None:
        for cap in (2, 3, 4):
            rendered = render_draft(
                _draft("project.compare-v2", ["AAPL", "NVDA"]),
                _scope(max_compare_entities=cap),
                _context(),
            )
            assert rendered.job_spec.bindings["symbols"]["values"] == ["AAPL", "NVDA"]


class TestUriSafety:
    def test_baseline_uri_passes(self) -> None:
        rendered = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert rendered.job_spec.output.uri == "s3://lumilake-private/runs/p2-cat-001/"

    @pytest.mark.parametrize(
        "request_id",
        [
            "../escape",
            "p2-cat-001/../../x",
            "p2-cat-001\n",
            "p2%2dcat",
            "p2\\cat",
            "p2..cat",
            "p2-cat-001..x",
            "trailing-dot.",
            "UPPER-CASE",
            "-leading-dash",
        ],
    )
    def test_request_id_grammar_rejections(self, request_id: str) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.profile-v2", ["AAPL"]),
                _scope(),
                _context(request_id=request_id),
            )
        assert excinfo.value.code == "REQUEST_ID_INVALID"

    def test_request_id_dots_allowed_inside(self) -> None:
        rendered = render_draft(
            _draft("project.profile-v2", ["AAPL"]),
            _scope(),
            _context(request_id="p2.cat.001"),
        )
        assert rendered.job_spec.output.uri == "s3://lumilake-private/runs/p2.cat.001/"

    def test_nested_prefix_scope_renders(self) -> None:
        rendered = render_draft(
            _draft("project.profile-v2", ["AAPL"]),
            _scope(output_prefix="runs/phase2/"),
            _context(),
        )
        assert rendered.job_spec.output.uri == "s3://lumilake-private/runs/phase2/p2-cat-001/"

    def test_scope_invalid_bucket_fails_closed(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.profile-v2", ["AAPL"]),
                _scope(output_bucket="lumilake-public"),
                _context(),
            )
        assert excinfo.value.code == "SCOPE_INVALID"

    def test_scope_invalid_prefix_fails_closed(self) -> None:
        with pytest.raises(RenderError) as excinfo:
            render_draft(
                _draft("project.profile-v2", ["AAPL"]),
                _scope(output_prefix="runs/%2e/"),
                _context(),
            )
        assert excinfo.value.code in {"SCOPE_INVALID", "URI_UNSAFE"}


class TestNoB0FallbackDefaults:
    def test_compare_never_defaults_to_aapl_nvda(self) -> None:
        with pytest.raises(RenderError):
            render_draft(_draft("project.compare-v2", []), _scope(), _context())

    def test_render_never_reads_nl_semantics(self) -> None:
        # Identical drafts+scopes+contexts except NL text render identical
        # executable content; NL never influences scope or content.
        first = render_draft(
            _draft("project.profile-v2", ["AAPL"]),
            _scope(),
            _context(nl_request="totally unrelated words"),
        )
        second = render_draft(_draft("project.profile-v2", ["AAPL"]), _scope(), _context())
        assert (
            first.job_spec.rendered_workflow == second.job_spec.rendered_workflow
        )
        assert first.job_spec.request_fingerprint != second.job_spec.request_fingerprint