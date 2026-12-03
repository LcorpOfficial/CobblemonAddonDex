#!/usr/bin/env bash
# Usage: sudo bash deploy/digitalocean/setup.sh --domain dex.example.com [--addons-from PATH]
set -Eeuo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_args "$@"
preflight
[[ -n "$DOMAIN" ]] || die "Pass --domain dex.example.com after pointing its DNS at this Droplet."
python3 "$SOURCE_DIR/deploy/digitalocean/render_caddy.py" "$DOMAIN" >/dev/null

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-venv python3-pip nodejs git rsync curl ca-certificates caddy
prepare_directories
systemctl stop "$SERVICE" 2>/dev/null || true
copy_release
install_dependencies
SYNC_SOURCE=1
build_data
start_app

# Add a fragment without replacing other sites or Caddy's global options.
install -d -m 0755 /etc/caddy/sites-enabled
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
cp -p /etc/caddy/Caddyfile "$scratch/Caddyfile"
fragment=/etc/caddy/sites-enabled/cobblemon-addon-dex.caddy
[[ ! -f "$fragment" ]] || cp -p "$fragment" "$scratch/fragment"
python3 "$APP/deploy/digitalocean/render_caddy.py" "$DOMAIN" > "$fragment"
chmod 0644 "$fragment"
if ! grep -Eq '^[[:space:]]*import[[:space:]]+/etc/caddy/sites-enabled/\*\.caddy[[:space:]]*$' /etc/caddy/Caddyfile; then
    printf '\nimport /etc/caddy/sites-enabled/*.caddy\n' >> /etc/caddy/Caddyfile
fi
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile; then
    cp -p "$scratch/Caddyfile" /etc/caddy/Caddyfile
    if [[ -f "$scratch/fragment" ]]; then
        cp -p "$scratch/fragment" "$fragment"
    else
        rm -f -- "$fragment"
    fi
    die "Caddy validation failed; its previous configuration was restored."
fi
systemctl enable --now caddy
systemctl reload caddy
printf 'Setup finished. Check https://%s after DNS and ports 80/443 are ready.\n' "$DOMAIN"
