import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from item_assets import ItemAssets, VanillaAssets, enrich_item_icons, minecraft_version, render_item


class ItemAssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.root = self.project / 'source/minecraft-assets/data/1.21.1'
        (self.root / 'items').mkdir(parents=True)
        (self.root / 'blocks').mkdir()
        (self.root / 'items_textures.json').write_text(json.dumps([
            {'name':'diamond','model':'diamond','texture':'minecraft:item/diamond'},
            {'name':'stone','model':'stone','texture':'minecraft:block/stone'}]))
        (self.root / 'blocks_models.json').write_text(json.dumps({'stone':{
            'textures':{'all':'minecraft:block/stone'},
            'elements':[{'from':[0,0,0],'to':[16,16,16],
                         'faces':{face:{'texture':'#all'} for face in ('up','down','north','south','east','west')}}]}}))
        self.blue = self.png('blue')
        self.red = self.png('red')
        (self.root / 'items/diamond.png').write_bytes(self.blue)
        (self.root / 'blocks/stone.png').write_bytes(self.blue)
        self.vanilla = VanillaAssets(self.project)

    @staticmethod
    def png(color):
        output = io.BytesIO()
        Image.new('RGBA',(16,16),color).save(output,format='PNG')
        return output.getvalue()

    def test_vanilla_item_uses_local_prismarine_texture(self):
        output = self.project / 'diamond.png'
        self.assertTrue(render_item({},self.vanilla,{'item_id':'minecraft:diamond'},output))
        self.assertEqual(output.read_bytes(),self.blue)

    def test_pack_texture_override_wins_and_disabling_restores_vanilla(self):
        output = self.project / 'diamond.png'
        resources = {'assets/minecraft/textures/item/diamond.png':self.red}
        self.assertTrue(render_item(resources,self.vanilla,{'item_id':'minecraft:diamond'},output))
        self.assertEqual(output.read_bytes(),self.red)
        render_item({},self.vanilla,{'item_id':'minecraft:diamond'},output)
        self.assertEqual(output.read_bytes(),self.blue)

    def test_block_item_renders_from_prismarine_model_and_texture(self):
        output = self.project / 'stone.png'
        self.assertTrue(render_item({},self.vanilla,{'item_id':'minecraft:stone'},output))
        with Image.open(output) as image:
            self.assertEqual(image.size,(96,96))
            self.assertIsNotNone(image.getbbox())

    def test_mod_item_can_inherit_vanilla_model(self):
        resources = {'assets/example/models/item/gem.json':json.dumps({'parent':'minecraft:item/diamond'}).encode()}
        output = self.project / 'gem.png'
        self.assertTrue(render_item(resources,self.vanilla,{'item_id':'example:gem'},output))
        self.assertEqual(output.read_bytes(),self.blue)

    def test_icons_are_attached_to_drops_interactions_cosmetics_and_evolution_items(self):
        item = {'item_id':'minecraft:diamond'}
        row = {
            'drops_json':json.dumps([item]), 'item_cosmetics_json':json.dumps([item]),
            'interactions_json':json.dumps([{'inputs':[item],'outputs':[{'kind':'item',**item}]}]),
            'evolutions_json':json.dumps([{'requirements':[{'__item_requiredContext':item}]}])}
        specs = enrich_item_icons([row],{},self.vanilla,'test-key')
        self.assertEqual(len(specs),1)
        for field,value in row.items():
            self.assertIn('/item-icons/test-key/',value,field)
        self.assertNotIn('/item-icons/',json.dumps(enrich_item_icons([{'drops_json':'[{"item_id":"missing:unknown"}]'}],{},self.vanilla,'none')))

    def test_version_matches_cobblemon_source_and_texture_path_stays_inside_assets(self):
        properties = self.project / 'source/cobblemon/gradle.properties'
        properties.parent.mkdir(parents=True)
        properties.write_text('mc_version = 1.21.4\n')
        self.assertEqual(minecraft_version(self.project),'1.21.4')
        self.assertIsNone(self.vanilla.texture('assets/minecraft/textures/item/../../../../outside.png'))
        self.assertIsNone(ItemAssets({},self.vanilla).read_json('assets/example/models/item/missing.json'))


if __name__=='__main__':
    unittest.main()
