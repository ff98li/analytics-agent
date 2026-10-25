"""Catalog registry: the two reference templates plus self-validation.

The registry is trusted in-code authoring data.  It owns the executable
fragments (SQL, prompt, LLM config, aggregate rows) and the evaluation
mapping (semantic roles, relations); candidate JobSpecs never supply any of
this.  The catalog hash covers the catalog version and every template entry,
so any change to fragments, roles or the version changes the digest.

``validate_registry()`` runs at import time and in tests.  Its per-template
intrinsic-content uniqueness check probes renders with distinct in-scope
synthetic entities through a private pure expansion helper (``_expand``),
which the renderer (B4) reuses for the real rendering path.  The
"declared source appears in fragment text" check is an authoring lint
only: it cannot detect omitted declarations and is not claimed to prove
source coverage; scope authorization compares the declared sets instead
(never candidate SQL text).
"""

from __future__ import annotations

from typing import Any

from analytics_agent.catalog.canonical import canonical_sha256
from analytics_agent.catalog.contracts import (
    EditAction,
    FragmentSpec,
    RelationRule,
    RoleBinding,
    TemplateEntry,
)
from analytics_agent.catalog.scope import DEMO_SOURCES

CATALOG_VERSION = "phase2-catalog/v0.1"

_LLM_CONFIG = {
    "model": "Qwen/Qwen3-8B",
    "max_tokens": 768,
    "temperature": 0.4,
    "top_p": 1,
}

# Catalog-owned copies of the B0 SQL fragments (deliberate duplication from
# the frozen baseline: no import; text initially identical to preserve
# lakehouse compatibility).

PROFILE_SQL = """\
SELECT symbol, "companyName", sector, industry, "marketCap", beta
FROM lumilake_demo.instrument_profile
WHERE symbol = '{symbol}'
LIMIT 1\
"""

FUNDAMENTALS_SQL = """\
SELECT
  symbol,
  AVG(revenue) AS avg_revenue,
  AVG("netIncome") AS avg_net_income,
  AVG(eps) AS avg_eps,
  MAX(date::date)::text AS latest_report
FROM lumilake_demo.financial_income_statement
WHERE symbol = '{symbol}'
GROUP BY symbol\
"""

MARKET_SQL = """\
WITH bars_recent AS (
  SELECT
    symbol,
    MAX(high) AS recent_high,
    MIN(low) AS recent_low,
    AVG(close) AS recent_close_avg,
    SUM(volume) AS total_volume,
    MAX(timestamp)::text AS latest_ts
  FROM (
    SELECT * FROM lumilake_demo.ohlc_10m
    WHERE symbol = '{symbol}'
    ORDER BY timestamp DESC
    LIMIT 390
  ) recent
  GROUP BY symbol
),
metrics AS (
  SELECT symbol, metric::jsonb AS m
  FROM lumilake_demo.market_metrics
  WHERE symbol = '{symbol}'
  ORDER BY version DESC
  LIMIT 1
)
SELECT
  b.symbol,
  b.latest_ts,
  b.recent_high,
  b.recent_low,
  b.recent_close_avg,
  b.total_volume,
  m.m ->> '52WeekHigh'     AS week52_high,
  m.m ->> '52WeekLow'      AS week52_low,
  m.m ->> 'beta'           AS beta,
  m.m ->> 'peTTM'          AS pe_ttm,
  m.m ->> 'epsGrowthTTMYoy' AS eps_growth_ttm
FROM bars_recent b
LEFT JOIN metrics m ON m.symbol = b.symbol\
"""

COMPARISON_SYNTHESIS_SYSTEM = (
    "You are a comparison analyst. Produce a balanced comparison of the "
    "requested companies using only the aggregated data provided."
)

COMPARISON_SYNTHESIS_PROMPT = (
    "Compare {ref0} using the figures below.\n\n{df}\n\n"
    "Return comparison (paragraph), confidence (0-1) and key_differences "
    "(comma-separated)."
)

_FUNDAMENTALS_FIELDS = [
    "avg_revenue",
    "avg_net_income",
    "avg_eps",
    "latest_report",
]
_MARKET_FIELDS = [
    "recent_high",
    "recent_low",
    "recent_close_avg",
    "total_volume",
    "week52_high",
    "week52_low",
    "beta",
    "pe_ttm",
    "eps_growth_ttm",
]


def _table_rows(label_prefix: str, node: str, fields: list[str]) -> list[dict[str, str]]:
    return [
        {"label": f"{label_prefix}_{field}", "node": node, "path": f"items.table.{field}"}
        for field in fields
    ]


def _sql_op(op_id: str, sql: str, entity: str) -> dict[str, Any]:
    return {
        "id": op_id,
        "op": "DataRetrievalOp",
        "inputs": ["Stock"],
        "data_spec": {
            "type": "lumid",
            "mode": "sql",
            "output_format": "jsonl",
            "template": sql.replace("{symbol}", entity),
            "params": [],
        },
    }


def _synthesis_op(
    fundamentals_ids: list[str],
    market_ids: list[str],
    entities: list[str],
) -> dict[str, Any]:
    aggregate_rows: list[dict[str, str]] = []
    for entity, fundamentals_id in zip(entities, fundamentals_ids):
        aggregate_rows.extend(
            _table_rows(entity, fundamentals_id, _FUNDAMENTALS_FIELDS)
        )
    for entity, market_id in zip(entities, market_ids):
        aggregate_rows.extend(_table_rows(entity, market_id, _MARKET_FIELDS))
    inputs = ["Stock"] + fundamentals_ids + market_ids
    return {
        "id": "Comparison Synthesis",
        "op": "LLMChatOp",
        "inputs": inputs,
        "messages": [
            {"role": "system", "content": COMPARISON_SYNTHESIS_SYSTEM},
            {"role": "user", "content": ""},
        ],
        "config": dict(_LLM_CONFIG),
        "prompt": {
            "template": COMPARISON_SYNTHESIS_PROMPT,
            "format_kwargs": {"ref0": "Stock"},
        },
        "aggregate_table": aggregate_rows,
        "structural_outputs": [
            {"name": "comparison", "type": "string"},
            {"name": "confidence", "type": "number", "min": 0, "max": 1},
            {"name": "key_differences", "type": "string"},
        ],
    }


def _expand(entry: TemplateEntry, entities: list[str], include_market: bool) -> dict[str, Any]:
    """Private pure expansion helper: build the workflow dict for *entry*.

    Shared by ``validate_registry()`` probe renders and (in B4) the real
    renderer.  Raises ``ValueError`` for a template whose expansion is not
    implemented; callers convert that into their stable error codes.
    """

    if entry.template_id == "project.profile-v2":
        op = _sql_op("Profile Query", PROFILE_SQL, entities[0])
        return {
            "name": "nl2workflow-profile-v2",
            "inputs": {"Stock": []},
            "ops": [op],
            "outputs": [{"name": "profile", "ref": "Profile Query"}],
        }
    if entry.template_id == "project.compare-v2":
        fundamentals_ids = [f"Fundamentals Query {entity}" for entity in entities]
        market_ids = [f"Market Query {entity}" for entity in entities] if include_market else []
        synthesis = _synthesis_op(fundamentals_ids, market_ids, entities)
        return {
            "name": "nl2workflow-compare-v2",
            "inputs": {"Stock": []},
            "ops": [
                *(_sql_op(op_id, FUNDAMENTALS_SQL, entity) for op_id, entity in zip(fundamentals_ids, entities)),
                *(_sql_op(op_id, MARKET_SQL, entity) for op_id, entity in zip(market_ids, entities)),
                synthesis,
            ],
            "outputs": [{"name": "comparison", "ref": "Comparison Synthesis"}],
        }
    raise ValueError(f"expansion not implemented for template {entry.template_id}")


def _expand_with_roles(
    entry: TemplateEntry, entities: list[str], include_market: bool
) -> tuple[dict[str, Any], dict[str, tuple]]:
    """Private trusted expansion that also links each op to its role key.

    Same trusted construction knowledge as :func:`_expand` (A4): each
    constructed op is linked to the entry's declared role data at its
    construction site — entity-scoped roles (``entity_query``/
    ``entity_market_query``) link the per-entity fragment substitution via
    :func:`role_key_for`; the entity-free synthesis role links by
    construction branch.  Linkage is derived from trusted declarations,
    never from candidate role labels; an ambiguous or missing linkage is
    an authoring defect and fails closed with ``ValueError``.
    """

    if entry.template_id == "project.profile-v2":
        op = _sql_op("Profile Query", PROFILE_SQL, entities[0])
        workflow = {
            "name": "nl2workflow-profile-v2",
            "inputs": {"Stock": []},
            "ops": [op],
            "outputs": [{"name": "profile", "ref": "Profile Query"}],
        }
        keys = _link_roles(entry, workflow["ops"], entities)
        return keys, workflow
    if entry.template_id == "project.compare-v2":
        fundamentals_ids = [f"Fundamentals Query {entity}" for entity in entities]
        market_ids = [f"Market Query {entity}" for entity in entities] if include_market else []
        synthesis = _synthesis_op(fundamentals_ids, market_ids, entities)
        workflow = {
            "name": "nl2workflow-compare-v2",
            "inputs": {"Stock": []},
            "ops": [
                *(_sql_op(op_id, FUNDAMENTALS_SQL, entity) for op_id, entity in zip(fundamentals_ids, entities)),
                *(_sql_op(op_id, MARKET_SQL, entity) for op_id, entity in zip(market_ids, entities)),
                synthesis,
            ],
            "outputs": [{"name": "comparison", "ref": "Comparison Synthesis"}],
        }
        keys = _link_roles(entry, workflow["ops"], entities)
        return keys, workflow
    raise ValueError(f"expansion not implemented for template {entry.template_id}")


def _link_roles(
    entry: TemplateEntry, ops: list[dict[str, Any]], entities: list[str]
) -> dict[str, tuple]:
    """Link constructed ops to declared role keys by exact trusted content.

    For each declared role the per-entity probe content is built with the
    *current* entities through the same fragment substitution the
    expansion uses (entity-scoped roles), and matched by exact
    intrinsic-content equality against the constructed ops; the
    entity-free roles are matched by their stored probe content across
    both flag states (the synthesis intrinsic legitimately differs
    flag-off/flag-on because of aggregate rows).  Every constructed op
    must link to exactly one role key; ambiguity or an unlinked op is an
    authoring defect (fail closed), never a guessed role.
    """

    import copy as _copy

    from analytics_agent.catalog.normalize import intrinsic_digest

    # Per-entity probe content for entity-scoped roles, current entities.
    # A kind declared by two roles is an ambiguous authoring defect and
    # fails closed rather than being silently collapsed.
    entity_scoped: dict[str, dict[str, dict[str, Any]]] = {}
    for role in entry.roles:
        if role.role_key[0] in _ENTITY_SCOPED_ROLES:
            if role.role_key[0] in entity_scoped:
                raise ValueError(
                    "entity-scoped role kind is declared by multiple roles"
                )
            entity_scoped[role.role_key[0]] = {
                entity: _substitute_entity(
                    _copy.deepcopy(role.content), role_entity_of(role.content), entity
                )
                for entity in entities
            }
    # Entity-free declared roles: probe digest + op kind.  The synthesis
    # intrinsic legitimately differs across entity sets and flag states
    # (aggregate rows embed entity labels), so entity-free roles link by
    # exact probe digest when it matches and otherwise by declared op
    # kind — trusted construction knowledge, applied only to ops this
    # expansion itself constructed, never to candidate role labels.
    # More than one declared entity-free role of the same op kind would
    # make linkage ambiguous and fails closed.
    entity_free: dict[str, tuple] = {}
    entity_free_by_kind: dict[str, tuple] = {}
    for role in entry.roles:
        if role.role_key[0] in _ENTITY_SCOPED_ROLES:
            continue
        digest = intrinsic_digest({"id": "__probe__", **_copy.deepcopy(role.content)})
        if digest in entity_free:
            raise ValueError("entity-free role probe content is duplicated")
        entity_free[digest] = role.role_key
        op_kind = role.content.get("op")
        if isinstance(op_kind, str):
            if op_kind in entity_free_by_kind and (
                entity_free_by_kind[op_kind] != role.role_key
            ):
                raise ValueError("entity-free role op-kind linkage is ambiguous")
            entity_free_by_kind[op_kind] = role.role_key

    keys: dict[str, tuple] = {}
    for op in ops:
        op_digest = intrinsic_digest(op)
        matched: tuple | None = None
        if op.get("op") == "DataRetrievalOp":
            # Entity-scoped SQL ops match the per-entity probes exactly.
            for kind, probes in entity_scoped.items():
                for entity, probe in probes.items():
                    if intrinsic_digest({"id": op["id"], **probe}) == op_digest:
                        if matched is not None:
                            raise ValueError("op matches multiple role probes")
                        matched = role_key_for(entry, (kind,), entity)
        if matched is None and op_digest in entity_free:
            matched = entity_free[op_digest]
        if matched is None:
            op_kind = op.get("op")
            if isinstance(op_kind, str) and op_kind in entity_free_by_kind:
                matched = entity_free_by_kind[op_kind]
        if matched is None:
            raise ValueError(f"constructed op does not link to any declared role: {op['id']!r}")
        keys[op["id"]] = matched
    return keys


def _role_entity_of(content: dict[str, Any]) -> str:
    """Entity literal embedded in a stored entity-scoped role probe."""

    template = content.get("data_spec", {}).get("template", "")
    marker = "WHERE symbol = '"
    index = template.find(marker)
    if index < 0:
        raise ValueError("entity-scoped role probe has no entity literal")
    rest = template[index + len(marker):]
    end = rest.find("'")
    if end < 0:
        raise ValueError("entity-scoped role probe has no entity literal")
    return rest[:end]


def _substitute_entity(
    content: dict[str, Any], probe_entity: str, target_entity: str
) -> dict[str, Any]:
    """Substitute the entity literal exactly as the renderer does."""

    data_spec = content.get("data_spec")
    if isinstance(data_spec, dict) and isinstance(data_spec.get("template"), str):
        data_spec["template"] = data_spec["template"].replace(
            f"'{probe_entity}'", f"'{target_entity}'"
        )
    return content


# Backwards-compatible alias used by role-entity extraction below.
role_entity_of = _role_entity_of


def expand_with_role_keys(
    entry: TemplateEntry, entities: list[str], include_market: bool
) -> tuple[dict[str, Any], dict[str, tuple]]:
    """Trusted expansion plus per-op role keys (A4 repair seam).

    Returns ``({op_id: role_key}, workflow)`` from trusted construction
    for the *current* ordered entities and flag state, matching the
    established ``_role_keys_from_entities`` unpack order.  ``_expand``
    bytes and public registry data/hash are unchanged.
    """

    return _expand_with_roles(entry, entities, include_market)


def _intrinsic_without_id(op: dict[str, Any]) -> dict[str, Any]:
    """Reference-stripped intrinsic payload for registry self-checks.

    Distinct from :func:`analytics_agent.catalog.normalize.intrinsic_content`
    only in that it keeps ``inputs`` position counts: the registry probe
    needs full-branch consumption checks (input lists differ by entity
    count), while normalize's cross-rename matching must ignore ids and
    references entirely.  The role ``content`` stored in the entry carries
    the same shape used here minus the id/inputs identity.
    """

    import copy as _copy

    intrinsic = _copy.deepcopy(op)
    intrinsic.pop("id", None)
    return intrinsic


def _build_profile_entry() -> TemplateEntry:
    return TemplateEntry(
        template_id="project.profile-v2",
        family="profile",
        provenance="project_defined",
        schema_version="phase2-template/v0.1",
        min_entities=1,
        max_entities=1,
        edit_allowlist=[],
        fragments={
            "profile_sql": FragmentSpec(
                kind="sql",
                text=PROFILE_SQL,
                required_sources=["lumilake_demo.instrument_profile"],
            ),
        },
        allowed_op_types=["DataRetrievalOp"],
        roles=[
            RoleBinding(
                role_key=("entity_query",),
                content=_intrinsic_without_id(_sql_op("ignored", PROFILE_SQL, "AAPL")),
            ),
        ],
        required_relations=[
            RelationRule(
                kind="requires",
                source_role=("entity_query",),
                destination_role=("output", "profile"),
            ),
        ],
        forbidden_relations=[],
        workflow_outputs=[("profile", "Profile Query")],
    )


def _build_compare_entry() -> TemplateEntry:
    fundamentals_probe = _intrinsic_without_id(
        _sql_op("ignored", FUNDAMENTALS_SQL, "AAPL")
    )
    market_probe = _intrinsic_without_id(_sql_op("ignored", MARKET_SQL, "AAPL"))
    synthesis_probe = _intrinsic_without_id(
        _synthesis_op(["f0", "f1"], ["m0", "m1"], ["AAPL", "NVDA"])
    )
    return TemplateEntry(
        template_id="project.compare-v2",
        family="compare",
        provenance="project_defined",
        schema_version="phase2-template/v0.1",
        min_entities=2,
        max_entities=4,
        edit_allowlist=[
            EditAction(
                action="set_flag", flag="include_market_context", value=True
            )
        ],
        fragments={
            "fundamentals_sql": FragmentSpec(
                kind="sql",
                text=FUNDAMENTALS_SQL,
                required_sources=["lumilake_demo.financial_income_statement"],
            ),
            "market_sql": FragmentSpec(
                kind="sql",
                text=MARKET_SQL,
                required_sources=[
                    "lumilake_demo.ohlc_10m",
                    "lumilake_demo.market_metrics",
                ],
            ),
            "synthesis_system": FragmentSpec(
                kind="prompt",
                text=COMPARISON_SYNTHESIS_SYSTEM,
                required_sources=[],
            ),
            "synthesis_prompt": FragmentSpec(
                kind="prompt",
                text=COMPARISON_SYNTHESIS_PROMPT,
                required_sources=[],
            ),
            "llm_config": FragmentSpec(
                kind="config",
                text="Qwen/Qwen3-8B",
                required_sources=[],
            ),
        },
        allowed_op_types=["DataRetrievalOp", "LLMChatOp"],
        roles=[
            RoleBinding(role_key=("entity_query",), content=fundamentals_probe),
            RoleBinding(role_key=("entity_market_query",), content=market_probe),
            RoleBinding(role_key=("synthesis",), content=synthesis_probe),
        ],
        required_relations=[
            RelationRule(
                kind="requires",
                source_role=("entity_query",),
                destination_role=("synthesis",),
            ),
            RelationRule(
                kind="requires",
                source_role=("entity_market_query",),
                destination_role=("synthesis",),
            ),
        ],
        forbidden_relations=[],
        workflow_outputs=[("comparison", "Comparison Synthesis")],
    )


_TEMPLATES: dict[str, TemplateEntry] = {
    entry.template_id: entry
    for entry in (_build_profile_entry(), _build_compare_entry())
}

# Role bindings are entity-agnostic at rest; the renderer/scorer derive the
# per-entity key by appending the entity, e.g. ("entity_query", "AAPL").
_ENTITY_SCOPED_ROLES = ("entity_query", "entity_market_query")


def role_key_for(entry: TemplateEntry, base_role: tuple[str, ...], entity: str) -> tuple[str, ...]:
    """Return the per-node role key for *base_role* under *entity*.

    Entity-scoped roles (``entity_query``/``entity_market_query``) append
    the entity; the synthesis role stays entity-free.
    """

    if base_role[0] in _ENTITY_SCOPED_ROLES:
        return (*base_role, entity)
    return base_role


def get_template(template_id: str) -> TemplateEntry | None:
    """Return the template entry for *template_id* or ``None``."""

    return _TEMPLATES.get(template_id)


def list_templates() -> list[str]:
    """Return the sorted template ids."""

    return sorted(_TEMPLATES)


def catalog_hash() -> str:
    """Return the byte-stable digest over the catalog version and entries."""

    return canonical_sha256(
        {
            "catalog_version": CATALOG_VERSION,
            "templates": {
                template_id: _TEMPLATES[template_id].model_dump(mode="json")
                for template_id in sorted(_TEMPLATES)
            },
        }
    )


def validate_registry() -> None:
    """Self-validate the registry (trusted authoring check).

    Checks: unique template ids; declared sources within :data:`DEMO_SOURCES`;
    declared source names appear in the owning fragment text (authoring lint
    that cannot detect omitted declarations and proves nothing about
    candidate SQL); edit-allowlist/cardinality consistency; and per-template
    intrinsic-content uniqueness via probe renders with distinct in-scope
    synthetic entities.
    """

    if len(_TEMPLATES) != len({entry.template_id for entry in _TEMPLATES.values()}):
        raise ValueError("registry template ids are not unique")
    for entry in _TEMPLATES.values():
        for fragment in entry.fragments.values():
            for source in fragment.required_sources:
                if source not in DEMO_SOURCES:
                    raise ValueError(
                        f"fragment source outside DEMO_SOURCES: {source}"
                    )
                if source not in fragment.text:
                    raise ValueError(
                        "declared source missing from fragment text (lint)"
                    )
        if entry.template_id == "project.profile-v2" and entry.edit_allowlist:
            raise ValueError("profile-v2 must have an empty edit allowlist")
        if entry.template_id == "project.compare-v2" and not entry.edit_allowlist:
            raise ValueError("compare-v2 must declare the set_flag allowlist")
        if entry.min_entities < 1 or entry.max_entities < entry.min_entities:
            raise ValueError("entity cardinality is inconsistent")
        probe_entities = ["AAPL", "NVDA", "MSFT", "TSLA"][: entry.max_entities]
        if entry.min_entities >= 2:
            probe_entities = ["AAPL", "NVDA", "MSFT", "TSLA"][
                : max(entry.min_entities, 2)
            ]
        for include_market in (False, True):
            workflow = _expand(entry, probe_entities, include_market)
            seen: dict[str, str] = {}
            for op in workflow["ops"]:
                from analytics_agent.catalog.normalize import intrinsic_digest

                intrinsic = dict(op)
                intrinsic.pop("id", None)
                digest = intrinsic_digest(op)
                if digest in seen:
                    raise ValueError(
                        "probe render produced duplicate intrinsic content"
                    )
                seen[digest] = op["id"]


validate_registry()