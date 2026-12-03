"""Compare exports with Cobblemon's Java ModelPart transform convention."""
import json
import math
import unittest
from pathlib import Path

from bedrock_animation import sample_track
from pack_media import convert_geometry
from test_bedrock_animation import accessor_values


def java_rotate(point, angles):
    x,y,z=point
    # ModelPart applies rotationZYX: the vector passes through X, then Y, then Z.
    for axis, angle in enumerate(angles):
        s,c=math.sin(math.radians(angle)),math.cos(math.radians(angle))
        if axis==0:
            y,z=c*y-s*z,s*y+c*z
        elif axis==1:
            x,z=c*x+s*z,-s*x+c*z
        else:
            x,y=c*x-s*y,s*x+c*y
    return [x,y,z]


def quaternion_rotate(point,q):
    x,y,z,w=q
    a,b,c=point
    tx,ty,tz=2*(y*c-z*b),2*(z*a-x*c),2*(x*b-y*a)
    return [a+w*tx+y*tz-z*ty,b+w*ty+z*tx-x*tz,c+w*tz+x*ty-y*tx]


def pose_channels(document):
    if not document.get('animations'):
        return {}
    clip=document['animations'][0]
    return {(channel['target']['node'],channel['target']['path']):
            accessor_values(document,clip['samplers'][channel['sampler']]['output'])[0]
            for channel in clip['channels']}


class TransformTests(unittest.TestCase):
    def assertVector(self,actual,expected):
        for a,e in zip(actual,expected):
            self.assertAlmostEqual(a,e,places=5)

    def test_arm_rotation_moves_geometry_down_toward_the_body(self):
        geometry={'bones':[{'name':'root','pivot':[0,0,0]},
            {'name':'arm','parent':'root','pivot':[0,4,0],
             'cubes':[{'origin':[0,3.5,-.5],'size':[4,1,1],'uv':[0,0]}]}]}
        animations={'animation.test.ground_idle':{'bones':{'arm':{'rotation':[0,0,90]}}}}
        d=json.loads(convert_geometry(geometry,b'png',animations=animations))
        channel=pose_channels(d)[1,'rotation']
        mesh=d['meshes'][d['nodes'][1]['mesh']]
        points=accessor_values(d,mesh['primitives'][0]['attributes']['POSITION'])
        center=[sum(p[i] for p in points)/len(points) for i in range(3)]
        rotated=quaternion_rotate(center,channel)
        self.assertVector([rotated[i]+d['nodes'][1]['translation'][i] for i in range(3)],[0,.125,0])

    def test_rotated_cube_matches_native_multiaxis_rotation_about_its_pivot(self):
        angles=[25,-35,20]
        geometry={'bones':[{'name':'root','pivot':[0,0,0],
            'cubes':[{'origin':[1,3,-1],'pivot':[0,4,0],'rotation':angles,'size':[2,2,2],'uv':[0,0]}]}]}
        d=json.loads(convert_geometry(geometry,b'png'))
        points=accessor_values(d,d['meshes'][0]['primitives'][0]['attributes']['POSITION'])
        center=[sum(p[i] for p in points)/len(points) for i in range(3)]
        native=java_rotate([2,0,0],angles)
        native=[native[0],native[1]-4,native[2]]
        self.assertVector(center,[-native[0]/16,-native[1]/16,native[2]/16])

    def test_root_pose_is_identity_and_unrotated_cube_uses_its_explicit_pivot(self):
        geometry={'bones':[{'name':'root','pivot':[5,6,7],'rotation':[10,20,30],
            'cubes':[{'origin':[1,2,3],'pivot':[1,2,3],'size':[2,2,2],'uv':[0,0]}]}]}
        d=json.loads(convert_geometry(geometry,b'png'))
        self.assertVector(d['nodes'][0]['translation'],[0,0,0])
        self.assertVector(d['nodes'][0]['rotation'],[0,0,0,1])
        points=accessor_values(d,d['meshes'][0]['primitives'][0]['attributes']['POSITION'])
        self.assertVector([sum(p[i] for p in points)/len(points) for i in range(3)],[-1/16,1/16,1/16])

    def test_real_bisharp_and_blastoise_posed_joints_match_native_renderer(self):
        root=Path(__file__).resolve().parents[1]/'source/cobblemon/common/src/main/resources/assets/cobblemon/bedrock/pokemon'
        if not root.exists():
            self.skipTest('Optional official source checkout is not installed')
        for species in ('bisharp','blastoise'):
            geometry=json.loads(next((root/'models').rglob(species+'.geo.json')).read_bytes())['minecraft:geometry'][0]
            animations=json.loads(next((root/'animations').rglob(species+'.animation.json')).read_bytes())['animations']
            name=next((n for n in animations if 'battle_idle' in n),next(n for n in animations if 'ground_idle' in n))
            animation=animations[name]
            d=json.loads(convert_geometry(geometry,b'png',animations={name:animation}))
            channels=pose_channels(d)
            bones={b['name']:b for b in geometry['bones']}
            index={b['name']:i for i,b in enumerate(geometry['bones'])}
            for bone in geometry['bones']:
                chain=[bone]
                while chain[-1].get('parent'):
                    chain.append(bones[chain[-1]['parent']])
                native,gltf=[0,0,0],[0,0,0]
                for part in chain:
                    parent=bones.get(part.get('parent'))
                    pivot=part.get('pivot',[0,0,0]);pp=parent.get('pivot',[0,0,0]) if parent else pivot
                    delta=[pivot[0]-pp[0],pp[1]-pivot[1],pivot[2]-pp[2]]
                    track=animation.get('bones',{}).get(part['name'],{})
                    position=sample_track(track.get('position'),0)
                    delta=[delta[0]+position[0],delta[1]-position[1],delta[2]+position[2]]
                    rotation=part.get('rotation',[0,0,0]) if parent else [0,0,0]
                    rotation=[a+b for a,b in zip(rotation,sample_track(track.get('rotation'),0))]
                    native=java_rotate(native,rotation)
                    native=[native[i]+delta[i]/16 for i in range(3)]
                    node=index[part['name']]
                    q=channels.get((node,'rotation'),d['nodes'][node]['rotation'])
                    t=channels.get((node,'translation'),d['nodes'][node]['translation'])
                    gltf=quaternion_rotate(gltf,q)
                    gltf=[gltf[i]+t[i] for i in range(3)]
                with self.subTest(species=species,bone=bone['name']):
                    self.assertVector(gltf,[-native[0],-native[1],native[2]])


if __name__=='__main__':
    unittest.main()
