# Cobblemon Addon Dex

Browse Pokémon added or changed by Cobblemon addons, with stats, moves,
evolutions, spawn information and model previews.

## Using the dex

- Open **Browse** to search and filter Pokémon.
- On an entry page, use **✨** beside the types to toggle its shiny preview.
  The button is available when the selected form has a matching shiny resolver and assets.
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

Animated texture layers with `"interpolation": true` blend smoothly between
frames in the browser, including the last-to-first transition when looping.
Layers without that setting keep their frame-by-frame animation. After changing
a resolver, refresh the site's data/models to update the preview.
Layers can also scroll using `"scrolling": {"speedU": 0.2, "speedV": 0.2}`.
Scrolling supports either direction and continues across body-animation loops.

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

For mods, names, IDs, and icons come from NeoForge, Forge, Fabric, or Quilt
metadata before any bundled pack metadata. The addon menu shows the mod ID
beneath its name. Mod selection IDs stay stable when a versioned JAR is replaced.
Standalone packs use `pack.mcmeta` and `pack.png` when available.
If enabled addons change the same Pokémon, later addons in filename/folder order
take priority; unchanged data comes from base Cobblemon.

Addon authors can describe custom mechanics using [Dictionary metadata](docs/dictionary-addons.md).
Dictionary searches support queries such as `flag:slicing type:grass` and
`-flag:contact`; flag badges open the matching search. Missing item descriptions
fall back to translated lore from item or Filament definitions.
Dex searches also accept exact numbers such as `77`, `#077`, and `dex:77`.
The Evolution scope matches complete families; leave its query blank to find
Pokémon that can still evolve. Entry navigation follows National Dex order.
Item pages include Minecraft-style recipe diagrams and links to the Pokémon/forms
that can use the item. **Find drops** opens the matching Pokémon drop filter.

## Customize the site

Your branding lives in a separate folder that manual and automatic updates preserve.

- **Local:** create a `custom/` folder and copy [site.example.toml](site.example.toml)
  to `custom/site.toml`.
- **Droplet:** setup creates `/var/lib/cobblemon-addon-dex/custom/site.toml`.
  Edit that file with `sudo nano /var/lib/cobblemon-addon-dex/custom/site.toml`.

For example:

```toml
[site]
name = "My Server Dex"
short_name = "My Dex"
description = "Explore the Pokémon on our server."
logo = "logo.png"
footer_text = "Welcome to our community!"
allow_addon_selection = true

[colors]
accent = "#4ca37a"
accent_dark = "#367a5a"
```

Put your square **512 × 512 PNG** beside `site.toml` and set `logo` to its
filename. Leave `logo = ""` to keep the bundled icon. The name and logo apply to
the header, browser tabs, homepage and mobile app. The example file lists the
available colors; footer text is plain text.

Set `allow_addon_selection = false` under `[site]` to hide the Addons menu and
keep all installed addons enabled for everyone. Saved browser selections are ignored,
and the API blocks selection changes. The default is `true`.

Footer links go in a `[socials]` table. Each platform accepts one URL, a list of
URLs, or `{ url = "https://...", label = "Display name" }`. Icons are bundled;
labels come from URL handles/project slugs. Use `label` for Discord server names
or YouTube channel IDs that cannot identify a readable username from the URL.
See [site.example.toml](site.example.toml) for all supported platforms.

Restart the site after editing. On a Droplet, run
`sudo systemctl restart cobblemon-addon-dex`. Git ignores `custom/`, and deployment
keeps the Droplet's branding in persistent storage. Back up this folder separately.
If you previously edited app files for branding, move those values into `site.toml`
and undo those app edits before using automatic updates.

## Hosting

For an **Ubuntu 24.04 LTS Droplet**, follow the
[DigitalOcean setup instructions](deploy/digitalocean/README.md).
A domain is optional; you can start with HTTP on the Droplet's public IP address.

## License

Derived from `CobblemonLCCDex`; see [LICENSE](LICENSE). Cobblemon and individual
addons retain their respective licenses.

Site icon by [Roundicons Freebies on Flaticon](https://www.flaticon.com/authors/roundicons-freebies).
