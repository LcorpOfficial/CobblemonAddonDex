"""Persist item icons, including missing assets, outside visitor requests."""
from pathlib import Path
from tempfile import NamedTemporaryFile

from item_assets import render_item


def missing_icon(output):
    return output.with_suffix('.missing')


def write_icon(output, resources, vanilla, spec, *, renderer=render_item):
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix='.png', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        if renderer(resources, vanilla, spec, temporary):
            temporary.replace(output)
            missing_icon(output).unlink(missing_ok=True)
            return True
        # The dataset hash changes when assets change. Don't retry an unavailable
        # icon on every visit or let those retries monopolize rendering threads.
        missing_icon(output).touch()
        return False
    finally:
        temporary.unlink(missing_ok=True)


def prebuild_dictionary_icons(payload, vanilla, output_dir, *, progress=None):
    total = len(payload['item_icons'])
    built = 0
    if progress:
        progress(0, total, built)
    for completed, (icon_id, spec) in enumerate(payload['item_icons'].items(), 1):
        output = output_dir / f"dictionary-{payload['key']}-{icon_id}.png"
        if not output.is_file() and not missing_icon(output).is_file():
            built += int(write_icon(output, payload['resources'], vanilla, spec))
        if progress and (completed % 25 == 0 or completed == total):
            progress(completed, total, built)
    return built, total
