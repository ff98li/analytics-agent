"""Additive dynamic planning tranche (task 20260909-dynamic-planning-pilot).

Versioned logical-DAG generation contracts, fail-closed structural/policy
validation, planner, separated development assessment, and pilot CLI
support.  This package is additive: no existing analytics-agent interface is
modified, and nothing here is an executable Lumilake emitter.
"""

from analytics_agent.dynamic.models import (
    ContextPackage,
    DerivedColumn,
    DynamicPlan,
    DynamicValidationResult,
    GenerationInput,
    PlannerConfig,
    PlannerOutcome,
    StrictContract,
    TransportTrace,
    ValidationIssue,
    frozen_snapshot,
    revalidate,
    snapshot_sha256,
)
from analytics_agent.dynamic.operators import (
    ARITY,
    OperatorError,
    derive_node_schema,
)

__all__ = [
    "ARITY",
    "ContextPackage",
    "DerivedColumn",
    "DynamicPlan",
    "DynamicValidationResult",
    "GenerationInput",
    "OperatorError",
    "PlannerConfig",
    "PlannerOutcome",
    "StrictContract",
    "TransportTrace",
    "ValidationIssue",
    "derive_node_schema",
    "frozen_snapshot",
    "revalidate",
    "snapshot_sha256",
]