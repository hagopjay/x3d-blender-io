# SPDX-License-Identifier: GPL-3.0-or-later
"""Worlds to build. A mission is a goal and a contract; its stages are what the scripted builder plays when there is no
model.

The scripts are honest first drafts: each has a weakness of the kind people really leave in node graphs. The saboteur is
not told.
"""


def math(name, operation, *values, **more):
    """A Math node; numbers are set, 'node.Socket' texts are wired."""
    ops = [{"op": "add", "id": name, "type": "Math", "props": {"operation": operation, **more}}]
    for i, v in enumerate(values):
        ops.append(
            {"op": "link", "from": v, "to": f"{name}.{i}"}
            if isinstance(v, str)
            else {"op": "set", "id": name, "in": {str(i): v}}
        )
    return ops


def splice(name, operation, limit, on):
    """Clamp whatever feeds a socket now, without having to know what that is."""
    return {"op": "insert", "id": name, "type": "Math", "props": {"operation": operation}, "in": {"1": limit}, "on": on}


def wire(*pairs):
    return [{"op": "link", "from": a, "to": b} for a, b in pairs]


MEGACITY = {
    "id": "megacity",
    "title": "Megacity",
    "goal": "A city of at least a million towers on a 10 km plain: a downtown peak, streets, and glass that turns from amber to blue with height.",
    "contract": [
        {"rule": "finite"},
        {"rule": "instances", "min": 1_000_000, "max": 1_300_000, "at": "default"},
        {"rule": "instances", "min": 1_000, "max": 1_300_000},
        {"rule": "download", "max": 2_000},
        {"rule": "box", "half": [5200, 5200, 700]},
        {"rule": "ground", "depth": 1},
        {"rule": "overlap", "max": 0.05},
        {"rule": "scale", "min": 1.5, "max": 700},
    ],
    "camera": {"eye": [1050, -1500, 900], "look": [-40, 60, 0], "fov": 0.7},
    "stages": [
        {
            "say": "Lay a million lots on the plain and stand a block on each.",
            "ops": [
                {"op": "add", "id": "lots", "type": "MeshGrid", "in": {"Size X": 10000, "Size Y": 10000}},
                {"op": "add", "id": "block", "type": "MeshCube"},
                {"op": "add", "id": "stand", "type": "Transform", "in": {"Translation": [0, 0, 0.5]}},
                {"op": "add", "id": "place", "type": "InstanceOnPoints"},
                {"op": "add", "id": "size", "type": "CombineXYZ", "in": {"Z": 40}},
                *wire(
                    ("block.Mesh", "stand.Geometry"),
                    ("lots.Mesh", "place.Points"),
                    ("stand.Geometry", "place.Instance"),
                    ("size.Vector", "place.Scale"),
                    ("place.Instances", "out.Geometry"),
                ),
                {
                    "op": "param",
                    "name": "Blocks",
                    "type": "INT",
                    "min": 60,
                    "max": 1000,
                    "value": 1000,
                    "to": ["lots.Vertices X", "lots.Vertices Y"],
                },
                {"op": "param", "name": "Width", "min": 3, "max": 16, "value": 7, "to": ["size.X", "size.Y"]},
            ],
        },
        {
            "say": "Raise a skyline: noise decides each tower, a bell curve makes the downtown.",
            "ops": [
                {"op": "add", "id": "where", "type": "InputPosition"},
                {
                    "op": "add",
                    "id": "noise",
                    "type": "TexNoise",
                    "in": {"Scale": 0.011, "Detail": 6, "Roughness": 0.75},
                },
                {"op": "add", "id": "radius", "type": "VectorMath", "props": {"operation": "LENGTH"}},
                *wire(("where.Position", "noise.Vector"), ("where.Position", "radius.0")),
                *math("reach", "DIVIDE", "radius.Value", 900),
                *math("square", "MULTIPLY", "reach.Value", "reach.Value"),
                *math("minus", "MULTIPLY", "square.Value", -1),
                *math("bell", "EXPONENT", "minus.Value"),
                *math("rough", "POWER", "noise.0", 6),
                *math("suburb", "ADD", "bell.Value", 0.05),
                *math("mix", "MULTIPLY", "rough.Value", "suburb.Value"),
                *math("tall", "MULTIPLY", "mix.Value", 900),
                *wire(("tall.Value", "size.Z")),
                {"op": "param", "name": "Height", "min": 500, "max": 9000, "value": 4500, "to": ["tall.1"]},
            ],
        },
        {
            "say": "Cut streets: every sixth row and column of lots stays empty.",
            "ops": [
                {"op": "add", "id": "index", "type": "InputIndex"},
                {"op": "add", "id": "row", "type": "IntegerMath", "props": {"operation": "DIVIDE_FLOOR"}},
                {"op": "add", "id": "column", "type": "IntegerMath", "props": {"operation": "MODULO"}},
                {"op": "add", "id": "row6", "type": "IntegerMath", "props": {"operation": "MODULO"}, "in": {"1": 6}},
                {"op": "add", "id": "column6", "type": "IntegerMath", "props": {"operation": "MODULO"}, "in": {"1": 6}},
                {"op": "add", "id": "both", "type": "IntegerMath", "props": {"operation": "MULTIPLY"}},
                {
                    "op": "add",
                    "id": "built",
                    "type": "Compare",
                    "props": {"data_type": "INT", "operation": "GREATER_THAN"},
                },
                *wire(
                    ("index.Index", "row.0"),
                    ("index.Index", "column.0"),
                    ("in.Blocks", "row.1"),
                    ("in.Blocks", "column.1"),
                    ("row.0", "row6.0"),
                    ("column.0", "column6.0"),
                    ("row6.0", "both.0"),
                    ("column6.0", "both.1"),
                    ("both.0", "built.0"),
                    ("built.Result", "place.Selection"),
                ),
            ],
        },
        {
            "say": "Glaze the towers: amber low, blue high, stored per tower so a million of them still share one mesh.",
            "ops": [
                {
                    "op": "material",
                    "id": "glass",
                    "base": [0.5, 0.6, 0.8],
                    "metallic": 0.2,
                    "roughness": 0.35,
                    "glow": 0.12,
                    "tint": True,
                },
                {"op": "add", "id": "glaze", "type": "SetMaterial", "in": {"Material": "glass"}},
                *math("share", "DIVIDE", "tall.Value", 130),
                {
                    "op": "add",
                    "id": "tint",
                    "type": "Mix",
                    "props": {"data_type": "RGBA"},
                    "in": {"A": [0.80, 0.26, 0.05, 1], "B": [0.03, 0.24, 0.80, 1]},
                },
                {
                    "op": "add",
                    "id": "paint",
                    "type": "StoreNamedAttribute",
                    "props": {"data_type": "FLOAT_COLOR", "domain": "INSTANCE"},
                    "in": {"Name": "Color"},
                },
                {"op": "unlink", "to": "place.Instance"},
                *wire(
                    ("stand.Geometry", "glaze.Geometry"),
                    ("glaze.Geometry", "place.Instance"),
                    ("share.Value", "tint.Factor"),
                    ("place.Instances", "paint.Geometry"),
                    ("tint.Result", "paint.Value"),
                    ("paint.Geometry", "out.Geometry"),
                ),
            ],
        },
    ],
    "repairs": {
        "overlap": [
            {
                "say": "Width ignored the lot it stands on. It now stops at 80% of the distance between lots, whatever the block count.",
                "ops": [
                    *math("pitch", "DIVIDE", 8000, "in.Blocks"),
                    *math("fits", "MINIMUM", "in.Width", "pitch.Value"),
                    *wire(("fits.Value", "size.X"), ("fits.Value", "size.Y")),
                ],
            }
        ],
        "scale": [
            {
                "say": "Quiet noise made towers with no height. Nothing is lower than one storey now.",
                "ops": [splice("storey", "MAXIMUM", 3.5, "size.Z")],
            }
        ],
        "box": [
            {
                "say": "Height times noise could pass the ceiling. A cap keeps every tower under it.",
                "ops": [splice("cap", "MINIMUM", 640, "size.Z")],
            }
        ],
        "instances": [
            {
                "say": "The streets took a third of the lots. More, smaller blocks bring the city back over a million.",
                "ops": [
                    {"op": "param", "name": "Blocks", "type": "INT", "min": 60, "max": 1250, "value": 1250},
                    {"op": "param", "name": "Width", "min": 3, "max": 16, "value": 6},
                ],
            }
        ],
    },
}


GALAXY = {
    "id": "galaxy",
    "title": "Spiral galaxy",
    "goal": "A million stars in a spiral disc two kilometres across, with a hot core and blue arms, that can be wound tighter without falling apart.",
    "contract": [
        {"rule": "finite"},
        {"rule": "instances", "min": 1_000_000, "max": 1_200_000, "at": "default"},
        {"rule": "instances", "min": 10_000, "max": 1_200_000},
        {"rule": "download", "max": 500},
        {"rule": "box", "half": [1100, 1100, 260]},
        {"rule": "scale", "min": 0.05, "max": 9},
        {"rule": "variety", "min": 0.2},
    ],
    "camera": {"eye": [0, -1500, 900], "look": [0, 0, -60], "fov": 0.75},
    "stages": [
        {
            "say": "Scatter a million stars over a disc, evenly by area.",
            "ops": [
                {"op": "add", "id": "stars", "type": "Points"},
                {"op": "add", "id": "star", "type": "MeshIcoSphere", "in": {"Radius": 1, "Subdivisions": 1}},
                {"op": "add", "id": "place", "type": "InstanceOnPoints"},
                {"op": "add", "id": "out_r", "type": "RandomValue", "in": {"Seed": 1}},
                {"op": "add", "id": "turn", "type": "RandomValue", "in": {"Seed": 2, "Max": 6.283185}},
                {"op": "add", "id": "lift", "type": "RandomValue", "in": {"Seed": 3, "Min": -1, "Max": 1}},
                {"op": "add", "id": "big", "type": "RandomValue", "in": {"Seed": 4, "Min": 0.25, "Max": 1.0}},
                *math("root", "SQRT", "out_r.Value"),
                *math("r", "MULTIPLY", "root.Value", 1000),
                *math("cos", "COSINE", "turn.Value"),
                *math("sin", "SINE", "turn.Value"),
                *math("x", "MULTIPLY", "r.Value", "cos.Value"),
                *math("y", "MULTIPLY", "r.Value", "sin.Value"),
                *math("z", "MULTIPLY", "lift.Value", 40),
                {"op": "add", "id": "at", "type": "CombineXYZ"},
                *wire(
                    ("x.Value", "at.X"),
                    ("y.Value", "at.Y"),
                    ("z.Value", "at.Z"),
                    ("at.Vector", "stars.Position"),
                    ("stars.Points", "place.Points"),
                    ("star.Mesh", "place.Instance"),
                    ("big.Value", "place.Scale"),
                    ("place.Instances", "out.Geometry"),
                ),
                {
                    "op": "param",
                    "name": "Stars",
                    "type": "INT",
                    "min": 20000,
                    "max": 1000000,
                    "value": 1000000,
                    "to": ["stars.Count"],
                },
                {"op": "param", "name": "Thickness", "min": 5, "max": 400, "value": 40, "to": ["z.1"]},
            ],
        },
        {
            "say": "Wind the disc into arms: each star joins an arm, and the arm turns with distance.",
            "ops": [
                {"op": "add", "id": "arm", "type": "RandomValue", "in": {"Seed": 5}},
                *math("which", "MULTIPLY", "arm.Value", 4),
                *math("whole", "FLOOR", "which.Value"),
                *math("slot", "DIVIDE", "whole.Value", 4),
                *math("angle", "MULTIPLY", "slot.Value", 6.283185),
                *math("wind", "MULTIPLY", "root.Value", 5),
                {"op": "add", "id": "stray", "type": "RandomValue", "in": {"Seed": 6, "Min": -1, "Max": 1}},
                *math("cubed", "POWER", "stray.Value", 3),
                *math("loose", "MULTIPLY", "cubed.Value", 0.9),
                *math("a1", "ADD", "angle.Value", "wind.Value"),
                *math("a2", "ADD", "a1.Value", "loose.Value"),
                *wire(("a2.Value", "cos.0"), ("a2.Value", "sin.0")),
                {
                    "op": "param",
                    "name": "Arms",
                    "type": "INT",
                    "min": 1,
                    "max": 8,
                    "value": 3,
                    "to": ["which.1", "slot.1"],
                },
                {"op": "param", "name": "Winding", "min": 0, "max": 14, "value": 5, "to": ["wind.1"]},
            ],
        },
        {
            "say": "Let the stars grow towards the core and heat up there.",
            "ops": [
                *math("core", "SUBTRACT", 1.0, "root.Value"),
                *math("swell", "MULTIPLY", "core.Value", 3),
                *math("body", "MULTIPLY", "big.Value", "swell.Value"),
                *wire(("body.Value", "place.Scale")),
                {"op": "param", "name": "Glow", "min": 0.5, "max": 12, "value": 1.8, "to": ["swell.1"]},
                {"op": "material", "id": "sun", "base": [1, 1, 1], "roughness": 1, "glow": 1, "tint": True},
                {"op": "add", "id": "light", "type": "SetMaterial", "in": {"Material": "sun"}},
                {
                    "op": "add",
                    "id": "tint",
                    "type": "Mix",
                    "props": {"data_type": "RGBA"},
                    "in": {"A": [1.0, 0.72, 0.36, 1], "B": [0.22, 0.42, 1.0, 1]},
                },
                {
                    "op": "add",
                    "id": "paint",
                    "type": "StoreNamedAttribute",
                    "props": {"data_type": "FLOAT_COLOR", "domain": "INSTANCE"},
                    "in": {"Name": "Color"},
                },
                {"op": "unlink", "to": "place.Instance"},
                {
                    "op": "add",
                    "id": "keep",
                    "type": "StoreNamedAttribute",
                    "props": {"data_type": "FLOAT", "domain": "POINT"},
                    "in": {"Name": "far"},
                },
                {
                    "op": "add",
                    "id": "far",
                    "type": "InputNamedAttribute",
                    "props": {"data_type": "FLOAT"},
                    "in": {"Name": "far"},
                },
                {"op": "unlink", "to": "place.Points"},
                *wire(
                    ("stars.Points", "keep.Geometry"),
                    ("root.Value", "keep.Value"),
                    ("keep.Geometry", "place.Points"),
                    ("far.Attribute", "tint.Factor"),
                    ("star.Mesh", "light.Geometry"),
                    ("light.Geometry", "place.Instance"),
                    ("place.Instances", "paint.Geometry"),
                    ("tint.Result", "paint.Value"),
                    ("paint.Geometry", "out.Geometry"),
                ),
            ],
        },
    ],
    "repairs": {
        "scale": [
            {
                "say": "Stars at the rim shrank to nothing and a strong glow made giants. Size now has a floor and a ceiling.",
                "ops": [
                    *math("floor", "MAXIMUM", "body.Value", 0.2),
                    *math("ceiling", "MINIMUM", "floor.Value", 6),
                    *wire(("ceiling.Value", "place.Scale")),
                ],
            }
        ]
    },
}


MEADOW = {
    "id": "meadow",
    "title": "Endless meadow",
    "goal": "Rolling hills covered in hundreds of thousands of blades of grass that lean, vary and never blow the budget when someone turns density up.",
    "contract": [
        {"rule": "finite"},
        {"rule": "instances", "min": 200_000, "max": 900_000, "at": "default"},
        {"rule": "instances", "min": 5_000, "max": 900_000},
        {"rule": "download", "max": 60_000},
        {"rule": "box", "half": [110, 110, 40]},
        {"rule": "scale", "min": 0.05, "max": 5},
    ],
    "camera": {"eye": [35, -70, 22], "look": [0, 0, 1], "fov": 0.7},
    "stages": [
        {
            "say": "Shape hills from noise.",
            "ops": [
                {
                    "op": "add",
                    "id": "field",
                    "type": "MeshGrid",
                    "in": {"Size X": 200, "Size Y": 200, "Vertices X": 150, "Vertices Y": 150},
                },
                {"op": "add", "id": "noise", "type": "TexNoise", "in": {"Scale": 0.02, "Detail": 4}},
                *math("hill", "MULTIPLY", "noise.0", 12),
                {"op": "add", "id": "up", "type": "CombineXYZ"},
                {"op": "add", "id": "raise", "type": "SetPosition"},
                {"op": "add", "id": "all", "type": "JoinGeometry"},
                {"op": "add", "id": "spread", "type": "DistributePointsOnFaces", "in": {"Density": 10}},
                {
                    "op": "add",
                    "id": "blade",
                    "type": "MeshCone",
                    "in": {"Vertices": 3, "Radius Bottom": 0.03, "Depth": 0.6},
                },
                {"op": "add", "id": "place", "type": "InstanceOnPoints"},
                {"op": "add", "id": "tall", "type": "RandomValue", "in": {"Min": 0.5, "Max": 1.6}},
                *wire(
                    ("hill.Value", "up.Z"),
                    ("field.Mesh", "raise.Geometry"),
                    ("up.Vector", "raise.Offset"),
                    ("raise.Geometry", "spread.Mesh"),
                    ("spread.Points", "place.Points"),
                    ("blade.Mesh", "place.Instance"),
                    ("tall.Value", "place.Scale"),
                    ("raise.Geometry", "all.Geometry"),
                    ("place.Instances", "all.Geometry"),
                    ("all.Geometry", "out.Geometry"),
                ),
                {"op": "param", "name": "Density", "min": 0.5, "max": 60, "value": 10, "to": ["spread.Density"]},
                {"op": "param", "name": "Hills", "min": 0, "max": 60, "value": 12, "to": ["hill.1"]},
            ],
        },
        {
            "say": "Paint every blade its own green.",
            "ops": [
                {"op": "material", "id": "soil", "base": [0.10, 0.16, 0.05], "roughness": 0.95},
                {"op": "material", "id": "grass", "base": [0.3, 0.6, 0.15], "roughness": 0.7, "tint": True},
                {"op": "add", "id": "ground", "type": "SetMaterial", "in": {"Material": "soil"}},
                {"op": "add", "id": "green", "type": "SetMaterial", "in": {"Material": "grass"}},
                {"op": "add", "id": "hue", "type": "RandomValue", "in": {"Seed": 9}},
                {
                    "op": "add",
                    "id": "tint",
                    "type": "Mix",
                    "props": {"data_type": "RGBA"},
                    "in": {"A": [0.12, 0.42, 0.08, 1], "B": [0.62, 0.72, 0.18, 1]},
                },
                {
                    "op": "add",
                    "id": "paint",
                    "type": "StoreNamedAttribute",
                    "props": {"data_type": "FLOAT_COLOR", "domain": "INSTANCE"},
                    "in": {"Name": "Color"},
                },
                {"op": "unlink", "to": "all.Geometry"},
                {"op": "unlink", "to": "place.Instance"},
                *wire(
                    ("raise.Geometry", "ground.Geometry"),
                    ("ground.Geometry", "all.Geometry"),
                    ("blade.Mesh", "green.Geometry"),
                    ("green.Geometry", "place.Instance"),
                    ("place.Instances", "paint.Geometry"),
                    ("hue.Value", "tint.Factor"),
                    ("tint.Result", "paint.Value"),
                    ("paint.Geometry", "all.Geometry"),
                ),
            ],
        },
    ],
    "repairs": {
        "instances": [
            {
                "say": "Density had no idea of the area. The blade count is now capped, however far the slider goes.",
                "ops": [*math("budget", "MINIMUM", "in.Density", 19), *wire(("budget.Value", "spread.Density"))],
            }
        ]
    },
}


MISSIONS = {m["id"]: m for m in (MEGACITY, GALAXY, MEADOW)}
