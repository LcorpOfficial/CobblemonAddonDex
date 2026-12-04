"""Regenerate the bundled tag baseline; never run by the web process."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.request import Request, urlopen
from zipfile import ZipFile


PROJECT = Path(__file__).resolve().parents[1]
MINECRAFT_VERSION = '1.21.1'
FABRIC_TAG_VERSION = '2.12.0+c3656daa19'
SOURCES = [
    ('Minecraft data', f'https://codeload.github.com/misode/mcmeta/zip/{MINECRAFT_VERSION}-data'),
    ('Fabric convention tags', 'https://maven.fabricmc.net/net/fabricmc/fabric-api/'
     f'fabric-convention-tags-v2/{FABRIC_TAG_VERSION}/fabric-convention-tags-v2-{FABRIC_TAG_VERSION}.jar'),
]


def generate():
    tags, sources = {}, []
    for title, url in SOURCES:
        request = Request(url, headers={'User-Agent': 'CobblemonAddonDex tag data generator'})
        with urlopen(request, timeout=60) as response:
            content = response.read()
        sources.append({'name': title, 'url': url, 'sha256': hashlib.sha256(content).hexdigest()})
        count = 0
        with ZipFile(BytesIO(content)) as archive:
            for path in sorted(archive.namelist()):
                match = re.search(r'(?:^|/)data/([^/]+)/tags/items?/(.+)\.json$', path)
                if not match:
                    continue
                tag = f'{match[1]}:{match[2]}'
                payload = json.loads(archive.read(path))
                previous = tags.get(tag, {}).get('values', [])
                values = ([] if payload.get('replace') else previous) + payload.get('values', [])
                tags[tag] = {'values': values}
                count += 1
        print(f'{title}: {count} item tags.', flush=True)
    document = {'minecraft_version': MINECRAFT_VERSION, 'sources': sources, 'tags': tags}
    output = PROJECT/'static/data/item-tags'/f'{MINECRAFT_VERSION}.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(f'{len(tags)} bundled tags: {output}', flush=True)
    return output


if __name__ == '__main__':
    generate()
