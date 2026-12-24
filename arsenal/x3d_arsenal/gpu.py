# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometry Nodes compiled for the browser: a field graph from Blender as a WebGPU compute shader and as an X3D Script.

compile_tree  a node tree whose field ends in Set Position (or in a Store Named Attribute node called "out") -> plain
              arithmetic
wgsl          that arithmetic as a compute shader over a buffer of points
script        a mesh whose points a live Script moves by the same graph: no baked frames, any length, small file
evaluate      Blender's own answer for the same points, to measure the other two against

Every vector is split into three numbers, and every operation becomes arithmetic or a call into a small library. What is
left is a list of `let name = expression;` lines, and that text is valid WGSL and valid JavaScript at once. The two
targets differ only in the library that stands behind the function names.
"""

import bpy
import numpy as np

from .core import (
    ArsenalError,
    Fragment,
    appearance,
    apply,
    clock,
    el,
    evaluated_mesh,
    ints,
    material_of,
    nmtoken,
    nums,
    route,
)

MATH = {
    "ADD": "({0}+{1})",
    "SUBTRACT": "({0}-{1})",
    "MULTIPLY": "({0}*{1})",
    "DIVIDE": "div_({0},{1})",
    "MULTIPLY_ADD": "({0}*{1}+{2})",
    "POWER": "pow_({0},{1})",
    "LOGARITHM": "log_({0},{1})",
    "SQRT": "sqrt_({0})",
    "INVERSE_SQRT": "isqrt_({0})",
    "ABSOLUTE": "abs_({0})",
    "EXPONENT": "exp_({0})",
    "MINIMUM": "min_({0},{1})",
    "MAXIMUM": "max_({0},{1})",
    "LESS_THAN": "lt_({0},{1})",
    "GREATER_THAN": "lt_({1},{0})",
    "SIGN": "sign_({0})",
    "COMPARE": "cmp_({0},{1},{2})",
    "SMOOTH_MIN": "smin_({0},{1},{2})",
    "SMOOTH_MAX": "(-smin_(-{0},-{1},{2}))",
    "ROUND": "floor_({0}+0.5)",
    "FLOOR": "floor_({0})",
    "CEIL": "ceil_({0})",
    "TRUNC": "trunc_({0})",
    "FRACT": "fract_({0})",
    "MODULO": "fmod_({0},{1})",
    "FLOORED_MODULO": "mod_({0},{1})",
    "WRAP": "wrap_({0},{1},{2})",
    "SNAP": "(floor_(div_({0},{1}))*{1})",
    "PINGPONG": "ping_({0},{1})",
    "SINE": "sin_({0})",
    "COSINE": "cos_({0})",
    "TANGENT": "tan_({0})",
    "ARCSINE": "asin_({0})",
    "ARCCOSINE": "acos_({0})",
    "ARCTANGENT": "atan_({0})",
    "ARCTAN2": "atan2_({0},{1})",
    "SINH": "sinh_({0})",
    "COSH": "cosh_({0})",
    "TANH": "tanh_({0})",
    "RADIANS": "({0}*0.017453292519943295)",
    "DEGREES": "({0}*57.29577951308232)",
}
EACH = {
    k: MATH[k]
    for k in (
        "ADD SUBTRACT MULTIPLY DIVIDE MULTIPLY_ADD ABSOLUTE POWER SIGN MINIMUM MAXIMUM FLOOR CEIL MODULO WRAP SNAP "
        "SINE COSINE TANGENT"
    ).split()
} | {"FRACTION": MATH["FRACT"], "ROUND": MATH["ROUND"]}


def _number(v):
    s = repr(float(v))
    s = s if "." in s or "e" in s else s + ".0"
    return f"({s})" if v < 0 else s


def _dot(p, q):
    return f"({p[0]}*{q[0]}+{p[1]}*{q[1]}+{p[2]}*{q[2]})"


class Compiler:
    def __init__(self, tree, fps=24.0):
        self.tree, self.fps, self.lines, self.memo, self.used = tree, fps, [], {}, set()

    def let(self, expression):
        name = f"v{len(self.lines) + 1}"
        self.lines.append(f"let {name} = {expression};")
        return name

    def input(self, socket, count=None):
        """Names or literals of the numbers feeding a socket, converted the way Blender converts between float and
        vector."""
        count = count or (3 if socket.type in ("VECTOR", "RGBA") else 1)
        link = next((k for k in socket.links if k.is_valid and not k.is_muted), None)
        if link:
            v = self.output(link.from_socket)
            if len(v) == count:
                return v
            if count == 3:
                return v * 3
            if link.from_socket.type == "RGBA":
                return [self.let(f"({v[0]}*0.2126+{v[1]}*0.7152+{v[2]}*0.0722)")]
            return [self.let(f"(({v[0]}+{v[1]}+{v[2]})/3.0)")]
        if socket.type == "VECTOR" and socket.hide_value:
            return ["x", "y", "z"]  # an empty texture coordinate means the point's own position
        value = socket.default_value
        if count == 3 and hasattr(value, "__len__"):
            return [_number(v) for v in value][:3]
        return [_number(value)] * count

    def output(self, socket):
        key = (socket.node.name, socket.identifier)
        if key not in self.memo:
            self.used.add(socket.node.bl_idname)
            self.memo[key] = self.node(socket.node, socket)
        return self.memo[key]

    def vector_math(self, n, sockets):
        a, op, let = [self.input(i) for i in sockets], n.operation, self.let

        def unit(v):
            k = let(f"isqrt_({_dot(v, v)})")
            return [let(f"({c}*{k})") for c in v]

        if op in EACH:
            return [let(EACH[op].format(*(v[c] for v in a))) for c in range(3)]
        if op == "DOT_PRODUCT":
            return [let(_dot(*a))]
        if op == "LENGTH":
            return [let(f"sqrt_({_dot(a[0], a[0])})")]
        if op == "DISTANCE":
            d = [let(f"({p}-{q})") for p, q in zip(*a)]
            return [let(f"sqrt_({_dot(d, d)})")]
        if op == "SCALE":
            return [let(f"({c}*{a[1][0]})") for c in a[0]]
        if op == "NORMALIZE":
            return unit(a[0])
        if op == "CROSS_PRODUCT":
            p, q = a
            return [let(f"({p[(c + 1) % 3]}*{q[(c + 2) % 3]}-{p[(c + 2) % 3]}*{q[(c + 1) % 3]})") for c in range(3)]
        if op == "PROJECT":
            k = let(f"div_({_dot(a[0], a[1])},{_dot(a[1], a[1])})")
            return [let(f"({k}*{c})") for c in a[1]]
        if op == "REFLECT":
            u = unit(a[1])
            k = let(f"(2.0*{_dot(a[0], u)})")
            return [let(f"({p}-{k}*{q})") for p, q in zip(a[0], u)]
        if op == "FACEFORWARD":
            k = let(f"(lt_({_dot(a[2], a[1])},0.0)*2.0-1.0)")
            return [let(f"({c}*{k})") for c in a[0]]
        if op == "REFRACT":
            u, r = unit(a[1]), a[2][0]
            d = let(_dot(a[0], u))
            k = let(f"(1.0-{r}*{r}*(1.0-{d}*{d}))")
            w, on = let(f"({r}*{d}+sqrt_({k}))"), let(f"(1.0-lt_({k},0.0))")
            return [let(f"({on}*({r}*{p}-{w}*{q}))") for p, q in zip(a[0], u)]
        return None

    def node(self, n, s):
        kind, sockets, let = n.bl_idname, [i for i in n.inputs if i.enabled], self.let
        if kind == "NodeReroute":
            return self.input(n.inputs[0], 3 if s.type in ("VECTOR", "RGBA") else 1)
        if kind == "GeometryNodeInputPosition":
            return ["x", "y", "z"]
        if kind == "GeometryNodeInputIndex":
            return ["i"]
        if kind == "GeometryNodeInputSceneTime":
            return ["t"] if s.name == "Seconds" else [let(f"(t*{_number(self.fps)})")]
        if kind == "ShaderNodeValue":
            return [_number(n.outputs[0].default_value)]
        if kind == "FunctionNodeInputVector":
            return [_number(v) for v in n.vector]
        if kind == "ShaderNodeMath":
            value = let(MATH[n.operation].format(*(self.input(i)[0] for i in sockets)))
            return [let(f"clamp_({value},0.0,1.0)")] if n.use_clamp else [value]
        if kind == "ShaderNodeVectorMath":
            done = self.vector_math(n, sockets)
            if done:
                return done
        if kind == "ShaderNodeCombineXYZ":
            return [self.input(i)[0] for i in sockets]
        if kind == "ShaderNodeSeparateXYZ":
            return [self.input(sockets[0])["XYZ".index(s.name)]]
        if kind == "ShaderNodeClamp":
            v, low, high = (self.input(i)[0] for i in sockets)
            if n.clamp_type == "MINMAX":
                return [let(f"min_(max_({v},{low}),{high})")]
            return [let(f"clamp_({v},min_({low},{high}),max_({low},{high}))")]
        if kind == "ShaderNodeMapRange" and n.data_type == "FLOAT" and n.interpolation_type == "LINEAR":
            v, a, b, c, d = (self.input(i)[0] for i in sockets)
            r = let(f"({c}+div_({v}-{a},{b}-{a})*({d}-{c}))")
            return [let(f"clamp_({r},min_({c},{d}),max_({c},{d}))")] if n.clamp else [r]
        if kind == "ShaderNodeMix" and n.data_type in ("FLOAT", "VECTOR"):
            f, a, b = (self.input(i) for i in sockets)
            f = let(f"clamp_({f[0]},0.0,1.0)") if n.clamp_factor else f[0]
            return [let(f"({p}*(1.0-{f})+{q}*{f})") for p, q in zip(a, b)]
        if (
            kind == "ShaderNodeTexNoise"
            and n.noise_dimensions == "3D"
            and n.noise_type == "FBM"
            and s.name in ("Factor", "Fac")
        ):
            p, scale, detail, rough, lacunarity, _ = (self.input(i) for i in sockets)
            q = [let(f"({c}*{scale[0]})") for c in p]
            return [
                let(
                    f"noise_({q[0]},{q[1]},{q[2]},{detail[0]},{rough[0]},{lacunarity[0]},{1.0 if n.normalize else 0.0})"
                )
            ]
        raise ArsenalError(
            f"no browser form for {kind} {getattr(n, 'operation', '')} ({s.name}) in {self.tree.name}; bake it with motion.deform"
        )


def compile_tree(tree, fps=None):
    """{"body": [...], "out": [x, y, z], "nodes": [...]}. A node nothing reads leaves nothing behind."""
    scene = bpy.context.scene
    c = Compiler(tree, fps or scene.render.fps / scene.render.fps_base)
    sink = next((n for n in tree.nodes if n.name == "out" or n.bl_idname == "GeometryNodeSetPosition"), None)
    if sink is None:
        raise ArsenalError(f"{tree.name} has no Set Position node and no node named out")
    moves = sink.bl_idname == "GeometryNodeSetPosition"
    if moves and (sink.inputs["Offset"].is_linked or any(sink.inputs["Offset"].default_value)):
        raise ArsenalError("feed the new place into Position, not Offset")
    out = c.input(next(i for i in sink.inputs if i.enabled and i.name == ("Position" if moves else "Value")), 3)
    return {"body": c.lines, "out": out, "nodes": sorted(c.used)}


LIB_WGSL = """
fn div_(a:f32,b:f32)->f32{return select(a/b,0.0,b==0.0);}
fn isint(b:f32)->bool{return b==floor(b);}
fn pow_(a:f32,b:f32)->f32{if(b==0.0){return 1.0;}if(a==0.0){return select(0.0,3.4e38,b<0.0);}if(a<0.0){if(!isint(b)){return 0.0;}let r=pow(-a,b);return select(r,-r,abs(b)%2.0==1.0);}return pow(a,b);}
fn log_(a:f32,b:f32)->f32{if(a<=0.0||b<=0.0){return 0.0;}return div_(log(a),log(b));}
fn sqrt_(a:f32)->f32{return sqrt(max(a,0.0));}
fn isqrt_(a:f32)->f32{return select(0.0,inverseSqrt(a),a>1e-35);}
fn abs_(a:f32)->f32{return abs(a);} fn exp_(a:f32)->f32{return exp(a);} fn min_(a:f32,b:f32)->f32{return min(a,b);} fn max_(a:f32,b:f32)->f32{return max(a,b);}
fn lt_(a:f32,b:f32)->f32{return f32(a<b);} fn sign_(a:f32)->f32{return sign(a);} fn cmp_(a:f32,b:f32,c:f32)->f32{return f32(a==b||abs(a-b)<=max(c,1.1920929e-7));}
fn smin_(a:f32,b:f32,c:f32)->f32{if(c==0.0){return min(a,b);}let h=max(c-abs(a-b),0.0)/c;return min(a,b)-h*h*h*c*(1.0/6.0);}
fn floor_(a:f32)->f32{return floor(a);} fn ceil_(a:f32)->f32{return ceil(a);} fn trunc_(a:f32)->f32{return trunc(a);} fn fract_(a:f32)->f32{return a-floor(a);}
fn fmod_(a:f32,b:f32)->f32{return select(a-b*trunc(a/b),0.0,b==0.0);} fn mod_(a:f32,b:f32)->f32{return select(a-floor(a/b)*b,0.0,b==0.0);}
fn wrap_(v:f32,hi:f32,lo:f32)->f32{let r=hi-lo;if(r==0.0){return lo;}return v-r*floor((v-lo)/r);}
fn ping_(v:f32,s:f32)->f32{if(s==0.0){return 0.0;}return abs(fract_((v-s)/(s*2.0))*s*2.0-s);}
fn sc(a:f32,q:i32)->f32{let k=round(a*0.6366197723675814);let r=((a-k*1.5703125)-k*0.0004837512969970703)-k*0.0000000754978942;let s=r*r;let n=(i32(k)+q)&3;
 let S=r+r*s*(-0.16666654611+s*(0.0083321608736-s*0.00019515295891));let C=1.0-0.5*s+s*s*(0.04166664568298827+s*(-0.001388731625493765+s*0.00002443315711809948));let v=select(S,C,(n&1)!=0);return select(v,-v,n>1);}
fn sin_(a:f32)->f32{return sc(a,0);} fn cos_(a:f32)->f32{return sc(a,1);} fn tan_(a:f32)->f32{return sc(a,0)/sc(a,1);}
fn asin_(a:f32)->f32{return atan2(a_(a),sqrt((1.0-a_(a))*(1.0+a_(a))));} fn a_(a:f32)->f32{return clamp(a,-1.0,1.0);} fn acos_(a:f32)->f32{return atan2(sqrt((1.0-a_(a))*(1.0+a_(a))),a_(a));}
fn atan_(a:f32)->f32{return atan(a);} fn atan2_(a:f32,b:f32)->f32{if(b==0.0){return sign(a)*1.5707963267948966;}if(a==0.0){return select(0.0,3.141592653589793,b<0.0);}return atan2(a,b);}
fn sinh_(a:f32)->f32{return sinh(a);} fn cosh_(a:f32)->f32{return cosh(a);} fn tanh_(a:f32)->f32{return tanh(clamp(a,-20.0,20.0));} fn clamp_(a:f32,b:f32,c:f32)->f32{return min(max(a,b),c);}
fn rot(x:u32,k:u32)->u32{return (x<<k)|(x>>(32u-k));}
fn hash3(kx:u32,ky:u32,kz:u32)->u32{let s=0xdeadbeefu+12u+13u;var a=s+kx;var b=s+ky;var c=s+kz;c^=b;c-=rot(b,14u);a^=c;a-=rot(c,11u);b^=a;b-=rot(a,25u);c^=b;c-=rot(b,16u);a^=c;a-=rot(c,4u);b^=a;b-=rot(a,14u);c^=b;c-=rot(b,24u);return c;}
fn grad(h0:u32,x:f32,y:f32,z:f32)->f32{let h=h0&15u;let u=select(y,x,h<8u);let vt=select(z,x,h==12u||h==14u);let v=select(vt,y,h<4u);return select(u,-u,(h&1u)!=0u)+select(v,-v,(h&2u)!=0u);}
fn fade(t:f32)->f32{return t*t*t*(t*(t*6.0-15.0)+10.0);}
fn perlin(x:f32,y:f32,z:f32)->f32{let X=u32(i32(floor(x)));let Y=u32(i32(floor(y)));let Z=u32(i32(floor(z)));let a=x-floor(x);let b=y-floor(y);let c=z-floor(z);let u=fade(a);let v=fade(b);let w=fade(c);
 let p=mix(mix(grad(hash3(X,Y,Z),a,b,c),grad(hash3(X+1u,Y,Z),a-1.0,b,c),u),mix(grad(hash3(X,Y+1u,Z),a,b-1.0,c),grad(hash3(X+1u,Y+1u,Z),a-1.0,b-1.0,c),u),v);
 let q=mix(mix(grad(hash3(X,Y,Z+1u),a,b,c-1.0),grad(hash3(X+1u,Y,Z+1u),a-1.0,b,c-1.0),u),mix(grad(hash3(X,Y+1u,Z+1u),a,b-1.0,c-1.0),grad(hash3(X+1u,Y+1u,Z+1u),a-1.0,b-1.0,c-1.0),u),v);return mix(p,q,w)*0.9820;}
fn noise_(x:f32,y:f32,z:f32,d0:f32,r0:f32,la:f32,nz:f32)->f32{let d=clamp(d0,0.0,15.0);let ro=max(r0,0.0);var f=1.0;var amp=1.0;var top=0.0;var sum=0.0;for(var i=0;i<=i32(d);i++){sum+=perlin(f*x,f*y,f*z)*amp;top+=amp;amp*=ro;f*=la;}
 let e=d-floor(d);if(e!=0.0){let s2=sum+perlin(f*x,f*y,f*z)*amp;if(nz>0.5){return mix(0.5*sum/top+0.5,0.5*s2/(top+amp)+0.5,e);}return mix(sum,s2,e);}return select(sum,0.5*sum/top+0.5,nz>0.5);}
"""

LIB_JS = """
var M=Math,div_=(a,b)=>b==0?0:a/b,pow_=(a,b)=>a<0&&b!=M.trunc(b)?0:M.pow(a,b),log_=(a,b)=>a<=0||b<=0?0:div_(M.log(a),M.log(b)),sqrt_=a=>M.sqrt(M.max(a,0)),isqrt_=a=>a>1e-35?1/M.sqrt(a):0,abs_=M.abs,exp_=M.exp,min_=M.min,max_=M.max,lt_=(a,b)=>a<b?1:0,sign_=M.sign,
cmp_=(a,b,c)=>a==b||M.abs(a-b)<=M.max(c,1.1920929e-7)?1:0,smin_=(a,b,c)=>{if(c==0)return M.min(a,b);let h=M.max(c-M.abs(a-b),0)/c;return M.min(a,b)-h*h*h*c/6},floor_=M.floor,ceil_=M.ceil,trunc_=M.trunc,fract_=a=>a-M.floor(a),fmod_=(a,b)=>b==0?0:a%b,mod_=(a,b)=>b==0?0:a-M.floor(a/b)*b,
wrap_=(v,hi,lo)=>{let r=hi-lo;return r==0?lo:v-r*M.floor((v-lo)/r)},ping_=(v,s)=>s==0?0:M.abs(fract_((v-s)/(s*2))*s*2-s),sin_=M.sin,cos_=M.cos,tan_=M.tan,clamp_=(a,b,c)=>M.min(M.max(a,b),c),asin_=a=>M.asin(clamp_(a,-1,1)),acos_=a=>M.acos(clamp_(a,-1,1)),atan_=M.atan,atan2_=M.atan2,sinh_=M.sinh,cosh_=M.cosh,tanh_=M.tanh,
rot=(x,k)=>(x<<k)|(x>>>(32-k)),hash3=(x,y,z)=>{let s=(0xdeadbeef+25)|0,a=(s+x)|0,b=(s+y)|0,c=(s+z)|0;c^=b;c=(c-rot(b,14))|0;a^=c;a=(a-rot(c,11))|0;b^=a;b=(b-rot(a,25))|0;c^=b;c=(c-rot(b,16))|0;a^=c;a=(a-rot(c,4))|0;b^=a;b=(b-rot(a,14))|0;c^=b;c=(c-rot(b,24))|0;return c},
grad=(g,x,y,z)=>{let h=g&15,u=h<8?x:y,v=h<4?y:(h==12||h==14?x:z);return(h&1?-u:u)+(h&2?-v:v)},fade=t=>t*t*t*(t*(t*6-15)+10),mix=(a,b,t)=>a*(1-t)+b*t,
perlin=(x,y,z)=>{let X=M.floor(x),Y=M.floor(y),Z=M.floor(z),a=x-X,b=y-Y,c=z-Z,u=fade(a),v=fade(b),w=fade(c),g=(i,j,k)=>grad(hash3(X+i,Y+j,Z+k),a-i,b-j,c-k);return .982*mix(mix(mix(g(0,0,0),g(1,0,0),u),mix(g(0,1,0),g(1,1,0),u),v),mix(mix(g(0,0,1),g(1,0,1),u),mix(g(0,1,1),g(1,1,1),u),v),w)},
noise_=(x,y,z,d,r,l,n)=>{d=clamp_(d,0,15);r=M.max(r,0);let f=1,m=1,top=0,s=0;for(let i=0;i<=M.floor(d);i++){s+=perlin(f*x,f*y,f*z)*m;top+=m;m*=r;f*=l}let e=d-M.floor(d);if(e){let q=s+perlin(f*x,f*y,f*z)*m;return n>.5?mix(.5*s/top+.5,.5*q/(top+m)+.5,e):mix(s,q,e)}return n>.5?.5*s/top+.5:s};
"""


def wgsl(compiled, group=256):
    """A compute shader: P holds the points, Q receives the answers, U.x is the time in seconds and U.y the number of
    points."""
    write = "".join(f"Q[3u*n+{k}u]={v};" for k, v in enumerate(compiled["out"]))
    return (
        LIB_WGSL
        + "@group(0) @binding(0) var<storage,read> P:array<f32>;\n@group(0) @binding(1) var<storage,read_write> Q:array<f32>;\n"
        f"@group(0) @binding(2) var<uniform> U:vec4f;\n@compute @workgroup_size({group}) fn main(@builtin(global_invocation_id) g:vec3u){{\n"
        "let n=g.x;if(n>=u32(U.y)){return;}let x=P[3u*n];let y=P[3u*n+1u];let z=P[3u*n+2u];let i=f32(n);let t=U.x;\n"
        + "\n".join(compiled["body"])
        + "\n"
        + write
        + "}\n"
    )


def javascript(compiled):
    """One arrow function of (x, y, z, index, seconds), to stand after LIB_JS."""
    return "(x,y,z,i,t)=>{" + "".join(compiled["body"]) + f"return [{','.join(compiled['out'])}]}}"


def evaluate(tree, points, seconds=0.0):
    """Blender's own answer: the tree as a modifier on loose points."""
    points = np.asarray(points, "f4")
    mesh = bpy.data.meshes.new("_ask")
    mesh.vertices.add(len(points))
    mesh.vertices.foreach_set("co", points.ravel())
    obj, scene = bpy.data.objects.new("_ask", mesh), bpy.context.scene
    scene.collection.objects.link(obj)
    obj.modifiers.new("Graph", "NODES").node_group = tree
    was, out = scene.frame_current_final, np.empty(3 * len(points), "f4")
    try:
        frame = seconds * scene.render.fps / scene.render.fps_base
        scene.frame_set(int(np.floor(frame)), subframe=float(frame - np.floor(frame)))
        answer = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        if "out" in answer.attributes:
            answer.attributes["out"].data.foreach_get("vector", out)
        else:
            answer.vertices.foreach_get("co", out)
    finally:
        scene.frame_set(int(was))
        bpy.data.objects.remove(obj)
        bpy.data.meshes.remove(mesh)
    return out.reshape(-1, 3)


def field_tree(name, position=True):
    """An empty tree that writes one field: (tree, the socket to feed)."""
    tree = bpy.data.node_groups.new(name, "GeometryNodeTree")
    for way in ("INPUT", "OUTPUT"):
        tree.interface.new_socket("Geometry", in_out=way, socket_type="NodeSocketGeometry")
    start, end = tree.nodes.new("NodeGroupInput"), tree.nodes.new("NodeGroupOutput")
    if position:
        sink, socket = tree.nodes.new("GeometryNodeSetPosition"), "Position"
    else:
        sink, socket = tree.nodes.new("GeometryNodeStoreNamedAttribute"), "Value"
        sink.name, sink.data_type, sink.inputs["Name"].default_value = "out", "FLOAT_VECTOR", "out"
    tree.links.new(start.outputs[0], sink.inputs[0])
    tree.links.new(sink.outputs[0], end.inputs[0])
    return tree, next(i for i in sink.inputs if i.enabled and i.name == socket)


def script(obj, seconds=3600.0):
    """The object's mesh, moved in the browser by its own Geometry Nodes modifier, which must be the last in its
    stack."""
    graph = obj.modifiers[-1] if obj.modifiers else None
    if graph is None or graph.type != "NODES" or graph.node_group is None:
        raise ArsenalError(f"{obj.name} has no Geometry Nodes modifier at the end of its stack")
    compiled, shown = compile_tree(graph.node_group), graph.show_viewport
    graph.show_viewport = False
    try:
        mesh = evaluated_mesh(obj)
    finally:
        graph.show_viewport = shown
    name, points = nmtoken(obj.name), apply(np.linalg.inv(np.array(obj.matrix_world)), mesh.points)
    code = (
        "ecmascript:"
        + LIB_JS
        + "var F="
        + javascript(compiled)
        + ";function set_time(v){var o=new MFVec3f(),n=rest.length;"
        "for(var k=0;k<n;k++){var p=rest[k],q=F(p.x,p.y,p.z,k,v*seconds);o[k]=new SFVec3f(q[0],q[1],q[2]);}points=o;}"
    ).replace("\n", " ")
    fields = [
        el("field", name="set_time", type="SFFloat", accessType="inputOnly"),
        el("field", name="seconds", type="SFFloat", accessType="initializeOnly", value=nums([seconds])),
        el("field", name="rest", type="MFVec3f", accessType="initializeOnly", value=nums(points, 6)),
        el("field", name="points", type="MFVec3f", accessType="outputOnly"),
    ]
    corners = np.concatenate([mesh.triangles, np.full((len(mesh.triangles), 1), -1)], 1)
    faces = el(
        "IndexedFaceSet",
        [el("Coordinate", DEF=f"{name}_Points", point=nums(points, 6))],
        coordIndex=ints(corners),
        creaseAngle="3.14159",
        solid="false",
    )
    # the graph speaks Blender's axes, so its points stay in them, and the outer Transform stands the whole thing up in
    # X3D
    place, turn, size = obj.matrix_world.decompose()
    axis, angle = turn.to_axis_angle()
    shape = el("Shape", [appearance(material_of(obj)), faces], DEF=f"{name}_Shape")
    upright = el(
        "Transform",
        [el("Transform", [shape], translation=nums(place), rotation=nums((*axis, angle), 6), scale=nums(size))],
        DEF=f"{name}_Upright",
        rotation="1 0 0 -1.5707963",
    )
    return Fragment(
        name,
        [upright, clock(f"{name}_Clock", seconds), el("Script", fields, DEF=f"{name}_Graph", url=f'"{code}"')],
        [
            route(f"{name}_Clock", "fraction_changed", f"{name}_Graph", "set_time"),
            route(f"{name}_Graph", "points", f"{name}_Points", "point"),
        ],
        receipt={
            "tool": "gpu.script",
            "source": obj.name,
            "points": len(points),
            "nodes": compiled["nodes"],
            "operations": len(compiled["body"]),
        },
    )
