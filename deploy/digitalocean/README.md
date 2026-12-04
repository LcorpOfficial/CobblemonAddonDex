# Run on DigitalOcean

Use an **Ubuntu 24.04 LTS Droplet** with SSH access and sudo privileges.
Start with **at least 2 GB RAM**; larger packs and concurrent addon changes may
need more. A 1 GB Droplet can spend most of its time swapping during addon changes.
A domain is optional. Allow inbound TCP **80** in any cloud or Ubuntu firewall;
also allow **443** if using a domain with HTTPS. Keep SSH access allowed too.

## Install

On the Droplet, clone your `CobblemonAddonDex` repo:

```bash
sudo apt-get update
sudo apt-get install -y git
git clone YOUR_REPOSITORY_URL CobblemonAddonDex
cd CobblemonAddonDex
```

Place your addon folders, ZIPs or JARs in `addons/`, then run:

**Without a domain:** use the Droplet's public IPv4 address.

```bash
sudo bash deploy/digitalocean/setup.sh \
  --ip YOUR_DROPLET_IP --addons-from "$PWD/addons"
```

Open **http://YOUR_DROPLET_IP** when setup finishes. This serves the site over HTTP.

**With a domain:** point its DNS at the Droplet, then run:

```bash
sudo bash deploy/digitalocean/setup.sh \
  --domain dex.example.com --addons-from "$PWD/addons"
```

Replace `dex.example.com` with your domain. Setup installs dependencies, downloads
assets and starts the site with automatic HTTPS. The first run takes several
minutes. Open **https://dex.example.com** when it finishes. To switch from an IP
to a domain later, run this same `--domain` command; it preserves addons and branding.

## Customize

Edit `/var/lib/cobblemon-addon-dex/custom/site.toml` for the title, logo and colors.
Put your custom logo in the same folder, then run
`sudo systemctl restart cobblemon-addon-dex`.
See the [branding example](../../README.md#customize-the-site). Manual and automatic
updates preserve this folder; back it up separately.

The app keeps two addon selections in memory by default; others reload from disk.
Larger servers can set `DEX_CACHE_SELECTIONS=4` (up to 8) in
`/etc/cobblemon-addon-dex.env`, then restart the service.

## Update

From your cloned `CobblemonAddonDex` folder:

```bash
git pull --ff-only
sudo bash deploy/digitalocean/update.sh --addons-from "$PWD/addons"
```

This deploys the latest code and copies new or replaced addons. Expect brief
downtime. With up to four addons, deployment prepares every combination on disk,
including page data, models, dictionary data and item icons. Only two selections
stay in RAM. The first build can take several minutes; later builds reuse caches.
With more addons, deployment prepares the default selection to limit build time.
With `allow_addon_selection = false` in `site.toml`, it only prepares all addons enabled.
Installed addons, branding and generated data are preserved. Add `--sync-source`
to also update the base Cobblemon assets.

## Automatic updates (optional)

To update daily at **04:00 in the Droplet's timezone**, enable cron and edit
root's schedule:

```bash
sudo apt-get install -y cron
sudo systemctl enable --now cron
sudo crontab -e
```

Add these two lines. Replace `deploy` with the user who owns the clone and adjust
the repo path. Keep the scheduled command on one line:

```cron
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
0 4 * * * (runuser -u deploy -- env GIT_TERMINAL_PROMPT=0 git -C /home/deploy/CobblemonAddonDex pull --ff-only && bash /home/deploy/CobblemonAddonDex/deploy/digitalocean/update.sh --addons-from /home/deploy/CobblemonAddonDex/addons) >> /var/log/cobblemon-addon-dex-update.log 2>&1
```

Git runs as the repo owner; deployment runs as root. Private repos need Git
credentials that work without prompts. Each run briefly restarts the site,
even if no code changed. A failed Git pull skips deployment.

Read update logs with `sudo tail -n 50 /var/log/cobblemon-addon-dex-update.log`.
To disable automatic updates, remove the scheduled command with `sudo crontab -e`.
See [Ubuntu's cron guide](https://help.ubuntu.com/community/CronHowto) for other schedules.

## Remove an addon

Stop the site, remove the pack from `/var/lib/cobblemon-addon-dex/addons/` and
from your repo's `addons/` folder, then run the update command above. Removing a
pack only from the repo does not remove the installed copy.

## Status and logs

```bash
sudo systemctl status cobblemon-addon-dex --no-pager
sudo journalctl -u cobblemon-addon-dex -n 50 --no-pager
```

To restart: `sudo systemctl restart cobblemon-addon-dex`.
