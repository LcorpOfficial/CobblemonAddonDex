# Cobblemon Addon Dex

Browse Pokémon added or changed by Cobblemon addons, with stats, moves,
evolutions, spawn information and model previews.

## Using the dex

- Open **Browse** to search and filter Pokémon.
- Open **Dictionary** for held items, abilities and moves. Toggle **Include base
  Cobblemon** to switch between addon changes and the full dictionary.
- Use **Addons**, next to Dictionary, to choose which installed addons
  contribute to your results. Your selection is saved in your browser.
- Browse, search and featured entries show only Pokémon affected by enabled
  addons. With no addons enabled, these lists are empty.
- Disabling an addon keeps base Cobblemon entry pages available, showing their
  base data. Pokémon exclusive to a disabled addon are unavailable until it is
  enabled again.

A new addon selection may take a few seconds to load the first time.

## Run locally on Windows

Install **Python 3.12+**, **Git** and **Node.js**, with each available on your PATH.
Then double-click **`run-site.bat`** and open **http://localhost:5001**.

The launcher installs dependencies and downloads or updates the required source
assets. The first launch may take several minutes and requires internet access.
Press **Ctrl+C** in the terminal to stop the site.

## Install addons

Place addon folders, ZIPs or JARs in the project's **`addons/`** folder, then
restart the site. To toggle a mod, resource pack and datapack together, put them
inside one shared folder:

```text
addons/
  example-addon/
    mod.jar
    resourcepack.zip
    datapack.zip
  another-addon.zip
```

Addon names and icons come from `pack.mcmeta` and `pack.png` when available.
If enabled addons change the same Pokémon, later addons in filename/folder order
take priority; unchanged data comes from base Cobblemon.

Addon authors can describe custom mechanics using [Dictionary metadata](docs/dictionary-addons.md).

## Customize the site

Edit these files in your `CobblemonAddonDex` repo:

| Change | Where |
| --- | --- |
| Site name in the header and browser tabs | Set `SITE_NAME` near the top of [app.py](app.py), e.g. `SITE_NAME = "My Server Dex"`. |
| Logo and browser icon | Replace [static/images/logo.png](static/images/logo.png) with your own square **512 × 512 PNG**, keeping the filename. |
| Homepage heading and description | Edit the `<h1>` and intro paragraph in [templates/home.html](templates/home.html). |
| Colors | Edit the `:root` variables at the top of [static/css/style.css](static/css/style.css), such as `--bg`, `--text` and `--accent`. |
| Name when saved to a phone's home screen | Edit `name` and `short_name` in [static/manifest.webmanifest](static/manifest.webmanifest), and `apple-mobile-web-app-title` in [templates/base.html](templates/base.html). |
| Footer text and links | Edit the `<footer>` in [templates/base.html](templates/base.html). |

Restart the local site after editing. On a Droplet, run the update command in the
[deployment guide](deploy/digitalocean/README.md#update) to publish your changes.
If you use automatic Git updates, commit your customizations to your repository.

## Hosting

For an **Ubuntu 24.04 LTS Droplet**, follow the
[DigitalOcean setup instructions](deploy/digitalocean/README.md).

## License

Derived from `CobblemonLCCDex`; see [LICENSE](LICENSE). Cobblemon and individual
addons retain their respective licenses.

Site icon by [Roundicons Freebies on Flaticon](https://www.flaticon.com/authors/roundicons-freebies).
