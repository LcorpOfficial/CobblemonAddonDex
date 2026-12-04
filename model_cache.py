"""Prepare model files before the web worker starts serving visitors."""
import gzip
import hashlib
import json
from pathlib import Path
import shutil
from functools import lru_cache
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


@lru_cache(maxsize=1)
def _renderer_signature():
    digest = hashlib.sha256(b'model-content-cache-v1')
    for name in ('pack_media.py', 'bedrock_animation.py'):
        digest.update(Path(__file__).with_name(name).read_bytes())
    return digest.digest()


def _shared_model(output, resources, reference):
    digest = hashlib.sha256(_renderer_signature())
    digest.update(json.dumps(reference.spec(), sort_keys=True).encode())
    paths = [reference.geometry, reference.texture, reference.poser, *reference.animation_files]
    paths += [path for layer in reference.layers for path in layer['frames']]
    for path in sorted(set(filter(None, paths))):
        digest.update(path.encode())
        digest.update(hashlib.sha256(resources[path]).digest())
    return output.parent / 'content' / f'{digest.hexdigest()}.gltf'


def _publish_copy(source, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix='.tmp', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.unlink()
        try:
            temporary.hardlink_to(source)
        except OSError:
            shutil.copy2(source, temporary)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)


def reuse_model(output, resources, reference):
    """Reuse identical effective assets across selections, preserving URL auth."""
    shared = _shared_model(output, resources, reference)
    if not shared.is_file():
        return False
    if not output.is_file():
        _publish_copy(shared, output)
    compressed = shared.with_suffix('.gltf.gz')
    if compressed.is_file() and not output.with_suffix('.gltf.gz').is_file():
        _publish_copy(compressed, output.with_suffix('.gltf.gz'))
    return True


def prepare_model(output, resources, reference, *, renderer=render_model, compress=False):
    shared = _shared_model(output, resources, reference)
    built = False
    if not shared.is_file():
        if output.is_file():
            _publish_copy(output, shared)
        else:
            write_model(shared, resources, reference, renderer=renderer)
            built = True
    if compress:
        precompress_model(shared)
    reuse_model(output, resources, reference)
    return built


def prebuild_models(dataset, output_dir, *, progress=None):
    """Build each regular/shiny model once; existing files survive restarts."""
    references = list(model_references(dataset.rows))
    total = len(references)
    built = 0
    if progress:
        progress(0, total, built)
    for completed, (model_id, reference) in enumerate(references, 1):
        output = output_dir / f'{dataset.key}-{model_id}.gltf'
        built += int(prepare_model(output, dataset.resources, reference, compress=True))
        if progress and (completed % 25 == 0 or completed == total):
            progress(completed, total, built)
    return built, total


def precompress_model(output):
    """Compress on deployment, using bounded buffers instead of visitor CPU."""
    compressed = output.with_suffix(output.suffix + '.gz')
    if compressed.is_file() and compressed.stat().st_mtime_ns >= output.stat().st_mtime_ns:
        return compressed
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            with output.open('rb') as source, gzip.GzipFile(
                    filename='', mode='wb', fileobj=stream, compresslevel=6, mtime=0) as encoded:
                shutil.copyfileobj(source, encoded, length=65536)
        temporary.replace(compressed)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return compressed
