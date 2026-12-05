"""Validate footer profiles and derive display handles without network calls."""
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit


PLATFORMS = {
    'x': ('X', {'x.com', 'twitter.com'}),
    'youtube': ('YouTube', {'youtube.com'}),
    'discord': ('Discord', {'discord.gg', 'discord.com'}),
    'modrinth': ('Modrinth', {'modrinth.com'}),
    'patreon': ('Patreon', {'patreon.com'}),
    'facebook': ('Facebook', {'facebook.com'}),
    'instagram': ('Instagram', {'instagram.com'}),
    'kofi': ('Ko-fi', {'ko-fi.com'}),
    'bluesky': ('Bluesky', {'bsky.app'}),
    'deviantart': ('DeviantArt', {'deviantart.com'}),
    'threads': ('Threads', {'threads.net', 'threads.com'}),
}


@dataclass(frozen=True)
class SocialLink:
    platform: str
    name: str
    url: str
    username: str


def _handle(platform, url):
    parts = [unquote(part) for part in url.path.split('/') if part]
    if not parts:
        return ''
    if platform == 'bluesky':
        return parts[1] if parts[0] == 'profile' and len(parts) > 1 else ''
    if platform == 'youtube':
        if parts[0].startswith('@'):
            return parts[0]
        return parts[1] if parts[0] in {'channel', 'c', 'user'} and len(parts) > 1 else ''
    if platform == 'discord':
        return parts[1] if parts[0] in {'invite', 'users'} and len(parts) > 1 else (
            parts[0] if (url.hostname or '').lower().removeprefix('www.') == 'discord.gg' else '')
    if platform == 'modrinth':
        return parts[1] if len(parts) > 1 and parts[0] in {
            'user', 'organization', 'project', 'mod', 'modpack', 'datapack', 'resourcepack', 'plugin', 'shader'} else ''
    if platform == 'patreon':
        if parts[0] == 'c':
            return parts[1] if len(parts) > 1 else ''
        if parts[0] == 'user':
            return parse_qs(url.query).get('u', [''])[0]
    if platform == 'facebook' and parts[0] == 'profile.php':
        return parse_qs(url.query).get('id', [''])[0]
    return parts[0]


def load_social_links(settings):
    if not isinstance(settings, dict):
        raise ValueError('Use a [socials] table with platform URLs.')
    unknown = settings.keys() - PLATFORMS.keys()
    if unknown:
        raise ValueError('Unknown social platform: '+', '.join(sorted(unknown)))
    links = []
    for platform, values in settings.items():
        for value in values if isinstance(values, list) else [values]:
            label = ''
            if isinstance(value, dict):
                if value.keys() - {'url', 'label'}:
                    raise ValueError(f'socials.{platform} supports url and label only.')
                label = value.get('label', '')
                value = value.get('url')
            if not isinstance(value, str) or not isinstance(label, str):
                raise ValueError(f'socials.{platform} must contain a URL or a table with url and label.')
            if any(ord(character) < 32 for character in value+label):
                raise ValueError(f'socials.{platform} cannot contain control characters.')
            url = urlsplit(value.strip())
            host = (url.hostname or '').lower().removeprefix('www.')
            if url.scheme != 'https' or host not in PLATFORMS[platform][1] or url.username or url.password or url.port not in (None, 443):
                raise ValueError(f'socials.{platform} must be an HTTPS link on its platform.')
            username = label.strip() or _handle(platform, url)
            if not username:
                raise ValueError(f'socials.{platform} must link to a profile/project, or supply a label.')
            links.append(SocialLink(platform, PLATFORMS[platform][0], value.strip(), username))
    return tuple(links)
