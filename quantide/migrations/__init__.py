"""Versioned SQLite migration kernel (batches 1-2).

Batch 1 exposes the immutable registry, read-only planning and the lock-guarded
transactional applier, plus the frozen v1 production schema. Batch 2 adds the v1
manifest primitives, the strict production-profile inspector, the explicit v1
profile initializer and the first-install data-home pairing. The startup guard,
backup, restore, rehearsal and installer wiring arrive later.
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
from quantide.migrations.initialize import (
    DATABASE_FILE_NAME,
    PROFILE_LOCK_NAME,
    InitializedProfile,
    ProfileInitError,
    initialize_v1_profile,
)
from quantide.migrations.manifests import (
    CONFIG_MANIFEST_NAME,
    CONFIG_STORES,
    DATA_MANIFEST_NAME,
    DATA_STORES,
    PROFILE_ID_KEY,
    ManifestError,
    ManifestStore,
    build_config_manifest,
    build_data_manifest,
    create_config_manifest,
    create_data_manifest,
    inspect_config_payload,
    inspect_data_payload,
    is_valid_profile_id,
    new_profile_id,
    verify_config_manifest,
    verify_data_manifest,
)
from quantide.migrations.pairing import (
    DataPairingError,
    PairedDataHome,
    pair_new_data_home,
    preflight_data_home,
)
from quantide.migrations.profile import (
    ProfileError,
    inspect_production_profile,
    require_current_profile,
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
from quantide.migrations.startup import (
    StartupProfile,
    StartupStorageError,
    inspect_startup_profile,
)

__all__ = [
    "BASELINE_CHECKSUM",
    "BASELINE_NAME",
    "BASELINE_SQL",
    "BASELINE_STATEMENTS",
    "BASELINE_TABLES",
    "BASELINE_VERSION",
    "BaselineError",
    "CONFIG_MANIFEST_NAME",
    "CONFIG_STORES",
    "DATA_MANIFEST_NAME",
    "DATA_STORES",
    "DATABASE_FILE_NAME",
    "DataPairingError",
    "MIGRATION_CHECKSUM_PREFIX",
    "ManifestError",
    "ManifestStore",
    "Migration",
    "MigrationContext",
    "MigrationError",
    "MigrationPlan",
    "MigrationRegistry",
    "MigrationRegistryError",
    "MigrationResult",
    "MigrationStep",
    "PRODUCTION_REGISTRY",
    "PROFILE_ID_KEY",
    "PROFILE_LOCK_NAME",
    "PairedDataHome",
    "ProfileError",
    "ProfileInitError",
    "InitializedProfile",
    "RunnerState",
    "StartupProfile",
    "StartupStorageError",
    "apply_migrations",
    "build_config_manifest",
    "build_data_manifest",
    "compute_checksum",
    "create_config_manifest",
    "create_data_manifest",
    "create_v1_database",
    "initialize_v1_profile",
    "inspect_config_payload",
    "inspect_data_payload",
    "inspect_production_profile",
    "inspect_startup_profile",
    "is_valid_profile_id",
    "new_profile_id",
    "pair_new_data_home",
    "plan_migrations",
    "preflight_data_home",
    "require_current_profile",
    "verify_config_manifest",
    "verify_data_manifest",
    "verify_v1_schema",
]
