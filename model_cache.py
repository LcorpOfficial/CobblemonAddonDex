"""Prepare model files before the web worker starts serving visitors."""
from pathlib import Path
from tempfile import NamedTemporaryFile

from pack_media import ModelReference, render_model


def model_references(rows):
    seen = set()
    for row in rows:
        for prefix in ('pack', 'pack_shiny'):
            model_id = row.get(f'{prefix}_model_id')
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            spec = row.get(f'{prefix}_model_spec')
            if spec is None:
                spec = {'geometry': row['pack_geometry'], 'texture': row['pack_texture']}
            yield model_id, ModelReference(**spec)


def write_model(output, resources, reference, *, renderer=render_model):
    """Publish complete files atomically, including when a build is interrupted."""
    content = renderer(resources, reference)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prebuild_models(dataset, output_dir, *, progress=None):
    """Build each regular/shiny model once; existing files survive restarts."""
    references = list(model_references(dataset.rows))
    total = len(references)
    built = 0
    if progress:
        progress(0, total, built)
    for completed, (model_id, reference) in enumerate(references, 1):
        output = output_dir / f'{dataset.key}-{model_id}.gltf'
        if not output.is_file():
            write_model(output, dataset.resources, reference)
            built += 1
        if progress and (completed % 25 == 0 or completed == total):
            progress(completed, total, built)
    return built, total
