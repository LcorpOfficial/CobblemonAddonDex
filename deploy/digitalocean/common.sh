#!/usr/bin/env bash
# Shared by setup.sh and update.sh. All deployment paths are deliberately fixed.
set -Eeuo pipefail

INSTALL=/opt/cobblemon-addon-dex
APP="$INSTALL/app"
VENV="$INSTALL/venv"
STATE=/var/lib/cobblemon-addon-dex
SERVICE=cobblemon-addon-dex
ACCOUNT=cobbledex
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SOURCE_DIR="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
ADDONS_FROM=
SYNC_SOURCE=0
DOMAIN=
IP_ADDRESS=

die() { printf '%s\n' "Error: $*" >&2; exit 1; }

parse_args() {
    while (( $# )); do
        case "$1" in
            --source-dir|--addons-from|--domain|--ip)
                (( $# >= 2 )) || die "$1 requires a value"
                case "$1" in
                    --source-dir) SOURCE_DIR="$2" ;;
                    --addons-from) ADDONS_FROM="$2" ;;
                    --domain) DOMAIN="$2" ;;
                    --ip) IP_ADDRESS="$2" ;;
                esac
                shift 2 ;;
            --sync-source) SYNC_SOURCE=1; shift ;;
            *) die "Unknown option: $1 (see deploy/digitalocean/README.md)" ;;
        esac
    done
}

preflight() {
    [[ $EUID -eq 0 ]] || die "Run with sudo bash."
    [[ -f /etc/os-release ]] || die "Ubuntu 24.04 LTS is required."
    # shellcheck disable=SC1091
    source /etc/os-release
    [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || die "This installer targets Ubuntu 24.04 LTS."
    SOURCE_DIR="$(realpath -e -- "$SOURCE_DIR")"
    for required in app.py addon_data.py addon_metadata.py dictionary_query.py dictionary_items.py item_lore.py item_recipes.py precache.py view_cache.py site_config.py social_links.py site.example.toml static/data/item-tags/1.21.1.json requirements-production.txt deploy/digitalocean/common.sh; do
        [[ -f "$SOURCE_DIR/$required" ]] || die "Invalid release folder: missing $required"
    done
    if [[ -n "$ADDONS_FROM" ]]; then
        ADDONS_FROM="$(realpath -e -- "$ADDONS_FROM")"
        [[ -d "$ADDONS_FROM" ]] || die "--addons-from must be a directory."
    fi
    [[ "$(realpath -m -- "$INSTALL")" == "$INSTALL" && ! -L "$APP" ]] || die "Unexpected symlink in the installation path."
    [[ "$(realpath -m -- "$STATE")" == "$STATE" ]] || die "Unexpected symlink in the state path."
    exec 9>/run/lock/cobblemon-addon-dex.lock
    flock -n 9 || die "Another deployment is running."
    trap 'printf "Deployment failed. Check the error above; existing addon/source/cache files are preserved.\n" >&2' ERR
}

prepare_directories() {
    if ! id "$ACCOUNT" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "$STATE" --shell /usr/sbin/nologin "$ACCOUNT"
    fi
    install -d -m 0755 "$INSTALL" "$APP"
    install -d -o "$ACCOUNT" -g "$ACCOUNT" -m 0750 "$STATE" "$STATE/addons" "$STATE/source" "$STATE/data" "$STATE/custom"
    for folder in addons source data custom; do
        if [[ -L "$APP/$folder" ]]; then
            [[ "$(readlink -f -- "$APP/$folder")" == "$STATE/$folder" ]] || die "Unexpected $folder symlink."
        elif [[ -e "$APP/$folder" ]]; then
            die "$APP/$folder already exists as a real directory; move its contents into $STATE/$folder first."
        else
            ln -s -- "$STATE/$folder" "$APP/$folder"
        fi
    done
    if [[ ! -e "$STATE/custom/site.toml" ]]; then
        install -o root -g "$ACCOUNT" -m 0640 "$SOURCE_DIR/site.example.toml" "$STATE/custom/site.toml"
    fi
    # Reject invalid branding before stopping the running application.
    python3 "$SOURCE_DIR/site_config.py" "$STATE/custom"
}

copy_release() {
    if [[ "$SOURCE_DIR" != "$APP" ]]; then
        # Excluded state symlinks are protected from --delete as well as copying.
        rsync -rlt --delete --chmod=D755,F644 \
            --exclude='/.git/' --exclude='/.github/' --exclude='/.venv/' \
            --exclude='/.codex/' --exclude='/.agents/' --exclude='/.aws/' \
            --exclude='/addons' --exclude='/source' --exclude='/data' --exclude='/custom' \
            --exclude='/logs' --exclude='/dist' --exclude='__pycache__/' --exclude='*.pyc' \
            "$SOURCE_DIR/" "$APP/"
    fi
    if [[ -n "$ADDONS_FROM" && "$ADDONS_FROM" != "$STATE/addons" ]]; then
        # Add/replace uploaded packs; never remove installed packs implicitly.
        rsync -rlt --chmod=D750,F640 --chown="$ACCOUNT:$ACCOUNT" "$ADDONS_FROM/" "$STATE/addons/"
    fi
    chown -R "$ACCOUNT:$ACCOUNT" "$STATE"
}

install_dependencies() {
    python3 -c 'import sys; assert sys.version_info >= (3, 12), "Python 3.12+ required"'
    [[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --disable-pip-version-check -r "$APP/requirements-production.txt"
    if [[ ! -f /etc/cobblemon-addon-dex.env ]]; then
        install -o root -g "$ACCOUNT" -m 0640 "$APP/deploy/digitalocean/environment" /etc/cobblemon-addon-dex.env
    fi
    install -m 0644 "$APP/deploy/digitalocean/cobblemon-addon-dex.service" /etc/systemd/system/cobblemon-addon-dex.service
    systemctl daemon-reload
}

build_data() {
    local arguments=()
    if [[ "$SYNC_SOURCE" == 1 || ! -d "$STATE/source/cobblemon/.git" ]]; then
        arguments+=(--sync-source)
    fi
    # Match service ownership; no network pulls occur in the web process.
    (cd -- "$APP" && runuser -u "$ACCOUNT" -- env PYTHONDONTWRITEBYTECODE=1 "$VENV/bin/python" -u precache.py "${arguments[@]}")
}

start_app() {
    systemctl enable "$SERVICE"
    systemctl restart "$SERVICE"
    for (( attempt=0; attempt<90; attempt++ )); do
        if curl --fail --silent --max-time 2 http://127.0.0.1:5001/healthz >/dev/null; then
            printf '%s\n' "Application is healthy on 127.0.0.1:5001."
            return
        fi
        sleep 2
    done
    journalctl -u "$SERVICE" -n 40 --no-pager >&2
    die "Application did not become healthy; inspect journalctl -u $SERVICE."
}
