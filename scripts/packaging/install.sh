#!/bin/sh
set -eu

archive_root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
scope=user
service_user=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --system) scope=system; shift ;;
        --user) service_user=${2:?--user requires an account}; shift 2 ;;
        *) printf '%s\n' "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
if [ "$scope" = system ]; then
    [ "$(id -u)" = 0 ] || { printf '%s\n' 'System installation requires sudo.' >&2; exit 1; }
    [ -n "$service_user" ] && [ "$service_user" != root ] || {
        printf '%s\n' 'Use --system --user <non-root-account>.' >&2; exit 2;
    }
    install_root=${MILLIONAIRE_INSTALL_ROOT:-/usr/local/share/millionaire}
    bin_dir=${MILLIONAIRE_BIN_DIR:-/usr/local/bin}
    set -- --system --user "$service_user"
else
    install_root=${MILLIONAIRE_INSTALL_ROOT:-"$HOME/.local/share/millionaire"}
    bin_dir=${MILLIONAIRE_BIN_DIR:-"$HOME/.local/bin"}
    # Native services explicitly choose durable data; source runs default to tmp.
    data_home="$HOME/.millionaire"
    if [ -d "$HOME/.quantide" ] && [ ! -e "$data_home" ]; then
        data_home="$HOME/.quantide"
    fi
    export QUANTIDE_DATA_HOME="${QUANTIDE_DATA_HOME:-$data_home}"
    set --
fi
mkdir -p "$install_root/versions" "$bin_dir"
if [ -e "$install_root/current" ] && [ ! -f "$install_root/.millionaire-install" ]; then
    printf '%s\n' 'The destination is not a managed Millionaire installation.' >&2
    exit 1
fi
previous=
if [ -L "$install_root/current" ]; then previous=$(readlink "$install_root/current"); fi
version=$(cat "$archive_root/VERSION")
destination=$(mktemp -d "$install_root/versions/$version.XXXXXX")
cp -R "$archive_root/runtime" "$archive_root/millionaire" "$destination/"
if [ -d "$archive_root/skills" ]; then
    cp -R "$archive_root/skills" "$destination/"
fi
if [ -d "$archive_root/Millionaire.app" ]; then
    cp -R "$archive_root/Millionaire.app" "$destination/"
fi
if [ -d "$archive_root/MillionaireService.app" ]; then
    cp -R "$archive_root/MillionaireService.app" "$destination/"
fi
if [ "$scope" = system ]; then chmod 755 "$install_root" "$install_root/versions" "$destination"; fi
committed=false
switched=false
installed=false
stopped=false
stop_failed=false
left_stopped=false
migrated=false
partial=false
apply_unknown=false
started=false
recovered=false
current_restored=false
registration_refused=false
pre_migration_version=
backup_dir=
recovery_dir=
rollback() {
    result=$?
    trap - 0
    if [ "$committed" = true ]; then
        exit "$result"
    fi
    # The database is fully migrated but activation did not finish. The old
    # program must not open the migrated database, so attempt a safe recovery:
    # stop the new service, rebuild the verified pre-migration backup into a
    # controlled target, prove it, put the old runtime back, and only report
    # recovered when the old version's health passes.
    if [ "$migrated" = true ] && [ "$partial" != true ]; then
        recovery_ok=true
        # 1) Stop the new service and require a clean stop before touching data.
        if [ "$started" = true ]; then
            if ! "$install_root/current/millionaire" service stop "$@" >/dev/null 2>&1; then
                recovery_ok=false
                printf '%s\n' 'Installation failed after a successful migration; activation did not finish.' >&2
                printf '%s\n' 'The new service could not be stopped, so no recovery was attempted.' >&2
                printf '%s\n' "Verified backup: $backup_dir; data restore: not attempted." >&2
                printf '%s\n' 'Stop the new service manually before restoring the backup.' >&2
            fi
        fi
        if [ "$recovery_ok" = true ]; then
            # 2) Rebuild the verified backup into a brand-new controlled target.
            recovery_root=${MILLIONAIRE_RECOVERY_ROOT:-$install_root/recovery}
            recovery_dir=$recovery_root/$version.$$
            mkdir -p "$recovery_root"
            recovery_out=$(
                "$destination/runtime/bin/python3.13" -m quantide.service.installer_recovery \
                    "$backup_dir" "$recovery_dir" "$pre_migration_version" 2>/dev/null
            ) || recovery_ok=false
            recovered_config=
            recovered_data=
            if [ "$recovery_ok" = true ]; then
                recovered_config=$(
                    printf '%s' "$recovery_out" | "$destination/runtime/bin/python3.13" \
                        -c 'import json,sys; print(json.load(sys.stdin).get("config_home",""))' 2>/dev/null
                ) || true
                recovered_data=$(
                    printf '%s' "$recovery_out" | "$destination/runtime/bin/python3.13" \
                        -c 'import json,sys; print(json.load(sys.stdin).get("data_home",""))' 2>/dev/null
                ) || true
                [ -n "$recovered_config" ] && [ -n "$recovered_data" ] || recovery_ok=false
            fi
            # 2b) On platforms whose registration cannot persist these roots
            # (Linux systemd keeps only its durable base writable), refuse
            # before switching ``current`` or starting any service. Never claim
            # recovery with a unit that would actually read the migrated profile.
            if [ "$recovery_ok" = true ]; then
                if ! "$destination/runtime/bin/python3.13" \
                    -m quantide.service.installer_registration \
                    "$recovered_config" "$recovered_data" >/dev/null 2>&1; then
                    recovery_ok=false
                    registration_refused=true
                    printf '%s\n' 'The recovered profile cannot be registered safely by this service manager.' >&2
                    printf '%s\n' "Recovered profile: $recovered_config (not registered; current not switched)." >&2
                fi
            fi
            # 3) Put the old runtime back and point it at the recovered profile.
            if [ "$recovery_ok" = true ] && [ -n "$previous" ]; then
                rm -f "$install_root/current"
                ln -s "$previous" "$install_root/current"
                current_restored=true
                export QUANTIDE_CONFIG_HOME="$recovered_config"
                export QUANTIDE_DATA_HOME="$recovered_data"
                if "$previous/millionaire" service install "$@" >/dev/null 2>&1 \
                    && "$previous/millionaire" service start "$@" >/dev/null 2>&1; then
                    # HealthExpectation.from_current() must come from the old
                    # runtime, not the staged successor that failed activation.
                    if "$previous/runtime/bin/python3.13" "$archive_root/wait-for-service.py" --strict >/dev/null 2>&1; then
                        recovered=true
                    else
                        recovery_ok=false
                        if "$previous/millionaire" service stop "$@" >/dev/null 2>&1; then
                            printf '%s\n' 'Recovered service failed its old-version health check and was stopped.' >&2
                        else
                            printf '%s\n' 'Recovered service failed its old-version health check; stop could not be confirmed.' >&2
                        fi
                    fi
                else
                    recovery_ok=false
                    printf '%s\n' 'Installing or starting the old service failed before health could be checked.' >&2
                fi
            fi
        fi
        if [ "$recovered" = true ]; then
            printf '%s\n' 'Installation failed, but the previous version was recovered.' >&2
            printf '%s\n' 'The new version failed its health check; the old runtime now serves the verified pre-migration backup.' >&2
            printf '%s\n' "Recovered profile: $recovered_config" >&2
            printf '%s\n' "Verified backup: $backup_dir" >&2
            printf '%s\n' 'The migrated database was kept as evidence and was not overwritten.' >&2
            rm -f "$install_root/current.new.$$"
            exit "$result"
        fi
        printf '%s\n' 'Installation failed after a successful migration; activation did not finish and recovery could not be confirmed.' >&2
        if [ "$current_restored" = true ]; then
            printf '%s\n' 'current points at the previous version and the recovered profile is in place, but old-service readiness is unconfirmed.' >&2
        elif [ "$registration_refused" = true ]; then
            printf '%s\n' 'current was not switched and no service was started: the service manager cannot persist the recovered profile.' >&2
        else
            printf '%s\n' 'current was not restored to the previous version.' >&2
        fi
        printf '%s\n' "Verified backup: $backup_dir" >&2
        printf '%s\n' 'The migrated database was kept as evidence. Restore the backup into a fresh directory before starting any service.' >&2
        rm -f "$install_root/current.new.$$"
        exit "$result"
    fi
    # Only tear down a new runtime that was actually installed or activated.
    if [ "$installed" = true ] || [ "$switched" = true ]; then
        if [ "$scope" = system ]; then
            "$destination/millionaire" control --uninstall --system >/dev/null 2>&1 || true
        else
            "$destination/millionaire" control --uninstall >/dev/null 2>&1 || true
        fi
        "$destination/millionaire" service uninstall "$@" >/dev/null 2>&1 || true
    fi
    # Put the old ``current`` back only if this run replaced it. A first
    # install has no previous version, so it must leave no dangling link.
    if [ "$switched" = true ]; then
        rm -f "$install_root/current"
        if [ -n "$previous" ]; then
            ln -s "$previous" "$install_root/current"
        fi
    fi
    # Restart the old service only if this run actually stopped it and it is
    # safe to run the old program against the database.
    if [ "$apply_unknown" = true ]; then
        printf '%s\n' 'Upgrade aborted at stage=apply; storage outcome unconfirmed. No service restart or version switch authorized.' >&2
        printf '%s\n' "Backup path: $backup_dir; data restore: not attempted." >&2
    elif [ "$left_stopped" = true ]; then
        printf '%s\n' 'Upgrade aborted at stage=apply (partial commit; exit 5).' >&2
        printf '%s\n' 'The database is at an intermediate version; current was not switched and no service will be started against it.' >&2
        printf '%s\n' "Verified backup: $backup_dir" >&2
        printf '%s\n' 'data restore: not attempted (in-place restore of the live profile is not implemented).' >&2
        printf '%s\n' 'Restore that backup into a fresh directory before starting any service.' >&2
    elif [ "$stopped" = true ] && [ -n "$previous" ]; then
        if "$previous/millionaire" service start "$@" >/dev/null 2>&1; then
            printf '%s\n' 'Installation failed; the previous service was restarted and the previous installation is active.' >&2
        else
            printf '%s\n' 'Installation failed; the previous service could not be restarted.' >&2
            printf '%s\n' 'The previous installation and its database were not changed; start the previous service manually.' >&2
        fi
    elif [ "$stop_failed" = true ]; then
        printf '%s\n' 'Installation failed; the old service stop could not be confirmed, so it was left as-is.' >&2
        printf '%s\n' 'current was not switched and the previous database was not migrated.' >&2
    else
        printf '%s\n' 'Installation failed; nothing was switched and the previous installation and service were left untouched.' >&2
    fi
    rm -f "$install_root/current.new.$$"
    rm -rf "$destination"
    exit "$result"
}
trap 'rollback "$@"' 0
if [ -n "$previous" ]; then
    # Read-only check with the staged runtime before touching the live install.
    # A normal pending migration is exit 3; a pending profile then stops the old
    # service, writes a verified cold backup, and applies the migration with the
    # staged runtime before ``current`` is replaced. Any non-CURRENT check result
    # aborts before the switch.
    check_rc=0
    check_out=$(
        "$destination/millionaire" migrate check --json 2>/dev/null
    ) || check_rc=$?
    check_verdict=$(
        printf '%s' "$check_out" | "$destination/runtime/bin/python3.13" \
            -m quantide.service.installer_apply_receipt --check "$check_rc" 2>/dev/null
    ) || true
    case "$check_verdict" in
        current) ;;
        pending)
            # Stop the old service only now, and record whether the stop was
            # confirmed so a later failure never touches a service this run did
            # not actually stop.
            stopped=true
            if ! "$previous/millionaire" service stop "$@"; then
                stop_failed=true
                stopped=false
                printf '%s\n' 'Upgrade aborted at stage=stop (old service did not stop cleanly).' >&2
                printf '%s\n' 'current was not switched, no new service was started, and the old database was not migrated.' >&2
                exit 1
            fi
            backup_root=${MILLIONAIRE_BACKUP_ROOT:-$install_root/backups}
            backup_dir=$backup_root/$version.$$
            if ! mkdir -p "$backup_root"; then
                printf '%s\n' 'Upgrade aborted at stage=backup: cannot prepare backup directory.' >&2
                printf '%s\n' "Backup path: $backup_dir; migration did not run; data restore: not required." >&2
                exit 1
            fi
            backup_rc=0
            backup_out=$(
                "$destination/millionaire" backup --output "$backup_dir" --json 2>/dev/null
            ) || backup_rc=$?
            backup_verdict=$(
                printf '%s' "$backup_out" | "$destination/runtime/bin/python3.13" \
                    -m quantide.service.installer_apply_receipt --backup \
                    "$backup_rc" "$backup_dir" 2>/dev/null
            ) || true
            if [ "$backup_verdict" != "verified" ]; then
                printf '%s\n' "Upgrade aborted at stage=backup (exit $backup_rc)." >&2
                if [ -e "$backup_dir" ]; then
                    printf '%s\n' "Backup path: $backup_dir (present but not verified)." >&2
                else
                    printf '%s\n' "Backup path: $backup_dir (no completed backup was produced)." >&2
                fi
                printf '%s\n' 'current was not switched, no new service was started, and the old database was not migrated.' >&2
                exit 1
            fi
            # Run the real apply against the same verified backup. Each step is
            # its own transaction, so a partial commit leaves the database at an
            # intermediate version that must never be served.
            # After starting apply, assume the old program is unsafe until a
            # structured receipt and the database check prove otherwise.
            apply_unknown=true
            apply_rc=0
            apply_out=$(
                "$destination/millionaire" migrate apply --backup-dir "$backup_dir" --json 2>/dev/null
            ) || apply_rc=$?
            verdict=$(
                printf '%s' "$apply_out" | "$destination/runtime/bin/python3.13" \
                    -m quantide.service.installer_apply_receipt "$apply_rc" \
                    "$destination/millionaire" "$previous/millionaire" \
                    "$backup_dir" "${QUANTIDE_CONFIG_HOME:-}" 2>/dev/null
            ) || true
            [ -n "$verdict" ] || verdict=unknown
            case "$verdict" in
                migrated)
                    apply_unknown=false
                    migrated=true
                    # Bind recovery to the version this run actually migrated
                    # from (the verified backup's version), never a hardcoded 1.
                    pre_migration_version=$(
                        printf '%s' "$apply_out" | "$destination/runtime/bin/python3.13" \
                            -c 'import json,sys; print(json.load(sys.stdin)["data"]["from_version"])' 2>/dev/null
                    ) || true
                    case "$pre_migration_version" in
                        ''|*[!0-9]*)
                            migrated=false
                            apply_unknown=true
                            printf '%s\n' 'Upgrade aborted at stage=apply; could not read the pre-migration version.' >&2
                            printf '%s\n' 'No service restart or version switch authorized.' >&2
                            exit 1
                            ;;
                    esac
                    ;;
                partial)
                    apply_unknown=false
                    partial=true
                    left_stopped=true
                    exit 1
                    ;;
                rolled-back)
                    apply_unknown=false
                    printf '%s\n' 'Upgrade aborted at stage=apply (rolled back; exit 5).' >&2
                    printf '%s\n' "Verified backup: $backup_dir" >&2
                    printf '%s\n' 'No migration step was committed and the backup still matches the live profile; the old database is unchanged.' >&2
                    exit 1
                    ;;
                unconfirmed-rollback)
                    # A clean-rollback receipt is not proof the profile still
                    # equals the backup. Do not restart the old service; report
                    # the recovery as unconfirmed.
                    apply_unknown=true
                    printf '%s\n' 'Upgrade aborted at stage=apply (rolled back, but recovery unconfirmed).' >&2
                    printf '%s\n' "Backup path: $backup_dir; the live profile no longer matches this backup." >&2
                    printf '%s\n' 'The old service was NOT restarted. Reconcile or restore from the backup before starting any service.' >&2
                    exit 1
                    ;;
                *)
                    printf '%s\n' "Upgrade aborted at stage=apply (exit $apply_rc)." >&2
                    printf '%s\n' "Verified backup: $backup_dir" >&2
                    exit 1
                    ;;
            esac
            ;;
        *)
            printf '%s\n' "Upgrade aborted at stage=check (exit $check_rc)." >&2
            printf '%s\n' 'current was not switched, no new service was started, and the old database was not migrated.' >&2
            exit 1
            ;;
    esac
fi
if [ -n "$previous" ] && [ "$stopped" != true ]; then
    stopped=true
    if ! "$previous/millionaire" service stop "$@"; then
        stop_failed=true
        stopped=false
        printf '%s\n' 'Installation failed; the old service did not stop cleanly.' >&2
        exit 1
    fi
fi
ln -s "$destination" "$install_root/current.new.$$"
"$destination/runtime/bin/python3.13" -c \
    'import os,sys; os.replace(sys.argv[1], sys.argv[2])' \
    "$install_root/current.new.$$" "$install_root/current"
switched=true
installed=true
"$install_root/current/millionaire" service install "$@"
"$install_root/current/millionaire" service start "$@"
started=true
"$destination/runtime/bin/python3.13" "$archive_root/wait-for-service.py" --strict
if [ "$scope" = system ]; then
    "$destination/millionaire" control --install --system
else
    "$destination/millionaire" control --install
fi
cp "$archive_root/uninstall.sh" "$install_root/uninstall.sh"
chmod 755 "$install_root/uninstall.sh"
printf '%s\n' "$scope" > "$install_root/service-scope"
printf '%s\n' "$bin_dir" > "$install_root/bin-dir"
printf '%s\n' 'Millionaire managed installation' > "$install_root/.millionaire-install"
ln -sf "$install_root/current/millionaire" "$bin_dir/millionaire"
committed=true
printf '%s\n' "Installed. Control: $bin_dir/millionaire control" \
    "Uninstall (retains data): sh $install_root/uninstall.sh"
