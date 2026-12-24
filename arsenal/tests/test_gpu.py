# SPDX-License-Identifier: GPL-3.0-or-later
"""The same graph in Blender, in JavaScript and in WebGPU gives the same points. Random graphs look for the
disagreement."""

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import gpu  # noqa: E402
from x3d_arsenal.core import ArsenalError, World  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")
TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "compute.cjs")
POINTS = np.random.default_rng(5).uniform(-2, 2, (600, 3)).astype("f4")


def in_javascript(compiled, points, t):
    code = f"{gpu.LIB_JS};const F={gpu.javascript(compiled)};const P={json.dumps(points.tolist())};console.log(JSON.stringify(P.map((p,i)=>F(...p,i,{t}))))"
    path = os.path.join(OUT, "field.js")
    with open(path, "w") as f:
        f.write(code)
    text = subprocess.run(["node", path], capture_output=True, text=True, check=True).stdout.replace("null", "NaN")
    return np.array(json.loads(text), float)


def wave(name="Wave"):
    """z = 0.3 sin(3 x + 2 t) + noise, the kind of graph a designer makes in a minute."""
    tree, sink = gpu.field_tree(name)
    new, link = tree.nodes.new, tree.links.new
    where, time, apart, join = (
        new(k)
        for k in (
            "GeometryNodeInputPosition",
            "GeometryNodeInputSceneTime",
            "ShaderNodeSeparateXYZ",
            "ShaderNodeCombineXYZ",
        )
    )
    phase, sine, tall, rough, add = (new("ShaderNodeMath") for _ in range(5))
    noise = new("ShaderNodeTexNoise")
    phase.operation, sine.operation, tall.operation, rough.operation = "MULTIPLY_ADD", "SINE", "MULTIPLY", "MULTIPLY"
    link(where.outputs[0], apart.inputs[0])
    link(time.outputs["Seconds"], phase.inputs[0])
    phase.inputs[1].default_value = 2
    link(apart.outputs["X"], phase.inputs[2])
    link(phase.outputs[0], sine.inputs[0])
    link(sine.outputs[0], tall.inputs[0])
    tall.inputs[1].default_value = 0.3
    link(noise.outputs[0], rough.inputs[0])
    rough.inputs[1].default_value = 0.2
    link(tall.outputs[0], add.inputs[0])
    link(rough.outputs[0], add.inputs[1])
    for axis in "XY":
        link(apart.outputs[axis], join.inputs[axis])
    link(add.outputs[0], join.inputs["Z"])
    link(join.outputs[0], sink)
    return tree


def fuzz(seed, size=12):
    """Every node takes its inputs from any earlier node or keeps a random constant."""
    dice = random.Random(seed)
    tree, sink = gpu.field_tree(f"fuzz{seed}", position=False)
    where, apart = tree.nodes.new("GeometryNodeInputPosition"), tree.nodes.new("ShaderNodeSeparateXYZ")
    tree.links.new(where.outputs[0], apart.inputs[0])
    made = [where.outputs[0], *apart.outputs]
    steep = {
        "POWER",
        "EXPONENT",
        "TANGENT",
        "SINH",
        "COSH",
        "LOGARITHM",
        "DIVIDE",
        "INVERSE_SQRT",
        "DEGREES",
        "REFRACT",
        "PROJECT",
    }
    for _ in range(size):
        if dice.random() < 0.6:
            n = tree.nodes.new("ShaderNodeMath")
            n.operation = dice.choice(sorted(set(gpu.MATH) - steep))
        else:
            n = tree.nodes.new("ShaderNodeVectorMath")
            n.operation = dice.choice(
                [
                    "ADD",
                    "SUBTRACT",
                    "MULTIPLY",
                    "DOT_PRODUCT",
                    "LENGTH",
                    "DISTANCE",
                    "SCALE",
                    "NORMALIZE",
                    "CROSS_PRODUCT",
                    "REFLECT",
                    "FACEFORWARD",
                    "SINE",
                    "FRACTION",
                    "WRAP",
                    "MINIMUM",
                ]
            )
        for i in (i for i in n.inputs if i.enabled):
            if dice.random() < 0.75:
                tree.links.new(dice.choice(made), i)
            elif i.type == "VECTOR":
                i.default_value = [round(dice.uniform(-2, 2), 3) for _ in range(3)]
            else:
                i.default_value = round(dice.uniform(-2, 2), 3)
        made += [o for o in n.outputs if o.enabled]
    tree.links.new(made[-1], sink)
    return tree


class Gpu(unittest.TestCase):
    def close(self, a, b, share=0.985, tolerance=2e-3):
        """A step function may land on the other side of its step in 64 bits, so a few points may differ; most may
        not."""
        error = np.abs(a - b).max(1) / np.maximum(1, np.abs(a).max(1))
        self.assertGreaterEqual((error < tolerance).mean(), share, f"median {np.median(error)}, worst {error.max()}")

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_javascript(self):
        tree = wave()
        for t in (0, 1.75):
            blender, browser = gpu.evaluate(tree, POINTS, t), in_javascript(gpu.compile_tree(tree), POINTS, t)
            self.assertLess(np.abs(blender - browser).max(), 1e-5)
        self.assertGreater(np.abs(blender - gpu.evaluate(tree, POINTS, 0)).max(), 0.1)  # time does move it
        for seed in range(30):
            with self.subTest(seed):
                tree = fuzz(seed)
                self.close(gpu.evaluate(tree, POINTS), in_javascript(gpu.compile_tree(tree), POINTS, 0))

    @unittest.skipUnless(
        os.environ.get("ARSENAL_WEBGPU"), "set ARSENAL_WEBGPU=1 with Playwright and Chromium installed"
    )
    def test_webgpu(self):
        POINTS.tofile(os.path.join(OUT, "p.f32"))
        for tree, t in ((wave("Wave2"), 1.75), (fuzz(3), 0), (fuzz(11), 0)):
            with open(os.path.join(OUT, "s.wgsl"), "w") as f:
                f.write(gpu.wgsl(gpu.compile_tree(tree)))
            run = subprocess.run(
                [
                    "node",
                    TOOL,
                    *(os.path.join(OUT, n) for n in ("s.wgsl", "p.f32")),
                    str(t),
                    os.path.join(OUT, "q.f32"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.close(gpu.evaluate(tree, POINTS, t), np.fromfile(os.path.join(OUT, "q.f32"), "f4").reshape(-1, 3))

    def test_script(self):
        bpy.ops.mesh.primitive_grid_add(
            x_subdivisions=24, y_subdivisions=24, size=4, location=(1, 2, 3), rotation=(0.2, 0, 0.4)
        )
        sea = bpy.context.object
        with self.assertRaises(ArsenalError):
            gpu.script(sea)
        sea.modifiers.new("Sea", "NODES").node_group = wave("Sea")
        f = gpu.script(sea)
        self.assertEqual(f.receipt["points"], 625)
        World("Sea").add(f).save(os.path.join(OUT, "sea.x3d"))
        lost = gpu.field_tree("Lost")
        lost[0].links.new(lost[0].nodes.new("ShaderNodeTexVoronoi").outputs["Distance"], lost[1])
        with self.assertRaisesRegex(ArsenalError, "ShaderNodeTexVoronoi"):
            gpu.compile_tree(lost[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
