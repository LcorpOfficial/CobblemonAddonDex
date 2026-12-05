"""Render indexed Bedrock cube geometry as self-contained glTF previews."""
from __future__ import annotations

import base64
import json
import math
import struct
import re
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
from bedrock_animation import append_animations, bedrock_references, scalar


def _id(value):
    namespace, _, path = value.partition(":")
    return (namespace, path) if path else ("cobblemon", namespace)


@dataclass(frozen=True)
class ModelReference:
    geometry: str
    texture: str
    poser: str | None = None
    animation_files: tuple[str, ...] = ()
    layers: tuple[dict, ...] = ()

    def spec(self):
        return asdict(self)


def _texture_path(value):
    namespace, path = _id(value)
    path = f'assets/{namespace}/{path}'
    return path if path.endswith('.png') else path + '.png'


def render_model(resources, reference):
    geometry = json.loads(resources[reference.geometry])["minecraft:geometry"][0]
    animations = {}
    for path in reference.animation_files:
        animations.update(json.loads(resources[path]).get('animations', {}))
    poser = json.loads(resources[reference.poser]) if reference.poser else {}
    layers = [{**layer, 'images': [resources[path] for path in layer['frames']]} for layer in reference.layers]
    return convert_geometry(geometry, resources[reference.texture], animations=animations, poser=poser, layers=layers)


def _scrolling_settings(value):
    if not isinstance(value, dict):
        return None
    speeds = {}
    for key in ('speedU', 'speedV'):
        try:
            speed = float(value.get(key, 0))
        except (TypeError, ValueError, OverflowError):
            speed = 0
        speeds[key] = speed if math.isfinite(speed) else 0
    return speeds if any(speeds.values()) else None


class PackMedia:
    def __init__(self, resources):
        self.resources = resources
        self.models = {}
        self.resolvers = {}
        self.posers = {}
        self.animation_files = {}
        self.parsed_posers = {}
        for path, content in resources.items():
            if not path.endswith(".json") or "/bedrock/" not in path:
                continue
            namespace = path.split("/")[1]
            if '/animations/' in path or '/posers/' in path:
                folder = 'animations' if '/animations/' in path else 'posers'
                name = path.split(f'/{folder}/', 1)[-1].removesuffix('.json').removesuffix('.animation')
                index = self.animation_files if folder == 'animations' else self.posers
                index[(namespace, name)] = path
                index[(namespace, PurePosixPath(name).name)] = path
                continue
            try:
                payload = json.loads(content)
            except (ValueError, UnicodeError):
                continue
            if "minecraft:geometry" in payload:
                relative = path.split("/models/", 1)[-1].removesuffix(".json")
                self.models[(namespace, relative)] = path
                self.models[(namespace, PurePosixPath(relative).name)] = path
            if "variations" in payload and "species" in payload:
                species = re.sub(r"[^a-z0-9]", "", _id(str(payload["species"]))[1].lower())
                self.resolvers.setdefault(species, []).append(payload)
        for values in self.resolvers.values():
            values.sort(key=lambda item: item.get("order", 0))

    def affected_species(self, changed_paths) -> set[str]:
        """A texture/model-only resource pack still contributes its Pokémon."""
        affected = set()
        for species, resolvers in self.resolvers.items():
            for resolver in resolvers:
                for variation in resolver.get("variations", []):
                    model = variation.get("model")
                    if isinstance(model, str):
                        namespace, path = _id(model)
                        geometry = self.models.get((namespace, path), self.models.get((namespace, PurePosixPath(path).name)))
                        if geometry in changed_paths:
                            affected.add(species)
                    textures = [variation.get("texture")]
                    textures.extend(layer.get("texture") for layer in variation.get("layers", []) if isinstance(layer, dict))
                    for texture in textures:
                        for frame in texture.get('frames', []) if isinstance(texture, dict) else [texture]:
                            if isinstance(frame, str) and _texture_path(frame) in changed_paths:
                                affected.add(species)
                    poser_id = variation.get('poser')
                    if isinstance(poser_id, str):
                        poser_path = self.posers.get(_id(poser_id))
                        if poser_path in changed_paths:
                            affected.add(species)
                        for source in self._animation_sources(poser_path, poser_id):
                            if source in changed_paths:
                                affected.add(species)
        return affected

    def _poser(self, path):
        if path not in self.parsed_posers:
            self.parsed_posers[path] = json.loads(self.resources[path]) if path else {}
        return self.parsed_posers[path]

    def _animation_sources(self, poser_path, fallback):
        namespace, group = _id(fallback)
        groups = [(namespace, group)]
        for ref_group, _ in bedrock_references(json.dumps(self._poser(poser_path))):
            groups.append(_id(ref_group) if ':' in ref_group else (namespace, ref_group))
        result = []
        for key in groups:
            path = self.animation_files.get(key)
            if path and path not in result:
                result.append(path)
        return tuple(result)

    def resolve(self, row, *, shiny=False) -> ModelReference | None:
        species = str(row.get("species_id", ""))
        payloads = json.loads(row.get("raw_form_payloads_json", "[]") or "[]")
        aspects = {str(a).lower() for payload in payloads for a in payload.get("aspects", [])}
        for payload in json.loads(row.get("raw_species_payloads_json", "[]") or "[]"):
            aspects.update(str(a).lower() for a in payload.get("aspects", []))
        if not aspects and str(row.get("form_name", "Base")).lower() != "base":
            aspects.add(str(row["form_name"]).lower().replace(" ", "_"))
        if shiny:
            aspects.add("shiny")
        model, texture, poser = "", "", ""
        layers = {}
        # Match Cobblemon's ordered variation fallthrough: each property's last
        # matching value wins; layers merge by name across matching variations.
        matches = []
        for resolver in self.resolvers.get(species, []):
            for variation in resolver.get("variations", []):
                required = set(variation.get("aspects", []))
                condition = variation.get('condition', 'true')
                if isinstance(condition,str):
                    condition = re.sub(r"(?:q|query)\.has_aspect\(['\"]([^'\"]+)['\"]\)",
                                       lambda match:'1' if match[1] in aspects else '0',condition)
                if required.issubset(aspects) and scalar(condition,0):
                    matches.append((len(required), variation))
        for _, variation in matches:
            model = variation.get("model", model)
            texture = variation.get("texture", texture)
            poser = variation.get('poser', poser)
            for layer in variation.get('layers', []):
                # Cobblemon gives unnamed layers the same empty-string name,
                # so a form's texture replaces the fallback rather than stacking.
                layers[layer.get('name', '')] = layer
        if not isinstance(model, str) or not isinstance(texture, str) or not model or not texture:
            return None
        namespace, model_path = _id(model)
        geometry = self.models.get((namespace, model_path))
        if not geometry:
            geometry = self.models.get((namespace, PurePosixPath(model_path).name))
        tex_namespace, tex_path = _id(texture)
        texture_path = f"assets/{tex_namespace}/{tex_path}"
        if not texture_path.endswith(".png"):
            texture_path += ".png"
        if geometry and texture_path in self.resources:
            poser_path = self.posers.get(_id(poser)) if poser else None
            fallback = poser or f'{namespace}:{PurePosixPath(model_path).name.removesuffix(".geo")}'
            sources = self._animation_sources(poser_path, fallback)
            if not sources:
                sources = self._animation_sources(poser_path, f'{namespace}:{species}')
            resolved_layers = []
            for layer in layers.values():
                if layer.get('enabled') is False:
                    continue
                tex = layer.get('texture')
                frames = tex.get('frames', []) if isinstance(tex, dict) else [tex]
                paths = [_texture_path(frame) for frame in frames if isinstance(frame, str)]
                if paths and all(path in self.resources for path in paths):
                    resolved_layers.append({'name': layer.get('name', 'layer'), 'frames': paths,
                        'fps': max(.1, float(tex.get('fps', 10))) if isinstance(tex, dict) else 1,
                        'loop': tex.get('loop', True) if isinstance(tex, dict) else True,
                        'interpolation': bool(tex.get('interpolation', False)) if isinstance(tex, dict) else False,
                        'tint':layer.get('tint',[1,1,1,1]),
                        'emissive': bool(layer.get('emissive')), 'translucent': bool(layer.get('translucent')),
                        'translucent_cull':bool(layer.get('translucent_cull'))})
                    scrolling = _scrolling_settings(layer.get('scrolling'))
                    if scrolling:
                        resolved_layers[-1]['scrolling'] = scrolling
            return ModelReference(geometry, texture_path, poser_path, sources, tuple(resolved_layers))
        return None

    def gltf(self, reference: ModelReference) -> bytes:
        return render_model(self.resources, reference)


def _rotation(value):
    x, y, z = (math.radians(float(v)) / 2 for v in value)
    cx, cy, cz = math.cos(x), math.cos(y), math.cos(z)
    sx, sy, sz = math.sin(x), math.sin(y), math.sin(z)
    return [sx * cy * cz - cx * sy * sz, cx * sy * cz + sx * cy * sz,
            cx * cy * sz - sx * sy * cz, cx * cy * cz + sx * sy * sz]


def _model_rotation(value):
    # Cobblemon loads raw GEO angles directly into Minecraft ModelPart (ZYX).
    # Java model coordinates become glTF via a 180-degree turn around Z:
    # (x, y, z) -> (-x, -y, z). Conjugating rotations changes X/Y, not X/Z.
    return _rotation([-value[0], -value[1], value[2]])


def _rotate(point, pivot, angles):
    x, y, z = [point[i] - pivot[i] for i in range(3)]
    for axis, angle in enumerate(angles):
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        if axis == 0:
            y, z = y * c - z * s, y * s + z * c
        elif axis == 1:
            x, z = x * c + z * s, -x * s + z * c
        else:
            x, y = x * c - y * s, x * s + y * c
    return [x + pivot[0], y + pivot[1], z + pivot[2]]


def convert_geometry(geometry, texture: bytes, *, animations=None, poser=None, layers=()) -> bytes:
    """Build an animated glTF with resolved texture layers and per-face UVs."""
    binary = bytearray()
    document = {
        "asset": {"version": "2.0", "generator": "Cobblemon Addon Dex"},
        "scene": 0, "scenes": [{"nodes": []}], "nodes": [], "meshes": [],
        "accessors": [], "bufferViews": [],
        "images": [{"uri": "data:image/png;base64," + base64.b64encode(texture).decode()}],
        "samplers": [{"magFilter": 9728, "minFilter": 9728}],
        "textures": [{"source": 0, "sampler": 0}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0},
                       "metallicFactor": 0, "roughnessFactor": 1},
                       "alphaMode": "MASK", "alphaCutoff": .1, "doubleSided": True}],
    }
    def accessor(values, count, kind, component=5126, bounds=False):
        while len(binary) % 4:
            binary.append(0)
        offset = len(binary)
        code = 'f' if component == 5126 else 'I'
        binary.extend(struct.pack('<' + code * len(values), *values))
        view = len(document['bufferViews'])
        document['bufferViews'].append({"buffer": 0, "byteOffset": offset, "byteLength": len(binary) - offset})
        result = {"bufferView": view, "componentType": component, "count": count, "type": kind}
        if bounds:
            dimensions = {'SCALAR': 1, 'VEC3': 3, 'VEC4': 4}[kind]
            result.update(min=[min(values[i::dimensions]) for i in range(dimensions)], max=[max(values[i::dimensions]) for i in range(dimensions)])
        document['accessors'].append(result)
        return len(document['accessors']) - 1

    bones = geometry.get('bones', [])
    rotations = [bone.get('rotation', [0,0,0]) if bone.get('parent') else [0,0,0] for bone in bones]
    animated_layers = []
    layer_materials = []
    for layer in layers:
        materials = []
        frame_nodes = [[] for _ in layer['images']]
        translucent = layer.get('translucent', False)
        # Cobblemon's emissive pass uses CULL even when it blends the layer.
        # The standard non-emissive translucent pass can draw both sides.
        double_sided = bool(translucent and not layer.get('emissive') and not layer.get('translucent_cull'))
        scrolling = _scrolling_settings(layer.get('scrolling'))
        sampler = 0
        if scrolling:
            sampler = len(document['samplers'])
            document['samplers'].append({'magFilter': 9728, 'minFilter': 9728,
                                         'wrapS': 10497, 'wrapT': 10497})
        for frame_number, frame in enumerate(layer['images']):
            image_index = len(document['images'])
            document['images'].append({'uri':'data:image/png;base64,' + base64.b64encode(frame).decode()})
            texture_index = len(document['textures'])
            document['textures'].append({'source':image_index,'sampler':sampler})
            material = {'name':layer['name'], 'pbrMetallicRoughness':{
                'baseColorTexture':{'index':texture_index},'metallicFactor':0,'roughnessFactor':1},
                'alphaMode':'BLEND' if translucent else 'MASK', 'alphaCutoff':.1,
                'doubleSided':double_sided}
            if translucent and not double_sided:
                # The viewer restores depth writes for Cobblemon's culled blend
                # pass and discards clear texels before they can write depth.
                material['extras'] = {'cobblemonBlendDepthCutoff': .1}
            if layer.get('interpolation') and len(frame_nodes) > 1:
                material.setdefault('extras', {})['cobblemonTextureAnimation'] = {
                    'group': len(layer_materials), 'frame': frame_number, 'count': len(frame_nodes),
                    'fps': layer['fps'], 'loop': layer.get('loop', True)}
            if scrolling:
                material.setdefault('extras', {})['cobblemonTextureScroll'] = scrolling
            tint = layer.get('tint',[1,1,1,1])
            if isinstance(tint,list) and len(tint)==4:
                material['pbrMetallicRoughness']['baseColorFactor'] = tint
            if layer.get('emissive'):
                material['emissiveTexture'] = {'index':texture_index}
                material['emissiveFactor'] = [1,1,1]
                material['extensions'] = {'KHR_materials_unlit':{}}
                document['extensionsUsed'] = ['KHR_materials_unlit']
            materials.append(len(document['materials']))
            document['materials'].append(material)
        layer_materials.append((materials, frame_nodes))
        if len(frame_nodes) > 1 or scrolling:
            animated_layers.append({'frames':frame_nodes,'fps':layer['fps'],'loop':layer.get('loop',True)})
    bone_index = {bone['name']: i for i, bone in enumerate(bones)}
    width = geometry.get('description', {}).get('texture_width', 64)
    height = geometry.get('description', {}).get('texture_height', 64)
    # Bone node indexes stay fixed; overlay nodes are added afterward.
    overlay_nodes = []
    for bone_number, bone in enumerate(bones):
        pivot = bone.get('pivot', [0, 0, 0])
        parent_index = bone_index.get(bone.get('parent'))
        parent_pivot = bones[parent_index].get('pivot', [0, 0, 0]) if parent_index is not None else [0, 0, 0]
        rotation = rotations[bone_number]
        translation = [-(pivot[0] - parent_pivot[0]) / 16,
                       (pivot[1] - parent_pivot[1]) / 16, (pivot[2] - parent_pivot[2]) / 16]
        # The root PartPose is identity in Cobblemon, even for a nonzero GEO pivot.
        node = {"name": bone['name'], "translation": translation if parent_index is not None else [0,0,0],
                "rotation": _model_rotation(rotation)}
        document['nodes'].append(node)
        positions, normals, uvs, indices = [], [], [], []
        for cube in bone.get('cubes', []):
            origin = cube.get('origin', [0, 0, 0])
            dx, dy, dz = cube.get('size', [0, 0, 0])
            inflate = cube.get('inflate', 0)
            x0, y0, z0 = [v - inflate for v in origin]
            x1, y1, z1 = [origin[i] + (dx, dy, dz)[i] + inflate for i in range(3)]
            faces = {
                'north': [(x1,y0,z0),(x0,y0,z0),(x0,y1,z0),(x1,y1,z0)],
                'south': [(x0,y0,z1),(x1,y0,z1),(x1,y1,z1),(x0,y1,z1)],
                'west': [(x0,y0,z0),(x0,y0,z1),(x0,y1,z1),(x0,y1,z0)],
                'east': [(x1,y0,z1),(x1,y0,z0),(x1,y1,z0),(x1,y1,z1)],
                'up': [(x0,y1,z1),(x1,y1,z1),(x1,y1,z0),(x0,y1,z0)],
                'down': [(x0,y0,z0),(x1,y0,z0),(x1,y0,z1),(x0,y0,z1)],
            }
            uv = cube.get('uv', [0, 0])
            if isinstance(uv, list):
                u, v = uv
                rects = {'west': (u,v+dz,dz,dy), 'north': (u+dz,v+dz,dx,dy),
                         'east': (u+dz+dx,v+dz,dz,dy), 'south': (u+2*dz+dx,v+dz,dx,dy),
                         # Java ModelPart's top/bottom have different corner
                         # orders to its sides. Signed rectangles preserve those
                         # orders, including two-sided, zero-height frill cubes.
                         'up': (u+dz+dx,v+dz,-dx,-dz), 'down': (u+dz+2*dx,v,-dx,dz)}
                if cube.get('mirror', False):
                    rects['west'], rects['east'] = rects['east'], rects['west']
            else:
                rects = {face: (*entry.get('uv',[0,0]), *entry.get('uv_size',[dx,dy]))
                         for face, entry in uv.items() if isinstance(entry, dict)}
            for face, corners in faces.items():
                if face not in rects:
                    continue
                cube_pivot = cube.get('pivot', pivot)
                if cube.get('rotation') is not None:
                    rx,ry,rz = cube['rotation']
                    # GEO points invert Y on the way into ModelPart. Bake the
                    # cube's Java rotation into its owner's local coordinates.
                    transformed = [_rotate(point,cube_pivot,[-rx,ry,-rz]) for point in corners]
                    local_pivot = pivot
                else:
                    transformed = corners
                    local_pivot = cube_pivot
                points = [[-(p[0]-local_pivot[0])/16, (p[1]-local_pivot[1])/16,
                           (p[2]-local_pivot[2])/16] for p in transformed]
                a = [points[1][i] - points[0][i] for i in range(3)]
                b = [points[2][i] - points[0][i] for i in range(3)]
                normal = [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]]
                magnitude = math.sqrt(sum(v*v for v in normal)) or 1
                normal = [v/magnitude for v in normal]
                # X changes handedness between Bedrock and glTF.
                normal = [-v for v in normal]
                start = len(positions)//3
                positions.extend(v for point in points for v in point)
                normals.extend(normal*4)
                u,v,w,h = rects[face]
                uv_corners = [(u+w,v+h),(u,v+h),(u,v),(u+w,v)]
                if cube.get('mirror', False):
                    uv_corners = [(2*u+w-s,t) for s,t in uv_corners]
                uvs.extend(value for s,t in uv_corners for value in (s/width,t/height))
                indices.extend(start+i for i in (0,2,1,0,3,2))
        if positions:
            primitive = {"attributes": {"POSITION": accessor(positions,len(positions)//3,'VEC3',bounds=True),
                         "NORMAL": accessor(normals,len(normals)//3,'VEC3'),
                         "TEXCOORD_0": accessor(uvs,len(uvs)//2,'VEC2')},
                         "indices": accessor(indices,len(indices),'SCALAR',5125), "material": 0}
            node['mesh'] = len(document['meshes'])
            document['meshes'].append({"primitives": [primitive]})
            if layer_materials:
                displaced = [value + normals[index]*.00015 for index,value in enumerate(positions)]
                layer_position = accessor(displaced, len(displaced)//3, 'VEC3', bounds=True)
                for material_ids, frame_nodes in layer_materials:
                    for frame_number, material_id in enumerate(material_ids):
                        layer_primitive = {**primitive, 'attributes':{**primitive['attributes'],'POSITION':layer_position},'material':material_id}
                        mesh_id = len(document['meshes'])
                        document['meshes'].append({'primitives':[layer_primitive]})
                        overlay_nodes.append((bone_number, {'name':f"{bone['name']}:layer:{material_id}",
                            'mesh':mesh_id,'scale':[1,1,1] if frame_number == 0 else [0,0,0]},frame_nodes[frame_number]))
    for index, bone in enumerate(bones):
        parent = bone_index.get(bone.get('parent'))
        if parent is None:
            document['scenes'][0]['nodes'].append(index)
        else:
            document['nodes'][parent].setdefault('children', []).append(index)
    for parent, node, frame_nodes in overlay_nodes:
        index = len(document['nodes'])
        document['nodes'].append(node)
        document['nodes'][parent].setdefault('children', []).append(index)
        frame_nodes.append(index)
    append_animations(document, accessor, bones, rotations, animations or {}, poser or {}, _model_rotation, animated_layers)
    document['buffers'] = [{"byteLength": len(binary), "uri": "data:application/octet-stream;base64," + base64.b64encode(binary).decode()}]
    return json.dumps(document, separators=(',', ':')).encode()
