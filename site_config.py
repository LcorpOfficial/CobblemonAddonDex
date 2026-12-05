"""Load administrator-owned site settings without changing tracked app files."""
from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib
from social_links import SocialLink, load_social_links


@dataclass(frozen=True)
class SiteConfig:
    name: str = "Cobblemon Addon Dex"
    short_name: str = "Addon Dex"
    description: str = "Explore Pokémon added or changed by your enabled addons."
    footer_text: str = ""
    allow_addon_selection: bool = True
    logo_path: Path | None = None
    theme_color: str = "#152134"
    colors: dict[str, str] = field(default_factory=dict)
    socials: tuple[SocialLink, ...] = ()


def load_site_config(directory: Path) -> SiteConfig:
    path = directory / "site.toml"
    if not path.exists():
        return SiteConfig()
    try:
        with path.open("rb") as source:
            document = tomllib.load(source)
        if document.keys() - {"site", "colors", "socials"}:
            raise ValueError("Supported sections are [site], [colors], and [socials].")
        site = document.get("site", {})
        colors = document.get("colors", {})
        if not isinstance(site, dict) or not isinstance(colors, dict):
            raise ValueError("Use [site] and [colors] tables.")
        if site.keys() - {"name", "short_name", "description", "footer_text", "logo", "allow_addon_selection"}:
            raise ValueError("Unknown [site] setting; see site.example.toml.")
        for key, value in site.items():
            if key == "allow_addon_selection":
                if not isinstance(value, bool):
                    raise ValueError("site.allow_addon_selection must be true or false (without quotes).")
                continue
            if not isinstance(value, str):
                raise ValueError(f"site.{key} must be quoted text.")
            if key in {"name", "short_name"} and not value.strip():
                raise ValueError(f"site.{key} cannot be empty.")
        if colors.keys() - {"bg", "paper", "text", "muted", "accent", "accent_dark", "border", "theme"}:
            raise ValueError("Unknown [colors] setting; see site.example.toml.")
        for key, value in colors.items():
            if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                raise ValueError(f"colors.{key} must be a quoted six-digit hex color, such as \"#4ca37a\".")

        logo = site.pop("logo", "")
        logo_path = None
        if logo:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.[pP][nN][gG]", logo):
                raise ValueError("site.logo must be a PNG filename in the custom folder, such as logo.png.")
            logo_path = (directory / logo).resolve()
            if not logo_path.is_relative_to(directory.resolve()) or not logo_path.is_file():
                raise ValueError(f"site.logo must point to an existing PNG inside {directory}.")
        theme_color = colors.pop("theme", SiteConfig.theme_color)
        return SiteConfig(**site, logo_path=logo_path, theme_color=theme_color, colors=colors,
                          socials=load_social_links(document.get('socials', {})))
    except (ValueError, OSError) as error:
        raise ValueError(f"Invalid site settings in {path}: {error}") from error


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Validate site settings before deployment.")
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    try:
        load_site_config(arguments.directory)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print("Site settings are valid.")
