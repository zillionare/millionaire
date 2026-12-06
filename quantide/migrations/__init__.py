"""Versioned SQLite migration kernel.

Exposes the immutable registry, read-only planning and the lock-guarded
transactional applier, plus the read-only startup guard and profile
initializer. The read-only ``doctor`` / ``migrate check`` commands live in
``quantide.service.upgrade_cli``. The cold single-database snapshot and its
strict manifest live in ``quantide.migrations.backup`` and
``quantide.migrations.backup_manifest``; the three-file profile backup
directory lives in ``quantide.migrations.profile_backup``; the read-only
inventory plan for a future complete backup lives in
``quantide.migrations.backup_inventory`` and can optionally include an explicit
read-only market-data plan from ``quantide.migrations.market_data_inventory``;
controlled staging of the planned
non-core user files lives in ``quantide.migrations.user_staging``; and the
candidate bundle assembler plus its offline read-only verifier live in
``quantide.migrations.backup_bundle`` (scope ``profile_bundle_candidate``, still
``complete_backup=false`` / ``restore_ready=false``); the read-only restore
preflight lives in ``quantide.migrations.restore_preflight`` and only plans an
isolated target mapping. The rehearsal-only selection cutover lives in
``quantide.migrations.rehearsal_cutover``: it only switches a dedicated marker
inside a brand-new private rehearsal root, never the installer ``current``
pointer or a production profile. The user-facing ``millionaire backup`` and
``millionaire restore`` commands live in ``quantide.service.backup_cli`` and
``quantide.service.restore_cli``; restore only rebuilds a verified candidate
into a new empty directory and never overwrites an existing profile. Installer
integration arrives in a later package.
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
