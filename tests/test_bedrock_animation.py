import base64
import json
import struct
import unittest

from bedrock_animation import _length, animation_clips, sample_track, scalar
from pack_media import convert_geometry


def accessor_values(document, index):
    accessor = document['accessors'][index]
    view = document['bufferViews'][accessor['bufferView']]
    data = base64.b64decode(document['buffers'][view['buffer']]['uri'].split(',',1)[1])
    width = {'SCALAR':1,'VEC2':2,'VEC3':3,'VEC4':4}[accessor['type']]
    values = struct.unpack_from('<'+'f'*(width*accessor['count']),data,view.get('byteOffset',0)+accessor.get('byteOffset',0))
    return [list(values[i:i+width]) for i in range(0,len(values),width)]


class AnimationTests(unittest.TestCase):
    def test_degree_math_and_stationary_query_context(self):
        self.assertAlmostEqual(scalar('Math.sin(query.anim_time*90)',1),1)
        self.assertAlmostEqual(scalar('math.clamp(math.cos(q.anim_time*180),0,1)',1),0)
        self.assertEqual(scalar('q.is_battling ? 20 : 5',0,battle=True),20)
        self.assertEqual(scalar('2 + q.r.velocity_y(4)',1),2)
        self.assertEqual(scalar('__import__("os").getcwd()',0),0)

    def test_interpolation_including_catmull_and_pre_post(self):
        self.assertEqual(sample_track({'0':[0,0,0],'1':[10,0,0]},.5),[5,0,0])
        frames={'0':[0,0,0],'1':{'post':[0,0,0],'lerp_mode':'catmullrom'},'2':[10,0,0],'3':[0,0,0]}
        self.assertAlmostEqual(sample_track(frames,1.5)[0],5.625)
        self.assertEqual(sample_track({'0':[0,0,0],'1':{'pre':[2,0,0],'post':[9,0,0]}},1),[9,0,0])

    def test_expression_only_loops_use_motion_period(self):
        animation={'bones':{'body':{'rotation':['math.sin(q.anim_time*90)*3',0,0]}}}
        self.assertEqual(_length(animation),4)

    def test_poser_procedural_wing_flap_is_composed_with_idle(self):
        animations={'animation.test.air_idle':{'bones':{'body':{'position':[0,1,0]}}}}
        poser={'poses':{'flying':{'poseTypes':['HOVER'],'animations':[
            "q.bedrock('test','air_idle')","q.sine_wing_flap(1,1,0.5,'z','left','right')"]}}}
        clip=animation_clips(animations,poser)[0]
        self.assertEqual(len(clip['components']),2)
        flap=clip['components'][1][1]['bones']
        left=scalar(flap['left']['rotation'][2],.25)
        right=scalar(flap['right']['rotation'][2],.25)
        self.assertAlmostEqual(left,-right)
        self.assertGreater(left,80)

    def test_poser_idle_contains_additive_overlay_and_priority(self):
        animations={
            'animation.test.ground_idle':{'bones':{'body':{'rotation':[1,0,0]}}},
            'animation.test.air_idle':{'bones':{'body':{'rotation':[2,0,0]}}},
            'animation.test.battle_idle':{'bones':{'body':{'rotation':[3,0,0]}}},
            'animation.test.flame_overlay':{'bones':{'head':{'position':[0,1,0]}}},
            'animation.test.blink':{'bones':{}}}
        poser={'poses':{'battle':{'isBattle':True,'animations':[
            "q.bedrock('test','battle_idle')","q.bedrock('test','flame_overlay')"]}}}
        clips=animation_clips(animations,poser)
        self.assertEqual([c['name'] for c in clips],['animation.test.battle_idle','animation.test.air_idle','animation.test.ground_idle'])
        self.assertEqual(len(clips[0]['components']),2)

    def test_gltf_channels_bake_motion_and_poser_transform(self):
        geometry={'description':{},'bones':[{'name':'body','pivot':[0,0,0]}]}
        animations={'animation.test.ground_idle':{'animation_length':1,'loop':True,
                     'bones':{'body':{'rotation':[0,'math.sin(q.anim_time*360)*20',0]}}}}
        poser={'poses':{'standing':{'animations':["q.bedrock('test','ground_idle')"],
                 'transformedParts':[{'part':'body','position':[0,4,0]}]}}}
        document=json.loads(convert_geometry(geometry,b'png',animations=animations,poser=poser))
        clip=document['animations'][0]
        rotations=next(c for c in clip['channels'] if c['target']['path']=='rotation')
        values=accessor_values(document,clip['samplers'][rotations['sampler']]['output'])
        self.assertTrue(any(abs(v[1])>.05 for v in values))
        self.assertTrue(all(abs(sum(x*x for x in q)-1)<1e-5 for q in values))
        translation=next(c for c in clip['channels'] if c['target']['path']=='translation')
        values=accessor_values(document,clip['samplers'][translation['sampler']]['output'])
        self.assertEqual(values,[[0,-.25,0],[0,-.25,0]])
        times=accessor_values(document,clip['samplers'][rotations['sampler']]['input'])
        self.assertEqual(times[-1],[1])


if __name__=='__main__':
    unittest.main()
