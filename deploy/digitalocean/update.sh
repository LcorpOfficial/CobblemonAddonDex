#!/usr/bin/env bash
# Run from a cloned repo or extracted release, or pass --source-dir explicitly.
set -Eeuo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_args "$@"
preflight
[[ -d "$VENV" ]] || die "Run setup.sh first."
[[ -z "$DOMAIN" ]] || die "To change the hostname, rerun setup.sh --domain HOSTNAME."
prepare_directories
systemctl stop "$SERVICE"
copy_release
install_dependencies
build_data
start_app
printf '%s\n' 'Update finished; addon selections will use the rebuilt caches.'
