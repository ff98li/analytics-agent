"""Phase 2 catalog package (B1–B4 subsets).

Shipped APIs: canonicalization, strict contracts and the trusted
scope/private-URI authority (B1), the shared alpha-rename normalization
(B2), the template registry with the two reference templates (B3), and
the deterministic renderer (B4).  Validator and scorers arrive in later
batches and are intentionally not exported yet.
"""

from analytics_agent.catalog.canonical import (
    MAX_CANONICAL_DEPTH,
    CanonicalizationError,
    assert_json_safe,
    canonical_json_bytes,
    canonical_sha256,
    loads_strict,
)
from analytics_agent.catalog.contracts import (
    CatalogScope,
    EditAction,
    RenderContext,
    RenderError,
    RenderedJob,
    TypedDraft,
)
from analytics_agent.catalog.scope import (
    CATALOG_MAX_COMPARE_ENTITIES,
    DEMO_SOURCES,
    PRIVATE_BUCKETS,
    normalize_entity,
    validate_private_uri,
    validate_scope,
)
from analytics_agent.catalog.normalize import (
    MatchResult,
    intrinsic_content,
    intrinsic_digest,
    match_nodes,
    rewrite_workflow,
    typed_edges,
)
from analytics_agent.catalog.registry import (
    CATALOG_VERSION,
    catalog_hash,
    get_template,
    list_templates,
    role_key_for,
    validate_registry,
)
from analytics_agent.catalog.contracts import (
    FragmentSpec,
    RelationRule,
    RoleBinding,
    TemplateEntry,
)
from analytics_agent.catalog.renderer import render_draft

__all__ = [
    "MAX_CANONICAL_DEPTH",
    "CanonicalizationError",
    "assert_json_safe",
    "canonical_json_bytes",
    "canonical_sha256",
    "loads_strict",
    "EditAction",
    "TypedDraft",
    "CatalogScope",
    "RenderContext",
    "RenderedJob",
    "RenderError",
    "PRIVATE_BUCKETS",
    "CATALOG_MAX_COMPARE_ENTITIES",
    "DEMO_SOURCES",
    "normalize_entity",
    "validate_scope",
    "validate_private_uri",
    "MatchResult",
    "intrinsic_content",
    "intrinsic_digest",
    "match_nodes",
    "rewrite_workflow",
    "typed_edges",
    "CATALOG_VERSION",
    "catalog_hash",
    "get_template",
    "list_templates",
    "role_key_for",
    "validate_registry",
    "FragmentSpec",
    "RelationRule",
    "RoleBinding",
    "TemplateEntry",
    "render_draft",
]