# SPDX-License-Identifier: GPL-3.0-or-later
"""The one-call export mends every loss it finds and leaves the scene untouched; sky faces join; films play."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import look, reel  # noqa: E402
from x3d_arsenal.core import World, evaluated_mesh, principled  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def fresh():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.world = bpy.data.worlds.new("World")


def state():
    """Everything a user would notice: which objects, data and materials exist, and what is visible, selected and
    assigned."""
    return json.dumps(
        [
            [
                o.name,
                o.data.name if o.data else "",
                o.hide_viewport,
                o.hide_render,
                o.select_get(),
                sorted(o.keys()),
                [s.material.name if s.material else "" for s in o.material_slots],
            ]
            for o in bpy.context.scene.objects
        ]
        + [sorted(b.name for b in c) for c in (bpy.data.meshes, bpy.data.materials, bpy.data.lights, bpy.data.images)]
    )


def pixels(path):
    img = bpy.data.images.load(path)
    out = np.empty(len(img.pixels), np.float32)
    img.pixels.foreach_get(out)
    out = out.reshape(img.size[1], img.size[0], -1)[::-1]
    bpy.data.images.remove(img)
    return out


@unittest.skipUnless(os.environ.get("X3D_EXPORTER"), "set X3D_EXPORTER")
class Export(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.environ["X3D_EXPORTER"])
        import source as exporter

        exporter.register()

    def test_everything_a_plain_export_loses(self):
        fresh()
        scene = bpy.context.scene
        scene.frame_end = 24
        bpy.ops.mesh.primitive_uv_sphere_add(location=(-3, 0, 1))
        glass = bpy.context.object
        glass.name = "Glass"
        m = bpy.data.materials.new("Glass")
        m.use_nodes = True
        principled(m).inputs["Transmission Weight"].default_value = 1
        glass.data.materials.append(m)
        glass["serial"], glass["mass"] = "A-7", 2.5
        bpy.ops.mesh.primitive_cube_add(location=(0, 0, 1))
        marble = bpy.context.object
        marble.name = "Marble"
        n = bpy.data.materials.new("Marble")
        n.use_nodes = True
        noise = n.node_tree.nodes.new("ShaderNodeTexNoise")
        noise.inputs["Scale"].default_value = 4
        n.node_tree.links.new(noise.outputs["Color"], principled(n).inputs["Base Color"])
        marble.data.materials.append(n)
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=16, y_subdivisions=16, location=(3, 0, 1))
        flag = bpy.context.object
        flag.name = "Flag"
        flag.modifiers.new("Wave", "WAVE")
        bpy.ops.surface.primitive_nurbs_surface_torus_add(location=(0, 3, 1))
        bpy.ops.object.light_add(type="AREA", location=(0, 0, 5))
        bpy.context.object.data.energy = 300
        before = state()
        path = os.path.join(OUT, "mended.x3d")
        report = look.export(path, size=128)
        print(
            "\n"
            + "\n".join(
                f"  {r['object']}: {r['finding']} -> {r['mend']} {'ok' if r['done'] else r['why']}" for r in report
            )
        )
        self.assertEqual(state(), before)
        self.assertTrue(all(r["done"] for r in report))
        self.assertEqual({r["mend"] for r in report}, {"glass", "metadata", "bake", "deform", "nurbs", "spot"})
        root = ET.parse(path).getroot()
        for tag in ("CoordinateInterpolator", "NurbsPatchSurface", "SpotLight", "MetadataSet"):
            self.assertIsNotNone(root.find(f".//{tag}"), tag)
        self.assertIsNone(root.find(".//DirectionalLight"))
        self.assertTrue(any(float(e.get("transparency", 0)) > 0.5 for e in root.iter("PhysicalMaterial")))
        urls = " ".join(e.get("url", "") for e in root.iter("ImageTexture"))
        self.assertIn("Marble_Baked_base.png", urls)
        self.assertGreater(pixels(os.path.join(OUT, "Marble_Baked_base.png"))[..., :3].std(), 0.02)
        plain = os.path.join(OUT, "plain.x3d")  # the control: these really are lost without us
        bpy.ops.export_scene.x3d(filepath=plain, x3d_version="X3D40", use_selection=False)
        lost = ET.parse(plain).getroot()
        self.assertTrue(
            all(
                lost.find(f".//{t}") is None
                for t in ("CoordinateInterpolator", "NurbsPatchSurface", "SpotLight", "MetadataSet")
            )
        )


class Pictures(unittest.TestCase):
    def test_sky_faces_join(self):
        fresh()
        tree = bpy.context.scene.world.node_tree
        if tree is None:
            bpy.context.scene.world.use_nodes = True
            tree = bpy.context.scene.world.node_tree
        # colour = direction, so any wrong face, flip or turn shows as a jump at an edge
        coordinates, half = tree.nodes.new("ShaderNodeTexCoord"), tree.nodes.new("ShaderNodeVectorMath")
        half.operation, half.inputs[1].default_value, half.inputs[2].default_value = (
            "MULTIPLY_ADD",
            (0.5,) * 3,
            (0.5,) * 3,
        )
        tree.links.new(coordinates.outputs["Generated"], half.inputs[0])
        tree.links.new(half.outputs[0], next(n for n in tree.nodes if n.type == "BACKGROUND").inputs["Color"])
        bpy.context.scene.view_settings.view_transform = "Raw"
        f = reel.sky(OUT, "Compass", size=64, samples=1)
        p = {k: pixels(os.path.join(OUT, f"Compass_{k}.png"))[..., :3] for k in reel.FACES}
        for face, (direction, _) in reel.FACES.items():  # the centre shows the direction it should
            x, y, z = direction
            np.testing.assert_allclose(
                p[face][31:33, 31:33].mean((0, 1)), np.array([x, -z, y]) * 0.5 + 0.5, atol=0.03, err_msg=face
            )
        seams = [
            (p["front"][:, -1], p["right"][:, 0]),
            (p["right"][:, -1], p["back"][:, 0]),
            (p["back"][:, -1], p["left"][:, 0]),
            (p["left"][:, -1], p["front"][:, 0]),
            (p["top"][-1], p["front"][0]),
            (p["bottom"][0], p["front"][-1]),
        ]
        self.assertLess(max(np.abs(a - b).max() for a, b in seams), 0.04)
        World("Compass").add(f).save(os.path.join(OUT, "sky.x3d"))

    def test_film(self):
        fresh()
        frames = []
        for i in range(24):
            img = bpy.data.images.new("f", 160, 90)
            img.pixels.foreach_set(np.tile(np.array([i / 23, 0.2, 1 - i / 23, 1], np.float32), 160 * 90))
            img.filepath_raw, img.file_format = os.path.join(OUT, f"f{i:03}.png"), "PNG"
            img.save()
            frames.append(img.filepath_raw)
        path = os.path.join(OUT, "film.mp4")
        r = reel.movie([frames[:12], frames[12:]], path, 160, 90, fps=24)
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-count_frames",
                "-select_streams",
                "v",
                "-show_entries",
                "stream=codec_name,nb_read_frames",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(probe, "h264,24")
        self.assertEqual((r["frames"], len(bpy.data.scenes)), (24, 1))
        World("Screen").add(reel.screen(path)).save(os.path.join(OUT, "screen.x3d"))

    def test_impostor(self):
        fresh()
        bpy.ops.object.light_add(type="SUN", rotation=(0.6, 0.3, 0))
        bpy.context.object.data.energy = 3
        bpy.ops.mesh.primitive_monkey_add(location=(2, 0, 1))
        obj = bpy.context.object
        f = reel.impostor(obj, OUT, size=128, samples=4)
        a = pixels(os.path.join(OUT, f.receipt["file"]))
        rows, cols = np.nonzero(a[..., 3] > 0.5)
        seen = np.ptp(cols) / 128 * f.receipt["size_m"], np.ptp(rows) / 128 * f.receipt["size_m"]
        size = np.ptp(evaluated_mesh(obj).points, axis=0)
        np.testing.assert_allclose(seen, (size[0], size[2]), atol=0.06)  # life-size on its card
        World("Far").add(f).save(os.path.join(OUT, "impostor.x3d"))


if __name__ == "__main__":
    unittest.main()
