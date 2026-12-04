"""Versioned SQLite migration kernel (batch 1: registry, schema, transaction).

This batch exposes the immutable registry, read-only planning and the
lock-guarded transactional applier, plus the frozen v1 production schema. The
startup guard, profile initializer, manifests, pairing, backup and restore
layers arrive in later batches.
"""

from quantide.migrations.baseline import (
    BASELINE_CHECKSUM,
    BASELINE_NAME,
    BASELINE_SQL,
    BASELINE_STATEMENTS,
    BASELINE_TABLES,
    BASELINE_VERSION,
    PRODUCTION_REGISTRY,
    BaselineError,
    create_v1_database,
    verify_v1_schema,
)
from quantide.migrations.registry import (
    MIGRATION_CHECKSUM_PREFIX,
    Migration,
    MigrationContext,
    MigrationRegistry,
    MigrationRegistryError,
    MigrationStep,
    compute_checksum,
)
from quantide.migrations.runner import (
    MigrationError,
    MigrationPlan,
    MigrationResult,
    RunnerState,
    apply_migrations,
    plan_migrations,
)

__all__ = [
    "BASELINE_CHECKSUM",
    "BASELINE_NAME",
    "BASELINE_SQL",
    "BASELINE_STATEMENTS",
    "BASELINE_TABLES",
    "BASELINE_VERSION",
    "BaselineError",
    "MIGRATION_CHECKSUM_PREFIX",
    "Migration",
    "MigrationContext",
    "MigrationError",
    "MigrationPlan",
    "MigrationRegistry",
    "MigrationRegistryError",
    "MigrationResult",
    "MigrationStep",
    "PRODUCTION_REGISTRY",
    "RunnerState",
    "apply_migrations",
    "compute_checksum",
    "create_v1_database",
    "plan_migrations",
    "verify_v1_schema",
]
