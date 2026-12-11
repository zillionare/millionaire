#!/bin/sh
# Install the shipped archive through its own installer for the target user.
#
# The product package enables only the current-user-home domain, so Installer
# runs this script as the logged-in user without asking for administrator
# rights. Everything is installed beneath that user's home by install.sh,
# exactly like running it from the extracted archive.
set -eu

if [ "$(id -u)" = 0 ]; then
    printf '%s\n' 'This package installs for the current user only.' \
        'Do not run it with sudo or install it for all users.' \
        'For a system-wide install, use the .tar.gz archive and run' \
        'sh install.sh --system --user <non-root-account>.' >&2
    exit 1
fi

scripts=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
archive="$scripts/payload.tar.gz"
if [ ! -f "$archive" ]; then
    printf '%s\n' 'The installation payload is missing from this package.' >&2
    exit 1
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/millionaire-pkg.XXXXXX")
cleanup() { rm -rf "$work"; }
trap cleanup EXIT HUP INT TERM

tar -xzf "$archive" -C "$work"
root=$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -n 1)
if [ -z "$root" ] || [ ! -f "$root/install.sh" ]; then
    printf '%s\n' 'The installation payload is incomplete.' >&2
    exit 1
fi

# Installer passes only HOME through from the caller, and the launchd job does
# not inherit the calling shell either. Pin the durable configuration profile
# explicitly (like install.sh pins the data directory), so the service always
# reads the same config root and never falls back to another account's home.
if [ -z "${QUANTIDE_CONFIG_HOME:-}" ]; then
    base="${XDG_CONFIG_HOME:-$HOME/.config}"
    if [ ! -d "$base/millionaire" ] && [ -d "$base/quantide" ]; then
        QUANTIDE_CONFIG_HOME="$base/quantide"
    else
        QUANTIDE_CONFIG_HOME="$base/millionaire"
    fi
    export QUANTIDE_CONFIG_HOME
fi

sh "$root/install.sh"
