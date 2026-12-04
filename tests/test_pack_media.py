import base64
import io
import json
import unittest

from PIL import Image

from pack_media import PackMedia, convert_geometry
from test_bedrock_animation import accessor_values


class PackMediaTests(unittest.TestCase):
    def setUp(self):
        self.geometry = {'description': {'texture_width': 16, 'texture_height': 16}, 'bones': [
            {'name': 'root', 'pivot': [0, 0, 0]},
            {'name': 'body', 'parent': 'root', 'pivot': [0, 8, 0],
             'cubes': [{'origin': [-4, 0, -4], 'size': [8, 16, 8], 'uv': [0, 0]}]}]}
        image = io.BytesIO()
        Image.new('RGBA', (16, 16), 'green').save(image, format='PNG')
        self.texture = image.getvalue()

    def test_cube_conversion_has_valid_geometry_buffers_and_bone_hierarchy(self):
        gltf = json.loads(convert_geometry(self.geometry, self.texture))
        self.assertEqual(gltf['nodes'][0]['children'], [1])
        self.assertEqual(gltf['nodes'][1]['translation'], [0, .5, 0])
        buffer = gltf['buffers'][0]
        raw = base64.b64decode(buffer['uri'].split(',', 1)[1])
        self.assertEqual(buffer['byteLength'], len(raw))
        for view in gltf['bufferViews']:
            self.assertEqual(view['byteOffset'] % 4, 0)
            self.assertLessEqual(view['byteOffset'] + view['byteLength'], len(raw))
        positions = gltf['accessors'][0]
        self.assertEqual(positions['count'], 24)
        self.assertEqual(positions['min'], [-.25, -.5, -.25])
        self.assertEqual(positions['max'], [.25, .5, .25])
        self.assertEqual(gltf['accessors'][-1]['count'], 36)
        self.assertEqual(base64.b64decode(gltf['images'][0]['uri'].split(',', 1)[1]), self.texture)

    def test_resolver_form_texture_inherits_base_model(self):
        resources = {
            'assets/cobblemon/bedrock/pokemon/models/bulbasaur.geo.json': json.dumps({'minecraft:geometry': [self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/bulbasaur.json': json.dumps({
                'species': 'cobblemon:bulbasaur', 'variations': [
                    {'aspects': [], 'model': 'cobblemon:bulbasaur.geo', 'texture': 'cobblemon:textures/base.png'},
                    {'aspects': ['ocean'], 'texture': 'cobblemon:textures/ocean.png'}]}).encode(),
            'assets/cobblemon/textures/base.png': self.texture,
            'assets/cobblemon/textures/ocean.png': self.texture,
        }
        media = PackMedia(resources)
        base = media.resolve({'species_id': 'bulbasaur', 'form_name': 'Base'})
        form = media.resolve({'species_id': 'bulbasaur', 'form_name': 'Ocean',
                              'raw_form_payloads_json': '[{"aspects":["ocean"]}]'})
        self.assertEqual(base.geometry, form.geometry)
        self.assertEqual(form.texture, 'assets/cobblemon/textures/ocean.png')
        self.assertEqual(media.affected_species({'assets/cobblemon/textures/ocean.png'}), {'bulbasaur'})
        self.assertEqual(media.affected_species({'assets/cobblemon/bedrock/pokemon/models/bulbasaur.geo.json'}), {'bulbasaur'})
        self.assertEqual(media.affected_species({'assets/cobblemon/textures/unrelated.png'}), set())
        self.assertEqual(json.loads(media.gltf(form))['asset']['version'], '2.0')

    def test_missing_texture_returns_no_preview(self):
        self.assertIsNone(PackMedia({}).resolve({'species_id': 'missing'}))

    def test_shiny_resolver_keeps_form_aspects_and_inherits_geometry_and_layers(self):
        resources = {
            'assets/cobblemon/bedrock/pokemon/models/test.geo.json':
                json.dumps({'minecraft:geometry': [self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/test.json': json.dumps({
                'species': 'cobblemon:test', 'variations': [
                    {'aspects': [], 'model': 'cobblemon:test.geo', 'texture': 'cobblemon:textures/base.png',
                     'layers': [{'name': 'glow', 'texture': 'cobblemon:textures/glow.png', 'emissive': True}]},
                    {'aspects': ['shiny'], 'texture': 'cobblemon:textures/base_shiny.png'},
                    {'aspects': ['ocean'], 'texture': 'cobblemon:textures/ocean.png'},
                    {'aspects': ['ocean', 'shiny'], 'texture': 'cobblemon:textures/ocean_shiny.png',
                     'layers': [{'name': 'glow', 'texture': 'cobblemon:textures/shiny_glow.png', 'emissive': True}]},
                ]}).encode(),
        }
        for name in ('base', 'base_shiny', 'ocean', 'ocean_shiny', 'glow', 'shiny_glow'):
            resources[f'assets/cobblemon/textures/{name}.png'] = self.texture
        media = PackMedia(resources)
        row = {'species_id': 'test', 'form_name': 'Ocean',
               'raw_form_payloads_json': '[{"aspects":["ocean"]}]'}
        normal = media.resolve(row)
        shiny = media.resolve(row, shiny=True)
        self.assertEqual(normal.texture, 'assets/cobblemon/textures/ocean.png')
        self.assertEqual(shiny.texture, 'assets/cobblemon/textures/ocean_shiny.png')
        self.assertEqual(normal.geometry, shiny.geometry)
        self.assertEqual(shiny.layers[0]['frames'], ['assets/cobblemon/textures/shiny_glow.png'])
        self.assertTrue(shiny.layers[0]['emissive'])
        self.assertEqual(media.resolve(row), normal)
        self.assertEqual(media.resolve({'species_id': 'test'}, shiny=True).texture,
                         'assets/cobblemon/textures/base_shiny.png')

    def test_shiny_can_match_a_resolver_condition_instead_of_an_aspect_list(self):
        resources = {
            'assets/cobblemon/bedrock/pokemon/models/test.geo.json':
                json.dumps({'minecraft:geometry': [self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/test.json': json.dumps({
                'species': 'cobblemon:test', 'variations': [
                    {'aspects': [], 'model': 'cobblemon:test.geo', 'texture': 'cobblemon:textures/base.png'},
                    {'condition': "q.has_aspect('shiny')", 'texture': 'cobblemon:textures/shiny.png'},
                ]}).encode(),
            'assets/cobblemon/textures/base.png': self.texture,
            'assets/cobblemon/textures/shiny.png': self.texture,
        }
        media = PackMedia(resources)
        self.assertEqual(media.resolve({'species_id': 'test'}, shiny=True).texture,
                         'assets/cobblemon/textures/shiny.png')
        self.assertEqual(media.resolve({'species_id': 'test'}).texture,
                         'assets/cobblemon/textures/base.png')

    def exported_vertices(self, cube):
        geometry = {'description': {'texture_width': 64, 'texture_height': 64},
                    'bones': [{'name': 'root', 'cubes': [cube]}]}
        document = json.loads(convert_geometry(geometry, self.texture))
        attributes = document['meshes'][0]['primitives'][0]['attributes']
        positions = accessor_values(document, attributes['POSITION'])
        normals = accessor_values(document, attributes['NORMAL'])
        uvs = accessor_values(document, attributes['TEXCOORD_0'])
        # Convert back to GEO model coordinates and texture pixels for comparison.
        return [((-p[0]*16, p[1]*16, p[2]*16), tuple(n), (uv[0]*64, uv[1]*64))
                for p, n, uv in zip(positions, normals, uvs)]

    def test_box_top_and_bottom_uvs_match_native_modelpart_corners(self):
        vertices = self.exported_vertices({'origin': [0, 0, 0], 'size': [3, 4, 2], 'uv': [7, 11]})
        # CubeListBuilder -> ModelPart.Cube: upper face is Java DOWN because
        # Cobblemon inverts Y. Its UV order differs from the Java UP lower face.
        expected = {
            (0, 4, 2): (9, 11), (3, 4, 2): (12, 11),
            (3, 4, 0): (12, 13), (0, 4, 0): (9, 13),
            (0, 0, 0): (12, 13), (3, 0, 0): (15, 13),
            (3, 0, 2): (15, 11), (0, 0, 2): (12, 11),
        }
        for position, normal, uv in vertices:
            if abs(normal[1]) == 1:
                with self.subTest(position=position):
                    self.assertEqual(uv, expected[position])

    def test_flat_frill_keeps_distinct_front_and_back_texture_regions(self):
        vertices = self.exported_vertices({'origin': [0, 0, 0], 'size': [15, 0, 15], 'uv': [-15, 30]})
        # The two sides occupy the same plane but use separate triangle masks.
        expected = {
            1: {(0, 0, 15): (0, 30), (15, 0, 15): (15, 30),
                (15, 0, 0): (15, 45), (0, 0, 0): (0, 45)},
            -1: {(0, 0, 0): (15, 45), (15, 0, 0): (30, 45),
                 (15, 0, 15): (30, 30), (0, 0, 15): (15, 30)},
        }
        for position, normal, uv in vertices:
            if normal[1] in expected:
                with self.subTest(position=position, side=normal[1]):
                    self.assertEqual(uv, expected[normal[1]][position])

    def test_mirrored_box_reflects_all_faces_including_east_and_west(self):
        cube = {'origin': [0, 0, 0], 'size': [3, 4, 2], 'uv': [7, 11]}
        original = self.exported_vertices(cube)
        mirrored = self.exported_vertices({**cube, 'mirror': True})
        expected = {((3-p[0], p[1], p[2]), (-n[0], n[1], n[2])): uv
                    for p, n, uv in original}
        for position, normal, uv in mirrored:
            with self.subTest(position=position, normal=normal):
                self.assertEqual(uv, expected[position, normal])

    def test_form_unnamed_layer_replaces_default_and_keeps_named_glow(self):
        resources = {
            'assets/cobblemon/bedrock/pokemon/models/test.geo.json':
                json.dumps({'minecraft:geometry': [self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/test.json': json.dumps({
                'species': 'cobblemon:test', 'variations': [
                    {'aspects': [], 'model': 'cobblemon:test.geo', 'texture': 'cobblemon:textures/base.png',
                     'layers': [{'texture': 'cobblemon:textures/red.png'},
                                {'name': 'glow', 'texture': 'cobblemon:textures/glow.png', 'emissive': True}]},
                    {'aspects': ['blue'], 'layers': [{'texture': 'cobblemon:textures/blue.png'}]},
                    {'aspects': ['hidden'], 'layers': [{'enabled': False}]},
                ]}).encode(),
        }
        for name in ('base', 'red', 'blue', 'glow'):
            resources[f'assets/cobblemon/textures/{name}.png'] = self.texture
        media = PackMedia(resources)
        blue = media.resolve({'species_id': 'test', 'form_name': 'Blue'})
        self.assertEqual([layer['frames'] for layer in blue.layers],
                         [['assets/cobblemon/textures/blue.png'], ['assets/cobblemon/textures/glow.png']])
        hidden = media.resolve({'species_id': 'test', 'form_name': 'Hidden'})
        self.assertEqual([layer['name'] for layer in hidden.layers], ['glow'])

    def test_empty_layer_list_does_not_erase_inherited_layers_and_disabled_layer_is_removed(self):
        resources={
            'assets/cobblemon/bedrock/pokemon/models/test.geo.json':json.dumps({'minecraft:geometry':[self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/test.json':json.dumps({
                'species':'cobblemon:test','variations':[
                    {'aspects':[],'model':'cobblemon:test.geo','texture':'cobblemon:textures/base.png',
                     'layers':[{'name':'glow','texture':'cobblemon:textures/glow.png'}]},
                    {'aspects':['kept'],'layers':[]},
                    {'aspects':['hidden'],'layers':[{'name':'glow','enabled':False}]},
                    {'aspects':[],'condition':'false','texture':'cobblemon:textures/invalid.png'}]}).encode(),
            'assets/cobblemon/textures/base.png':self.texture,
            'assets/cobblemon/textures/glow.png':self.texture,
        }
        media=PackMedia(resources)
        kept=media.resolve({'species_id':'test','form_name':'Kept','raw_form_payloads_json':'[{"aspects":["kept"]}]'})
        hidden=media.resolve({'species_id':'test','form_name':'Hidden','raw_form_payloads_json':'[{"aspects":["hidden"]}]'})
        self.assertEqual(len(kept.layers),1)
        self.assertEqual(hidden.layers,())

    def test_layers_follow_resolver_aspects_and_replace_same_named_layer(self):
        resources={
            'assets/cobblemon/bedrock/pokemon/models/test.geo.json':json.dumps({'minecraft:geometry':[self.geometry]}).encode(),
            'assets/cobblemon/bedrock/pokemon/resolvers/test.json':json.dumps({
                'species':'cobblemon:test','variations':[
                    {'aspects':[],'model':'cobblemon:test.geo','poser':'cobblemon:test','texture':'cobblemon:textures/base.png',
                     'layers':[{'name':'flame','texture':{'frames':['cobblemon:textures/flame1.png','cobblemon:textures/flame2.png'],'fps':10},'emissive':True,'translucent':True}]},
                    {'aspects':['shiny'],'layers':[{'name':'flame','texture':'cobblemon:textures/shiny.png'}]}]}).encode(),
            'assets/cobblemon/bedrock/pokemon/posers/test.json':b'{"poses":{"standing":{"animations":["q.bedrock(\'test\',\'ground_idle\')"]}}}',
            'assets/cobblemon/bedrock/pokemon/animations/test.animation.json':b'{"animations":{"animation.test.ground_idle":{"bones":{"body":{"rotation":[0,"math.sin(q.anim_time*180)*10",0]}}}}}',
        }
        for name in ['base','flame1','flame2','shiny']:
            resources[f'assets/cobblemon/textures/{name}.png']=self.texture
        media=PackMedia(resources)
        base=media.resolve({'species_id':'test','form_name':'Base'})
        shiny=media.resolve({'species_id':'test','form_name':'Shiny','raw_form_payloads_json':'[{"aspects":["shiny"]}]'})
        self.assertEqual(len(base.layers[0]['frames']),2)
        self.assertTrue(base.layers[0]['emissive'])
        self.assertEqual(shiny.layers[0]['frames'],['assets/cobblemon/textures/shiny.png'])
        self.assertEqual(len(base.animation_files),1)
        gltf=json.loads(media.gltf(base))
        self.assertEqual(len(gltf['images']),3)
        self.assertEqual(gltf['materials'][1]['alphaMode'],'BLEND')
        self.assertFalse(gltf['materials'][1]['doubleSided'])
        self.assertFalse(gltf['materials'][2]['doubleSided'])
        self.assertEqual(gltf['materials'][1]['extras']['cobblemonBlendDepthCutoff'], .1)
        self.assertEqual(gltf['materials'][2]['extras']['cobblemonBlendDepthCutoff'], .1)
        self.assertIn('KHR_materials_unlit',gltf['materials'][1]['extensions'])
        clip=gltf['animations'][0]
        self.assertTrue(any(s['interpolation']=='STEP' for s in clip['samplers']))
        self.assertTrue(any(c['target']['path']=='rotation' for c in clip['channels']))
        self.assertEqual(media.affected_species({'assets/cobblemon/textures/flame2.png'}),{'test'})
        self.assertEqual(media.affected_species({base.poser}),{'test'})
        self.assertEqual(media.affected_species({base.animation_files[0]}),{'test'})

    def test_non_emissive_translucent_layers_follow_explicit_culling(self):
        mist = {'name': 'mist', 'images': [self.texture], 'translucent': True}
        layers = [mist, {**mist, 'name': 'shell', 'translucent_cull': True}]
        gltf = json.loads(convert_geometry(self.geometry, self.texture, layers=layers))
        materials = gltf['materials'][1:]
        self.assertEqual([material['alphaMode'] for material in materials], ['BLEND', 'BLEND'])
        self.assertEqual([material['doubleSided'] for material in materials], [True, False])
        self.assertNotIn('extras', materials[0])
        self.assertEqual(materials[1]['extras']['cobblemonBlendDepthCutoff'], .1)


if __name__ == '__main__':
    unittest.main()
