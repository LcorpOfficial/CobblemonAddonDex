"""Bake Bedrock/poser idle motion into standard glTF animation channels.

Molang is evaluated in a stationary preview context, without running pack code.
Keyframes, degree-based math, additive pose animations and poser transforms are
sampled together, so the browser only needs its existing glTF player.
"""
from __future__ import annotations

import ast
import bisect
import functools
import math
import re
from fractions import Fraction


def idle_priority(name):
    name = name.lower()
    if "battle" in name or "battling" in name:
        return 0
    if any(word in name for word in ("fly", "air", "hover")):
        return 1
    if any(word in name for word in ("ground", "stand")):
        return 2
    return 3


def bedrock_references(expression):
    pattern = r"(?:\b(?:q|query)\.)?bedrock(?:_stateful|_primary)?\(\s*['\"]?([\w:./-]+)['\"]?\s*,\s*['\"]?([\w.-]+)"
    return re.findall(pattern, str(expression), re.I)


_FUNCTIONS = {
    "sin": lambda v: math.sin(math.radians(v)),
    "cos": lambda v: math.cos(math.radians(v)),
    "tan": lambda v: math.tan(math.radians(v)),
    "asin": lambda v: math.degrees(math.asin(v)),
    "acos": lambda v: math.degrees(math.acos(v)),
    "atan": lambda v: math.degrees(math.atan(v)),
    "atan2": lambda y, x: math.degrees(math.atan2(y, x)),
    "abs": abs, "min": min, "max": max, "sqrt": math.sqrt,
    "floor": math.floor, "ceil": math.ceil, "round": lambda v: math.floor(v + .5),
    "trunc": math.trunc, "pow": pow, "exp": math.exp, "ln": math.log,
    "clamp": lambda v, low, high: min(high, max(low, v)),
    "mod": lambda a, b: a % b if b else 0,
    "lerp": lambda a, b, t: a + (b - a) * t,
    "random": lambda low, high: (low + high) / 2,
    "random_integer": lambda low, high: math.floor((low + high) / 2),
    "zero": lambda *args: 0,
}
_EVAL_GLOBALS = {'__builtins__': {}, **_FUNCTIONS}


def _ternary(text):
    # Molang's conditional expression, including nested branches.
    depth = 0
    question = None
    nested = 0
    for index, char in enumerate(text):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        elif depth == 0 and char == '?':
            if question is None:
                question = index
            else:
                nested += 1
        elif depth == 0 and char == ':' and question is not None:
            if nested:
                nested -= 1
            else:
                return f"({_ternary(text[question+1:index])} if {_ternary(text[:question])} else {_ternary(text[index+1:])})"
    # Process conditional expressions wrapped in parentheses too.
    result = ''
    index = 0
    while index < len(text):
        if text[index] != '(':
            result += text[index]
            index += 1
            continue
        end, depth = index + 1, 1
        while end < len(text) and depth:
            depth += (text[end] == '(') - (text[end] == ')')
            end += 1
        result += '(' + _ternary(text[index+1:end-1]) + ')'
        index = end
    return result


@functools.lru_cache(maxsize=16384)
def _expression_tree(text):
    text = text.strip().lower().removeprefix('return ').rstrip(';')
    text = re.sub(r"\b(?:query|q)\.(?:anim_time|life_time)\b", 't', text)
    text = re.sub(r"\b(?:query|q)\.is_battl(?:ing|e)\b", 'battle', text)
    text = re.sub(r"\b(?:query|q)\.(?:in_air|is_flying)\b", 'air', text)
    text = re.sub(r"\b(?:query|q)\.[\w.]+\s*\(", 'zero(', text)
    text = re.sub(r"\b(?:query|q|variable|v|temp)\.[\w.]+", '0', text)
    text = re.sub(r"\bmath\.", '', text)
    text = re.sub(r"\btrue\b", '1', text)
    text = re.sub(r"\bfalse\b", '0', text)
    text = re.sub(r"\bpi\b", str(math.pi), text)
    text = text.replace('&&', ' and ').replace('||', ' or ')
    text = re.sub(r'!(?!=)', ' not ', text)
    text = _ternary(text).strip()
    tree = ast.parse(text, mode='eval')
    allowed = (ast.Expression, ast.Constant, ast.BinOp, ast.UnaryOp, ast.BoolOp,
               ast.Compare, ast.IfExp, ast.Call, ast.Name, ast.Load,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow, ast.USub, ast.UAdd,
               ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise ValueError('Unsupported Molang expression')
        if isinstance(node, ast.Name) and node.id not in {*_FUNCTIONS, 't', 'battle', 'air', 'speed'}:
            raise ValueError(f'Unknown Molang name: {node.id}')
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS):
            raise ValueError('Unsupported Molang call')
    return tree


@functools.lru_cache(maxsize=16384)
def _expression(text):
    return compile(_expression_tree(text), '<Molang preview>', 'eval')


def scalar(value, time, *, battle=False, air=False, default=0):
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return float(default)
    try:
        return float(value)
    except ValueError:
        pass
    try:
        result = float(eval(_expression(value), _EVAL_GLOBALS,
                            {'t': time, 'battle': battle, 'air': air, 'speed':1}))
        return result if math.isfinite(result) else float(default)
    except (SyntaxError, ValueError, TypeError, ArithmeticError, RecursionError):
        return float(default)


def vector(value, time, default=0, **context):
    if not isinstance(value, (list, tuple)):
        value = [value] * 3 if value is not None else [default] * 3
    # Unsupported expressions must preserve the channel's neutral value. In
    # particular, a failed scale expression must not hide an entire bone tree.
    return [scalar(value[i] if i < len(value) else default, time, default=default, **context) for i in range(3)]


def sample_track(track, time, default=0, **context):
    if not isinstance(track, dict):
        return vector(track, time, default, **context)
    frames = sorted((float(key), value) for key, value in track.items() if re.fullmatch(r'\d+(?:\.\d+)?', str(key)))
    if not frames:
        return vector(track.get('post', track.get('pre')), time, default, **context)
    times = [frame[0] for frame in frames]
    index = bisect.bisect_right(times, time) - 1
    def frame(number, edge):
        value = frames[max(0, min(number, len(frames)-1))][1]
        if isinstance(value, dict):
            value = value.get(edge, value.get('post', value.get('pre')))
        return vector(value, time, default, **context)
    if index < 0:
        return frame(0, 'pre')
    if index >= len(frames)-1:
        return frame(index, 'post')
    fraction = (time - times[index]) / (times[index+1] - times[index])
    before, after = frame(index, 'post'), frame(index+1, 'pre')
    mode = frames[index][1].get('lerp_mode', '') if isinstance(frames[index][1], dict) else ''
    next_mode = frames[index+1][1].get('lerp_mode', '') if isinstance(frames[index+1][1], dict) else ''
    if mode == 'step':
        return before
    if 'catmullrom' in (mode, next_mode):
        p0, p3 = frame(index-1, 'post'), frame(index+2, 'pre')
        t = fraction
        return [.5*((2*b)+(-a+c)*t+(2*a-5*b+4*c-d)*t*t+(-a+3*b-3*c+d)*t*t*t)
                for a,b,c,d in zip(p0,before,after,p3)]
    return [b+(a-b)*fraction for b,a in zip(before,after)]


def _length(animation):
    explicit = animation.get('animation_length')
    if isinstance(explicit, (int, float)) and explicit > 0:
        return float(explicit)
    times = [float(key) for bone in animation.get('bones', {}).values()
             for track in bone.values() if isinstance(track, dict)
             for key in track if re.fullmatch(r'\d+(?:\.\d+)?', str(key))]
    if times:
        return max(times) or 2.0
    periods = []
    def visit(value):
        if isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            try:
                for node in ast.walk(_expression_tree(value)):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {'sin','cos','tan'} and node.args:
                        code = compile(ast.Expression(node.args[0]), '<Molang period>', 'eval')
                        samples = [eval(code, _EVAL_GLOBALS, {'t':t,'battle':False,'air':False,'speed':1}) for t in (0,1,2)]
                        slope = samples[1]-samples[0]
                        if abs(slope) > 1e-6 and abs(samples[2]-2*samples[1]+samples[0]) < 1e-6:
                            period = (180 if node.func.id == 'tan' else 360) / abs(slope)
                            periods.append(Fraction(period).limit_denominator(120))
            except (SyntaxError, ValueError, TypeError, ArithmeticError):
                pass
    visit(animation.get('bones', {}))
    if periods:
        common = math.lcm(*(p.numerator for p in periods)) / math.gcd(*(p.denominator for p in periods))
        return min(30, common) if common > 0 else 2.0
    return 2.0


def animation_clips(animations, poser):
    """Return composed poser idles, plus unreferenced source idle clips."""
    clips = []
    referenced = set()
    for pose in (poser or {}).get('poses', {}).values():
        if not isinstance(pose, dict):
            continue
        for expression in pose.get('animations', []):
            expression = expression.get('animation', '') if isinstance(expression, dict) else expression
            referenced.update(f'animation.{group.split(":")[-1]}.{name}'
                              for group, name in bedrock_references(expression))
    for pose_name, pose in (poser or {}).get('poses', {}).items():
        if not isinstance(pose, dict):
            continue
        if not scalar(pose.get('condition', 'true'), 0, battle=bool(pose.get('isBattle')),
                      air='HOVER' in pose.get('poseTypes', [])):
            continue
        components = []
        for expression in pose.get('animations', []):
            if isinstance(expression, dict):
                if scalar(expression.get('condition', 'true'), 0, battle=bool(pose.get('isBattle')), air='HOVER' in pose.get('poseTypes', [])) == 0:
                    continue
                expression = expression.get('animation', '')
            for group, name in bedrock_references(expression):
                key = f'animation.{group.split(":")[-1]}.{name}'
                if key in animations:
                    components.append((key, animations[key]))
            flap = re.search(r'(?:q|query)\.sine_wing_flap\(([^()]*)\)',str(expression))
            if flap:
                try:
                    args = ast.literal_eval('('+flap[1]+',)') if flap[1].strip() else ()
                    amplitude,period,shift = [float(args[i]) if i<len(args) else default for i,default in enumerate((.9,.9,0))]
                    axis = str(args[3]) if len(args)>3 else 'y'
                    left = str(args[4]) if len(args)>4 else 'wing_left'
                    right = str(args[5]) if len(args)>5 else 'wing_right'
                    if period > 0 and axis in 'xyz':
                        rotation = f'math.sin(q.anim_time*360/{period})*{math.degrees(amplitude)}+{math.degrees(shift)}'
                        values = [rotation if i=='xyz'.index(axis) else 0 for i in range(3)]
                        inverse = [f'-({rotation})' if isinstance(v,str) else 0 for v in values]
                        components.append(('procedural.'+flap[0],{'animation_length':period,'loop':True,
                            'bones':{left:{'rotation':values},right:{'rotation':inverse}}}))
                except (SyntaxError,ValueError,TypeError):
                    pass
        idles = [key for key, _ in components if 'idle' in key.lower() and not any(b in key.lower() for b in ('blink', 'quirk'))]
        stationary = not pose.get('poseTypes') or bool(set(pose['poseTypes']) & {
            'STAND', 'HOVER', 'FLOAT', 'NONE', 'PORTRAIT', 'PROFILE'})
        transformations = pose.get('transformedParts', [])
        if not (idles or any(key.startswith('procedural.') for key,_ in components)
                or (stationary and (components or transformations))):
            continue
        name = idles[0] if idles else f'pose.{pose_name}_idle'
        if pose.get('isBattle') and 'battle' not in name:
            name = f'pose.{pose_name}.battle_idle'
        signature = (tuple(key for key, _ in components), repr(transformations), bool(pose.get('isBattle')))
        if any(clip['signature'] == signature for clip in clips):
            continue
        clips.append({'name': name, 'components': components, 'transforms': transformations,
                      'battle': bool(pose.get('isBattle')), 'air': 'HOVER' in pose.get('poseTypes', []),
                      'signature': signature})
    named = {clip['name'] for clip in clips}
    for key, animation in animations.items():
        if key not in named and key not in referenced and 'idle' in key.lower() and not any(word in key.lower() for word in ('blink', 'quirk', 'overlay')):
            clips.append({'name': key, 'components': [(key, animation)], 'transforms': [],
                          'battle': 'battle' in key, 'air': any(word in key for word in ('air', 'fly')), 'signature': (key,)})
    clips.sort(key=lambda clip: (idle_priority(clip['name']), clip['name']))
    return clips


def append_animations(document, accessor, bones, rotations, animations, poser, rotation_function, animated_layers):
    bone_index = {bone['name']: index for index, bone in enumerate(bones)}
    if poser.get('rootBone') in bone_index:
        bone_index.setdefault('root_part', bone_index[poser['rootBone']])
    clips = animation_clips(animations, poser)
    if not clips and animated_layers:
        clips = [{'name': 'texture_idle', 'components': [], 'transforms': [], 'battle': False, 'air': False}]
    component_lengths = {}
    for clip in clips:
        for _, animation in clip['components']:
            if id(animation) not in component_lengths:
                component_lengths[id(animation)] = _length(animation)
    for clip in clips:
        lengths = [component_lengths[id(animation)] for _, animation in clip['components']]
        # Single-frame scrolling layers only need a clock, not a frame period.
        lengths += [len(layer['frames']) / layer['fps'] for layer in animated_layers if len(layer['frames']) > 1]
        # A common period keeps flame/overlay frames continuous across loops.
        periods = [Fraction(length).limit_denominator(120) for length in lengths if length > 0]
        duration = max(lengths, default=2)
        if periods:
            common = math.lcm(*(p.numerator for p in periods)) / math.gcd(*(p.denominator for p in periods))
            if common <= 30:
                duration = common
        duration = min(30, max(1/30, duration))
        count = max(2, math.ceil(duration * 30)+1)
        times = [min(duration, index / 30) for index in range(count-1)] + [duration]
        time_accessor = accessor(times, len(times), 'SCALAR', bounds=True)
        output = {'name': clip['name'], 'channels': [], 'samplers': []}
        context = {'battle': clip['battle'], 'air': clip['air']}
        transforms = {part.get('part'): part for part in clip['transforms'] if isinstance(part, dict)}
        active_bones = set(transforms)
        for _, animation in clip['components']:
            active_bones.update(animation.get('bones', {}))
        def channel(node, path, samples, kind, interpolation='LINEAR', input_accessor=time_accessor):
            flattened = [value for sample in samples for value in sample]
            target = accessor(flattened, len(samples), kind)
            sampler = len(output['samplers'])
            output['samplers'].append({'input': input_accessor, 'output': target, 'interpolation': interpolation})
            output['channels'].append({'sampler': sampler, 'target': {'node': node, 'path': path}})
        for bone_name in sorted(active_bones):
            index = bone_index.get(bone_name)
            if index is None:
                continue
            transform = transforms.get(bone_name, {})
            tracks = [(animation.get('bones', {}).get(bone_name, {}), animation, component_lengths[id(animation)]) for _, animation in clip['components']]
            for source, target, kind, default in (('rotation','rotation','VEC4',0), ('position','translation','VEC3',0), ('scale','scale','VEC3',1)):
                if source not in transform and not any(source in track for track, _, _ in tracks) and not (source == 'scale' and 'isVisible' in transform):
                    continue
                samples = []
                for time in times:
                    value = vector(transform.get(source), time, default, **context)
                    if source == 'position':
                        value[1] = -value[1]  # Poser transforms use Minecraft's downward Y.
                    for track, animation, length in tracks:
                        if source not in track:
                            continue
                        local_time = time % length if animation.get('loop') and time < duration else min(time, length)
                        incoming = sample_track(track[source], local_time, default, **context)
                        value = [a*b for a,b in zip(value,incoming)] if source == 'scale' else [a+b for a,b in zip(value,incoming)]
                    if source == 'rotation':
                        value = [a+b for a,b in zip(rotations[index], value)]
                        value = rotation_function(value)
                        if samples and sum(a*b for a,b in zip(value, samples[-1])) < 0:
                            value = [-v for v in value]
                    elif source == 'position':
                        base = document['nodes'][index]['translation']
                        value = [base[0]-value[0]/16, base[1]+value[1]/16, base[2]+value[2]/16]
                    elif 'isVisible' in transform and not scalar(transform['isVisible'], time, **context):
                        value = [0,0,0]
                    samples.append(value)
                # A constant channel needs only its endpoints.
                if all(sample == samples[0] for sample in samples):
                    constant_times = accessor([0, duration], 2, 'SCALAR', bounds=True)
                    channel(index, target, [samples[0],samples[-1]], kind, input_accessor=constant_times)
                else:
                    channel(index, target, samples, kind)
        for layer in animated_layers:
            fps, frames = layer['fps'], layer['frames']
            texture_times = [index/fps for index in range(math.ceil(duration*fps))] + [duration]
            tex_input = accessor(texture_times, len(texture_times), 'SCALAR', bounds=True)
            for frame_index, nodes in enumerate(frames):
                scales = [[1,1,1] if ((int(time*fps+1e-6) % len(frames)) if layer.get('loop',True)
                          else min(int(time*fps+1e-6),len(frames)-1)) == frame_index else [0,0,0]
                          for time in texture_times]
                if texture_times[-1] == duration:
                    scales[-1] = scales[0] if layer.get('loop', True) else scales[-1]
                sampler = len(output['samplers'])
                output['samplers'].append({'input': tex_input, 'output': accessor([v for scale in scales for v in scale],len(scales),'VEC3'), 'interpolation':'STEP'})
                for node in nodes:
                    output['channels'].append({'sampler':sampler,'target':{'node':node,'path':'scale'}})
        if output['channels']:
            document.setdefault('animations', []).append(output)
