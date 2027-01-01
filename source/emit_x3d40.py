# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""IR -> X3D 4.0 XML emitter.

Pure Python, no ``bpy``. Nodes are written with DEF on first use and USE on
every later use, so repeated meshes and materials are shared instead of
duplicated.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import struct
from dataclasses import dataclass, replace
from itertools import chain
from xml.sax.saxutils import escape, quoteattr

try:
    from .extract import display_colour
    from .interaction import tour_timeline
    from .ir import IRMetadata, IRScene
    from .splat_gltf import splat_glb_bytes
    from .splat_io import sh0_to_rgb
    from .physics_export import physics_xml
except ImportError:  # pragma: no cover - standalone test fallback
    from extract import display_colour
    from interaction import tour_timeline
    from ir import IRMetadata, IRScene
    from splat_gltf import splat_glb_bytes
    from splat_io import sh0_to_rgb
    from physics_export import physics_xml

# The head meta name of the loss receipt's line (receipt.RECEIPT_META; tests/test_receipt.py checks they agree).
RECEIPT_META = "x3d-blender-io.receipt"


def _safe_name(name: str, fallback: str = "Node") -> str:
    clean = []
    for index, char in enumerate(name or fallback):
        if char.isalnum() or char == "_":
            clean.append(char)
        else:
            clean.append("_")
        if index == 0 and clean[-1].isdigit():
            clean[-1] = "_"
    return "".join(clean) or fallback


_NMTOKEN_BAD = re.compile(r"[^\w.:-]")


def _nmtoken(name: str, fallback: str = "Node") -> str:
    """An xs:NMTOKEN value (HAnim ``name`` fields): whitespace and other illegal characters become "_"."""
    return _NMTOKEN_BAD.sub("_", (name or "").strip()) or fallback


class _Carried:
    """The carried XML of a scene, checked once before anything is named: every DEF in it is reserved (so the writer's
    own names avoid them), and an item that USEs a name no carried item DEFs (it would dangle) is left out. A carried
    node under a USE'd Transform comes once per copy: the first copy is written, a later one becomes a USE of its DEF."""

    def __init__(self, ir_scene, defs, diagnostics):
        import xml.etree.ElementTree as ElementTree
        self.ok, self.written = {}, set()
        texts = [x for instance in ir_scene.iter_instances() for x in instance.carried] + list(ir_scene.carried_root)
        parsed = {}
        for text in texts:
            try:
                parsed[text] = ElementTree.fromstring(text)
            except ElementTree.ParseError:
                diagnostics.append("A carried node is not well-formed XML; left out.")
        named = {e.get("DEF") for root in parsed.values() for e in root.iter() if e.get("DEF")}
        for text, root in parsed.items():
            missing = {e.get("USE") for e in root.iter() if e.get("USE")} - named
            if missing:
                diagnostics.append(f"Carried {root.tag} uses {', '.join(sorted(missing))}, which no carried node defines; "
                                   "left out (it would dangle).")
                continue
            self.ok[text] = (root.tag, root.get("DEF"), {e.get("DEF") for e in root.iter() if e.get("DEF")})
        for name in named:
            defs.reserve(name)
        self.routes = [r for r in getattr(ir_scene, "carried_routes", []) if all(
            end in named for end in re.findall(r'(?:fromNode|toNode)="([^"]*)"', r))]

    def yield_to(self, nodes_xml, routes_xml):
        """The behaviour graph keeps some scene nodes in place itself (a ROUTE's end it has no Blender object for) and
        writes their ROUTEs: those are not written a second time from the carried copy."""
        taken = set(re.findall(r'\bDEF="([^"]+)"', nodes_xml))
        self.ok = {text: info for text, info in self.ok.items() if not (info[1] and info[1] in taken)}
        ends = re.compile(r'fromNode="([^"]*)"\s+fromField="([^"]*)"\s+toNode="([^"]*)"\s+toField="([^"]*)"')
        written = set(ends.findall(routes_xml))
        self.routes = [r for r in self.routes if not set(ends.findall(r)) & written]

    def xml(self, texts, indent):
        out = []
        for text in texts:
            if text not in self.ok:
                continue
            tag, top_def, its_defs = self.ok[text]
            if its_defs & self.written:
                if top_def and top_def in self.written:
                    out.append(f'{indent}<{tag} USE="{top_def}" />\n')
                continue
            self.written |= its_defs
            out.append(f"{indent}{text}\n")
        return "".join(out)


class _DefNames:
    """Allocate unique DEF names per IR object key and track first use."""

    def __init__(self):
        self._by_key: dict[tuple[str, str], str] = {}
        self._used: set[str] = set()
        self.emitted: set[tuple[str, str]] = set()
        self._sidecars: dict[str, str] = {}      # sidecar file name -> sha256 of its bytes

    def get(self, kind: str, key: str, prefix: str, label: str | None = None) -> str:
        """The DEF for ``key`` of ``kind``, made from ``label`` (default ``key``) and unique in the file."""
        lookup = (kind, key)
        name = self._by_key.get(lookup)
        if name is None:
            base = f"{prefix}{_safe_name(label if label is not None else key, kind)}"
            name = base
            counter = 1
            while name in self._used:
                counter += 1
                name = f"{base}_{counter}"
            self._used.add(name)
            self._by_key[lookup] = name
        return name

    def sidecar(self, wanted: str, digest: str) -> str:
        """The file name for sidecar bytes with this ``digest``: ``wanted`` when it is free or already holds the same
        bytes, else ``wanted`` with the digest's first characters before the extension. Two different contents never get
        one name (mesh names ``A B`` and ``A_B`` both sanitise to ``A_B``)."""
        stem, dot, extension = wanted.partition(".")
        name, length = wanted, 8
        while self._sidecars.get(name, digest) != digest:
            name = f"{stem}_{digest[:length]}{dot}{extension}"
            length += 4
        self._sidecars[name] = digest
        return name

    def reserve(self, name: str) -> None:
        """A name written as it is (a carried node's DEF): the writer's own names avoid it."""
        self._used.add(name)

    def first_use(self, kind: str, key: str) -> bool:
        lookup = (kind, key)
        if lookup in self.emitted:
            return False
        self.emitted.add(lookup)
        return True


_NONFINITE = {"count": 0}


def _finite(value) -> float:
    """``value`` as a float; NaN and infinity become 0 (X3D has no such literal, and "nan" makes the file invalid).
    The count is read by ``nonfinite_count`` so the exporter can warn that data was replaced."""
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        _NONFINITE["count"] += 1
        return 0.0
    return value


def nonfinite_count() -> int:
    """How many NaN or infinite numbers were written as 0 since the process started."""
    return _NONFINITE["count"]


def _fmt(value: float) -> str:
    return "%.6f" % _finite(value)


def _fmt_weight(value: float) -> str:
    """A skin weight, 0 to 1, to a ten-thousandth and without trailing zeros: a crowd repeats every body's weights once
    per person, so they are a good part of its file."""
    return f"{value:.4f}".rstrip("0").rstrip(".") or "0"


def _fmt_short(value: float) -> str:
    """Six decimals with the trailing zeros dropped: the interpolator arrays dominate an animated file's size."""
    text = ("%.6f" % _finite(value)).rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _fmt2(values):
    return "%.6f %.6f" % tuple(_finite(v) for v in values[:2])


def _fmt3(values):
    return "%.6f %.6f %.6f" % tuple(_finite(v) for v in values[:3])


def _fmt_length(value: float) -> str:
    """A translation or scale component: six decimals as before, but significant digits below 1e-3, where six
    decimals kept too few digits or printed 0 (a scale of 1.057e-16, one unit = one light-year, became
    "0.000000"; a molecule built in metres lost every atom position)."""
    value = _finite(value)
    if value != 0.0 and abs(value) < 1e-3:
        return "%.9g" % value
    return "%.6f" % value


def _fmt3_length(values):
    return " ".join(_fmt_length(float(value)) for value in values[:3])


def _fmt_points(points):
    """Coordinate points: lengths, so below 1e-3 they keep significant digits (a 3e-7 mesh was written as zeros)."""
    return " ".join(_fmt3_length(point) for point in points)


def _fmt_short_length(value: float) -> str:
    """``_fmt_short`` for a length: trailing zeros dropped, significant digits below 1e-3."""
    value = _finite(value)
    if value != 0.0 and abs(value) < 1e-3:
        return "%.9g" % value
    return _fmt_short(value)


def _sfcolor(values):
    """Fit an RGB triple into the SFColor range [0, 1] that the X3D 4.0 XSD enforces.

    Blender multiplies Emission Color by Emission Strength, so an emissive
    material routinely carries channels above 1. X3D 4.0 has no emissive
    strength field, so channels above 1 are scaled down together, which keeps
    the hue and drops only the intensity. Negative channels clip to 0.
    """
    rgb = [max(0.0, float(channel)) for channel in values[:3]]
    peak = max(rgb)
    if peak > 1.0:
        rgb = [channel / peak for channel in rgb]
    return tuple(rgb)


def _fmt4(values):
    return "%.6f %.6f %.6f %.6f" % tuple(_finite(v) for v in values[:4])


def _unit_rgba(values):
    """An RGBA colour clamped per channel to [0, 1], the SFColorRGBA range the X3D 4.0 XSD enforces. Float colour
    attributes can carry channels just past 1 (molecularnodes' pLDDT palette has a red of 1.000169) or below 0, and the
    validator refuses the whole ColorRGBA for one of them."""
    return tuple(min(1.0, max(0.0, float(channel))) for channel in values[:4])


def _fmt_ints(values):
    return " ".join(str(value) for value in values)


def _mfstring(values):
    """Encode a list of strings as an X3D MFString attribute value (single-quoted)."""
    parts = ['"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values]
    return escape(" ".join(parts)).replace("'", "&apos;")


# ---------------------------------------------------------------------------
# Appearance


@dataclass(frozen=True)
class _Look:
    """How the materials of one export are written: ``classic`` is the scene's material model (X3D Materials, Phong, or
    PhysicalMaterials), ``forced`` that the export option chose it (every material then follows it; otherwise a
    material the import made from a Material keeps being one), ``colour_space`` what the classic colours are encoded
    for ('SRGB' or 'AS_IS')."""

    classic: bool = False
    colour_space: str = "AS_IS"
    forced: bool = False


_PLAIN_LOOK = _Look()
# Metallic above this has no Phong counterpart (a Material has no metal reflection): such a material stays a PhysicalMaterial.
_CLASSIC_MAX_METALLIC = 0.1


def _is_classic(material, look: _Look) -> bool:
    """True when ``material`` is written as an X3D Material: it is lit (not an UnlitMaterial), expressible as Phong (not
    metallic, no metallic-roughness texture), and either the export option chose the classic model or, left to the
    scene, the material was imported from a Material or the scene's model is classic."""
    if material is None or material.unlit:
        return False
    if material.metallic is not None and material.metallic > _CLASSIC_MAX_METALLIC:
        return False
    if material.metallic_roughness_texture is not None:
        return False
    if look.forced:
        return look.classic
    return look.classic or material.model == "classic"


def phong_from_principled(roughness, specular_level, specular_tint):
    """(shininess, linear specularColor) of X3D's Blinn-Phong for a Principled BSDF's roughness, Specular IOR Level and
    Specular Tint: the inverse of import_x3d.phong_to_principled. A Blinn-Phong exponent n = 128 x shininess matches
    a GGX alpha of sqrt(2 / (n + 2)), and Blender's roughness is sqrt(alpha), so n = 2 / roughness^4 - 2; the peak
    (largest specularColor channel) is F0 (n + 2) / 8, F0 = 0.08 x level the reflectance at normal incidence. A level
    the import capped at 1 (a bright specularColor on a broad lobe) comes back as the largest peak that level can
    carry, since the capped value is all Blender holds."""
    roughness = 0.5 if roughness is None else max(0.05, min(1.0, float(roughness)))
    n = max(0.0, 2.0 / roughness ** 4 - 2.0)
    shininess = max(0.0, min(1.0, n / 128.0))
    level = 0.5 if specular_level is None else max(0.0, min(1.0, float(specular_level)))
    peak = min(1.0, 0.08 * level * (n + 2.0) / 8.0)
    tint = tuple(max(0.0, min(1.0, float(c))) for c in (specular_tint or (1.0, 1.0, 1.0))[:3])
    return shininess, tuple(peak * c for c in tint)


def _texture_url(texture_ref, output_dir=None):
    url = texture_ref.url
    if url is None:
        url = texture_ref.filepath or texture_ref.image_name or ""
        if url and output_dir and os.path.isabs(url):
            try:
                url = os.path.relpath(url, output_dir)
            except ValueError:
                pass
    return url.replace("\\", "/") if url else ""


def _texture_xml(texture_ref, indent, *, container_field, output_dir=None, defs: "_DefNames | None" = None):
    """An ImageTexture for ``texture_ref``. With ``defs``, the first texture for a url (and wrap mode) gets a DEF and
    later ones a USE with their own containerField, so an image shared by several materials, in any role, is loaded
    once (Web3D's X3D Schematron warns about repeated urls)."""
    clip = texture_ref.extension == "CLIP"
    pixels = getattr(texture_ref, "pixel_image", None)
    if pixels:
        # a PixelTexture the import read: written back inline (SFImage: width height components, then the pixels)
        width, height, components, packed = pixels
        attrs = ""
        if defs is not None:
            key = f"pixels:{texture_ref.image_name}|{'clip' if clip else 'repeat'}"
            texture_def = defs.get("texture", key, "TX_", label=texture_ref.image_name or "PixelTexture")
            if not defs.first_use("texture", key):
                return f'{indent}<PixelTexture USE="{texture_def}" containerField="{container_field}" />\n'
            attrs = f' DEF="{texture_def}"'
        # decimal integers: SFImage allows hex or decimal, and the x3d.py validator reads every pixel with float()
        image = " ".join([str(width), str(height), str(components)] + [str(int(v)) for v in packed])
        wrap = ' repeatS="false" repeatT="false"' if clip else ""
        return f'{indent}<PixelTexture{attrs} containerField="{container_field}" image="{image}"{wrap} />\n'
    url = _texture_url(texture_ref, output_dir=output_dir)
    if not url:
        return ""
    attrs = ""
    if defs is not None:
        key = f"{url}|{'clip' if clip else 'repeat'}"
        texture_def = defs.get("texture", key, "TX_", label=os.path.splitext(os.path.basename(url))[0])
        if not defs.first_use("texture", key):
            return f'{indent}<ImageTexture USE="{texture_def}" containerField="{container_field}" />\n'
        attrs = f' DEF="{texture_def}"'
    xml = f"{indent}<ImageTexture{attrs} containerField=\"{container_field}\" url='{_mfstring([url])}'"
    if clip:
        xml += ' repeatS="false" repeatT="false"'
    xml += " />\n"
    return xml


def _texture_transform_xml(material, indent):
    """Appearance-level TextureTransform taken from the first mapped texture."""
    for _container_field, texture_ref in material.texture_refs():
        transform = texture_ref.transform
        if transform is None:
            continue
        if (
            tuple(transform.translation) == (0.0, 0.0)
            and float(transform.rotation) == 0.0
            and tuple(transform.scale) == (1.0, 1.0)
        ):
            continue
        return (
            f'{indent}<TextureTransform translation="{_fmt2(transform.translation)}" '
            f'rotation="{_fmt(transform.rotation)}" scale="{_fmt2(transform.scale)}" />\n'
        )
    return ""


_TWO_SIDED_ORDER = ("backAmbientIntensity", "backDiffuseColor", "backEmissiveColor", "backShininess", "backSpecularColor",
                    "backTransparency", "separateBackColor")


def _two_sided_attrs(material):
    """The back attributes of a material read from a TwoSidedMaterial (``material.two_sided``, the values the file gave,
    so in the file's colour space), or None for any other material."""
    fields = getattr(material, "two_sided", None)
    if fields is None:
        return None
    attrs = []
    for name in _TWO_SIDED_ORDER:
        if name not in fields:
            continue
        value = fields[name]
        if isinstance(value, bool):
            attrs.append(f'{name}="{"true" if value else "false"}"')
        elif isinstance(value, list):
            attrs.append(f'{name}="{_fmt3(value)}"')
        else:
            attrs.append(f'{name}="{_fmt(value)}"')
    return attrs


def _classic_material_xml(material, material_def, indent, look: _Look, *, output_dir=None, defs=None):
    """``(material xml, appearance texture xml)`` of a Material written for ``material``. The base colour texture goes in
    the Appearance's texture field, the way a classic file has it (X3D 17.2.2: an RGB texture replaces diffuseColor)."""
    alpha = material.base_color[3] if len(material.base_color) > 3 else 1.0
    transparency = max(0.0, min(1.0, 1.0 - alpha))
    shininess, specular = phong_from_principled(material.roughness, material.specular_level, material.specular_tint)
    space = look.colour_space
    attrs = ([f'DEF="{material_def}"'] if material_def else []) + [
             f'diffuseColor="{_fmt3(_sfcolor(display_colour(material.base_color[:3], space)))}"']
    if max(specular) > 0.0005:
        attrs.append(f'specularColor="{_fmt3(_sfcolor(display_colour(specular, space)))}"')
    if abs(shininess - 0.2) > 0.0005:
        attrs.append(f'shininess="{_fmt(shininess)}"')
    if any(channel > 0.0 for channel in material.emissive_color[:3]):
        attrs.append(f'emissiveColor="{_fmt3(_sfcolor(display_colour(_sfcolor(material.emissive_color), space)))}"')
    if transparency > 0.0:
        attrs.append(f'transparency="{_fmt(transparency)}"')
    if material.normal_scale is not None and material.normal_scale != 1.0:
        attrs.append(f'normalScale="{_fmt(material.normal_scale)}"')
    if material.occlusion_strength is not None and material.occlusion_strength != 1.0:
        attrs.append(f'occlusionStrength="{_fmt(material.occlusion_strength)}"')
    inner = "".join(
        _texture_xml(ref, indent + "  ", container_field=field, output_dir=output_dir, defs=defs)
        for field, ref in (("emissiveTexture", material.emissive_texture), ("normalTexture", material.normal_texture),
                           ("occlusionTexture", material.occlusion_texture))
        if ref is not None
    )
    two_sided = _two_sided_attrs(material) if not inner else None
    if two_sided is not None:
        # a TwoSidedMaterial the import read: the front from the Blender material, the back as the import kept it; it
        # has no normalScale or occlusionStrength (a material that gained a map of its own writes a Material)
        attrs = [a for a in attrs if not a.startswith(("normalScale=", "occlusionStrength="))] + two_sided
        xml = f"{indent}<TwoSidedMaterial {' '.join(attrs)} />\n"
    elif inner:
        xml = f"{indent}<Material {' '.join(attrs)}>\n{inner}{indent}</Material>\n"
    else:
        xml = f"{indent}<Material {' '.join(attrs)} />\n"
    texture = ""
    if material.base_color_texture is not None:
        texture = _texture_xml(material.base_color_texture, indent, container_field="texture", output_dir=output_dir,
                               defs=defs)
    return xml, texture


def _material_xml(material, material_def, indent, *, output_dir=None, defs=None):
    tag = "UnlitMaterial" if material.unlit else "PhysicalMaterial"
    alpha = material.base_color[3] if len(material.base_color) > 3 else 1.0
    transparency = max(0.0, min(1.0, 1.0 - alpha))
    attrs = [f'DEF="{material_def}"'] if material_def else []
    textures = []

    if material.unlit:
        attrs.append(f'emissiveColor="{_fmt3(_sfcolor(material.emissive_color))}"')
        if transparency > 0.0:
            attrs.append(f'transparency="{_fmt(transparency)}"')
        if material.normal_scale is not None and material.normal_scale != 1.0:
            attrs.append(f'normalScale="{_fmt(material.normal_scale)}"')
        emissive_ref = material.emissive_texture or material.base_color_texture
        if emissive_ref is not None:
            textures.append(("emissiveTexture", emissive_ref))
        if material.normal_texture is not None:
            textures.append(("normalTexture", material.normal_texture))
    else:
        attrs.append(f'baseColor="{_fmt3(_sfcolor(material.base_color))}"')
        if material.metallic is not None:
            attrs.append(f'metallic="{_fmt(material.metallic)}"')
        if material.roughness is not None:
            attrs.append(f'roughness="{_fmt(material.roughness)}"')
        if material.normal_scale is not None and material.normal_scale != 1.0:
            attrs.append(f'normalScale="{_fmt(material.normal_scale)}"')
        if material.occlusion_strength is not None and material.occlusion_strength != 1.0:
            attrs.append(f'occlusionStrength="{_fmt(material.occlusion_strength)}"')
        if any(channel != 0.0 for channel in material.emissive_color[:3]):
            attrs.append(f'emissiveColor="{_fmt3(_sfcolor(material.emissive_color))}"')
        if transparency > 0.0:
            attrs.append(f'transparency="{_fmt(transparency)}"')
        textures.extend(material.texture_refs())

    texture_xml = "".join(
        _texture_xml(texture_ref, indent + "  ", container_field=container_field, output_dir=output_dir, defs=defs)
        for container_field, texture_ref in textures
    )
    if texture_xml:
        return f"{indent}<{tag} {' '.join(attrs)}>\n{texture_xml}{indent}</{tag}>\n"
    return f"{indent}<{tag} {' '.join(attrs)} />\n"


_POINT_PROPERTY_ORDER = ("attenuation", "pointSizeMaxValue", "pointSizeMinValue", "pointSizeScaleFactor")


def _point_properties_attrs(fields):
    """A PointProperties' attributes, in a fixed order; the values are sizes and factors, not lengths."""
    attrs = []
    for name in _POINT_PROPERTY_ORDER:
        if name in fields:
            value = fields[name]
            text = " ".join(_fmt_short(v) for v in value) if isinstance(value, list) else _fmt_short(value)
            attrs.append(f'{name}="{text}"')
    return attrs


def _appearance_xml(material, defs: _DefNames, indent, *, output_dir=None, look: _Look = _PLAIN_LOOK, line_width=None,
                    point_properties=None):
    """The Appearance of ``material``. ``line_width`` (a LineProperties linewidthScaleFactor) gives the line shapes of
    that width an Appearance of their own, with the material written again without a DEF, since a LineProperties is part
    of the Appearance a shape shares; ``point_properties`` (PointProperties fields) does the same for point shapes."""
    key = material.name if line_width is None else f"{material.name}@lw{_fmt_short(line_width)}"
    point_attrs = _point_properties_attrs(point_properties) if point_properties else []
    if point_attrs:
        key = f"{key}@pp{'_'.join(point_attrs)}"
    app_def = defs.get("appearance", key, "APP_")
    if not defs.first_use("appearance", key):
        return f'{indent}<Appearance USE="{app_def}" />\n'
    material_def = defs.get("material", material.name, "MA_") if line_width is None and not point_attrs else None
    attrs = [f'DEF="{app_def}"']
    if material.alpha_mode == "BLEND":
        attrs.append('alphaMode="BLEND"')
    elif material.alpha_mode == "MASK":
        attrs.append('alphaMode="MASK"')
        if material.alpha_cutoff is not None:
            attrs.append(f'alphaCutoff="{_fmt(material.alpha_cutoff)}"')
    xml = [f"{indent}<Appearance {' '.join(attrs)}>\n"]
    if _is_classic(material, look):
        material_xml, texture_xml = _classic_material_xml(material, material_def, indent + "  ", look, output_dir=output_dir,
                                                          defs=defs)
        xml.append(_with_metadata(material_xml, getattr(material, "metadata", None), indent + "  ", defs))
        xml.append(texture_xml)
    else:
        xml.append(_with_metadata(_material_xml(material, material_def, indent + "  ", output_dir=output_dir, defs=defs),
                                  getattr(material, "metadata", None), indent + "  ", defs))
    xml.append(_texture_transform_xml(material, indent + "  "))
    if line_width is not None:
        xml.append(f'{indent}  <LineProperties linewidthScaleFactor="{_fmt_short(line_width)}" />\n')
    if point_attrs:
        xml.append(f'{indent}  <PointProperties {" ".join(point_attrs)} />\n')
    xml.append(f"{indent}</Appearance>\n")
    return "".join(xml)


def _default_appearance_xml(indent, look: _Look = _PLAIN_LOOK):
    if look.classic:
        grey = _fmt3(display_colour((0.8, 0.8, 0.8), look.colour_space))
        return f'{indent}<Appearance>\n{indent}  <Material diffuseColor="{grey}" />\n{indent}</Appearance>\n'
    return (
        f"{indent}<Appearance>\n"
        f'{indent}  <PhysicalMaterial baseColor="0.800000 0.800000 0.800000" metallic="0.000000" roughness="0.500000" />\n'
        f"{indent}</Appearance>\n"
    )


# ---------------------------------------------------------------------------
# Geometry


def _point_set_xml(geometry, geometry_def, indent):
    """A vertices-only mesh: a PointSet with one Color / ColorRGBA per point when it has POINT colours."""
    xml = [f'{indent}<PointSet DEF="{geometry_def}">\n', _coordinate_xml(geometry, indent + "  ")]
    if geometry.color and len(geometry.color) == len(geometry.coord):
        if any(len(color) > 3 and color[3] < 1.0 for color in geometry.color):
            values = " ".join(_fmt4(_unit_rgba(color)) for color in geometry.color)
            xml.append(f'{indent}  <ColorRGBA color="{values}" />\n')
        else:
            values = " ".join(_fmt3(_sfcolor(color[:3])) for color in geometry.color)
            xml.append(f'{indent}  <Color color="{values}" />\n')
    xml.append(f"{indent}</PointSet>\n")
    return "".join(xml)


def _triangle_index(coord_index, sides=3):
    """The IndexedTriangleSet ``index`` for an IndexedFaceSet ``coordIndex`` whose every face is a triangle, else None
    (``sides=4``: the IndexedQuadSet ``index`` when every face is a quad)."""
    out, face = [], []
    for i in coord_index:
        if i < 0:
            if face:
                if len(face) != sides:
                    return None
                out.extend(face)
            face = []
        else:
            face.append(i)
    if face:
        if len(face) != sides:
            return None
        out.extend(face)
    return out or None


def _quad_set_layout(geometry):
    """(node, attrs, order) for a mesh read from a QuadSet or IndexedQuadSet while every face is still a quad, else
    None (the caller writes a triangle or face set). A QuadSet carries its arrays in corner order (no index), so a
    skinned or shape-keyed mesh writes an IndexedQuadSet."""
    node = getattr(geometry, "geometry_node", None)
    if node not in ("QuadSet", "IndexedQuadSet"):
        return None
    quads = _triangle_index(geometry.coord_index, sides=4)
    if not quads:
        return None
    if node == "QuadSet" and not (geometry.skin_coord_def or geometry.morph_keys):
        return node, [], quads
    return "IndexedQuadSet", [f'index="{_fmt_ints(quads)}"'], None


def _line_set_layout(geometry):
    """(vertexCount, order) for line geometry read from a LineSet: each polyline's vertices one after the other, so
    the arrays follow the mesh's own polylines whatever was edited, else None (an IndexedLineSet)."""
    if getattr(geometry, "geometry_node", None) != "LineSet" or geometry.skin_coord_def or geometry.morph_keys:
        return None
    counts, order, run = [], [], []
    for i in list(geometry.coord_index) + [-1]:
        if i < 0:
            if len(run) >= 2:
                counts.append(len(run))
                order.extend(run)
            elif run:
                return None
            run = []
        else:
            run.append(i)
    return (counts, order) if counts else None


def _coordinate_xml(geometry, indent, order=None):
    """The Coordinate of ``geometry``, or a CoordinateDouble with the file's own point text while every coordinate
    still has exactly its value (``geometry.coord_double``, checked by the extractor)."""
    double = getattr(geometry, "coord_double", None)
    if double and len(double) == len(geometry.coord):
        text = " ".join(" ".join(triple) for triple in _in_order(double, order))
        return f'{indent}<CoordinateDouble point="{text}" />\n'
    return f'{indent}<Coordinate point="{_fmt_points(_in_order(geometry.coord, order))}" />\n'


def _fan_strip_runs(triangles, strip):
    """``triangles`` (a flat index, three per triangle, as the mesh has them) as fans or strips, or None.

    The runs are read off the mesh itself: a triangle joins the run before it when it is the run's next triangle
    (a fan: it shares the first and the last index; a strip: the last two, turned on every other triangle the way
    a viewer turns them), else it starts a new run. The runs are then unrolled again and must give back the same
    triangles in the same order and winding; if they do not, None, and the caller writes a triangle set."""
    tris = [tuple(triangles[i:i + 3]) for i in range(0, len(triangles), 3)]
    runs = []
    for a, b, c in tris:
        if runs:
            run = runs[-1]
            if strip:
                j = len(run) - 2
                joins = (a, b) == ((run[j], run[j + 1]) if j % 2 == 0 else (run[j + 1], run[j]))
            else:
                joins = a == run[0] and b == run[-1]
            if joins:
                run.append(c)
                continue
        runs.append([a, b, c])
    unrolled = []
    for run in runs:
        for j in range(len(run) - 2):
            if strip:
                unrolled.append((run[j], run[j + 1], run[j + 2]) if j % 2 == 0 else (run[j + 1], run[j], run[j + 2]))
            else:
                unrolled.append((run[0], run[j + 1], run[j + 2]))
    return runs if unrolled == tris else None


# a triangle set without an index carries its arrays in corner order, so it cannot share a Coordinate by USE (a skin)
# or have its points moved by a CoordinateInterpolator written for the shared vertices (shape keys)
_UNINDEXED_SETS = ("TriangleSet", "TriangleFanSet", "TriangleStripSet")
_TRIANGLE_SETS = _UNINDEXED_SETS + ("IndexedTriangleSet", "IndexedTriangleFanSet", "IndexedTriangleStripSet")


def _triangle_set_layout(geometry, triangles):
    """(node, attrs, order) for a mesh whose every face is a triangle: the node it is written as (the one the import
    read it from, ``geometry.geometry_node``, else an IndexedTriangleSet), its index or count attributes, and for a
    set without an index the vertex order its arrays are written in (None: the arrays as they are)."""
    node = getattr(geometry, "geometry_node", None)
    node = node if node in _TRIANGLE_SETS else "IndexedTriangleSet"
    if node in _UNINDEXED_SETS and (geometry.skin_coord_def or geometry.morph_keys):
        node = "IndexedTriangleSet"
    runs = None
    if node in ("TriangleFanSet", "TriangleStripSet", "IndexedTriangleFanSet", "IndexedTriangleStripSet"):
        runs = _fan_strip_runs(triangles, strip=node.endswith("StripSet"))
        if runs is None:
            node = "TriangleSet" if node in _UNINDEXED_SETS else "IndexedTriangleSet"
    if node == "IndexedTriangleSet":
        return node, [f'index="{_fmt_ints(triangles)}"'], None
    if node == "TriangleSet":
        return node, [], list(triangles)
    if node in ("IndexedTriangleFanSet", "IndexedTriangleStripSet"):
        return node, [f'index="{_fmt_ints([i for run in runs for i in run + [-1]])}"'], None
    count = "stripCount" if node == "TriangleStripSet" else "fanCount"
    return node, [f'{count}="{_fmt_ints([len(run) for run in runs])}"'], [i for run in runs for i in run]


def _in_order(values, order):
    """``values`` (parallel to the coordinates), or for a triangle set without an index one entry per corner."""
    return values if order is None else [values[i] for i in order]


def _geometry_xml(geometry, defs: _DefNames, indent):
    geometry_def = defs.get("geometry", geometry.name, "ME_")
    triangles = _triangle_index(geometry.coord_index) if (
        getattr(geometry, "triangle_set", False) and not geometry.is_points and not geometry.is_lines) else None
    if triangles and not geometry.normal and geometry.crease_angle is not None and geometry.crease_angle > 0.0:
        # a smooth mesh written without normals keeps its look only through creaseAngle, which a triangle set lacks
        triangles = None
    layout = None if geometry.is_points or geometry.is_lines else _quad_set_layout(geometry)
    if layout is None and triangles:
        layout = _triangle_set_layout(geometry, triangles)
    lines = _line_set_layout(geometry) if geometry.is_lines else None
    node = "PointSet" if geometry.is_points else ("LineSet" if lines else "IndexedLineSet") if geometry.is_lines else \
        layout[0] if layout else "IndexedFaceSet"
    if not defs.first_use("geometry", geometry.name):
        return f'{indent}<{node} USE="{geometry_def}" />\n'
    if geometry.is_points:
        return _point_set_xml(geometry, geometry_def, indent)
    if geometry.is_lines:
        # a LineSet (from one: vertexCount, each polyline's vertices in turn) or an IndexedLineSet
        order = lines[1] if lines else None
        head = f'vertexCount="{_fmt_ints(lines[0])}"' if lines else f'coordIndex="{_fmt_ints(geometry.coord_index)}"'
        xml = [f'{indent}<{node} DEF="{geometry_def}" {head}>\n', _coordinate_xml(geometry, indent + "  ", order)]
        if geometry.color and len(geometry.color) == len(geometry.coord):
            # one colour per vertex, which X3D draws in place of the material's emissiveColor (a Color node: colorIndex
            # follows coordIndex); ColorRGBA only when an alpha is below 1
            colors = _in_order(geometry.color, order)
            if any(len(color) > 3 and color[3] < 1.0 for color in colors):
                values = " ".join(_fmt4(_unit_rgba(color)) for color in colors)
                xml.append(f'{indent}  <ColorRGBA color="{values}" />\n')
            else:
                values = " ".join(_fmt3(_sfcolor(color[:3])) for color in colors)
                xml.append(f'{indent}  <Color color="{values}" />\n')
        xml.append(f"{indent}</{node}>\n")
        return "".join(xml)
    order = None
    if layout:
        # a triangle set: one index for every array (or, without an index, the arrays in corner order), no
        # creaseAngle (its generated normals are per face, so a smooth mesh keeps the look only with its normals,
        # written when the export writes normals)
        attrs = [f'DEF="{geometry_def}"'] + layout[1]
        order = layout[2]
    else:
        attrs = [f'DEF="{geometry_def}"', f'coordIndex="{_fmt_ints(geometry.coord_index)}"']
        if geometry.skin_coord_offset:
            # a skin's coordIndex points into the skinCoord every part shares; its other arrays start at this part
            own = _fmt_ints([index - geometry.skin_coord_offset if index >= 0 else -1 for index in geometry.coord_index])
            for name, values in (("normalIndex", geometry.normal), ("texCoordIndex", geometry.tex_coord),
                                 ("colorIndex", geometry.color)):
                if values:
                    attrs.append(f'{name}="{own}"')
    if not geometry.solid:
        attrs.append('solid="false"')
    if not layout and geometry.crease_angle is not None and geometry.crease_angle > 0.0:
        attrs.append(f'creaseAngle="{_fmt(geometry.crease_angle)}"')
    xml = [f"{indent}<{node} {' '.join(attrs)}>\n"]
    if geometry.skin_coord_def:
        xml.append(f'{indent}  <Coordinate USE="{geometry.skin_coord_def}" />\n')
    elif geometry.morph_keys:
        coord_def = defs.get("coord", geometry.name, "CO_")
        xml.append(
            f'{indent}  <Coordinate DEF="{coord_def}" '
            f'point="{_fmt_points(geometry.morph_states[0])}" />\n'
        )
    else:
        xml.append(_coordinate_xml(geometry, indent + "  ", order))
    if geometry.normal:
        vectors = _in_order(geometry.normal, order)
        xml.append(f'{indent}  <Normal vector="{" ".join(_fmt3(vector) for vector in vectors)}" />\n')
    if geometry.tex_coord:
        points = _in_order(geometry.tex_coord, order)
        xml.append(f'{indent}  <TextureCoordinate point="{" ".join(_fmt2(point) for point in points)}" />\n')
    if geometry.color:
        colors = _in_order(geometry.color, order)
        xml.append(f'{indent}  <ColorRGBA color="{" ".join(_fmt4(_unit_rgba(color)) for color in colors)}" />\n')
    xml.append(f"{indent}</{node}>\n")
    return "".join(xml)


def _imported_primitive_xml(primitive, defs: _DefNames, indent):
    """An imported Box, Sphere, Cylinder or Cone written back as that node (extract.primitive_for_mesh), DEF on its
    first use and USE after, one per Blender mesh and solid (the way the import shared it). Fields at their X3D
    default are left out."""
    node, fields = primitive["node"], primitive["fields"]
    key = f'{primitive.get("mesh") or id(primitive)}{"" if fields.get("solid", True) else "_2s"}'
    # a mesh imported from this writer's own file is already named GE_...: keep one prefix, so a round trip is stable
    label = key[3:] if key.startswith("GE_") else key
    if label.endswith("_2s_2s"):          # the same for the single-sided marker a re-imported two-sided mesh carries
        label = label[:-3]
    primitive_def = defs.get("primitive", key, "GE_", label=label)
    if not defs.first_use("primitive", key):
        return f'{indent}<{node} USE="{primitive_def}" />\n'
    attrs = [f'DEF="{primitive_def}"']
    if node == "GeoElevationGrid":
        # the fields as the file wrote them (doubles, the geoSystem list) and its GeoOrigin, which placed the grid
        raw = {k: v for k, v in fields.items() if k not in ("solid", "geoOrigin")}
        if not fields.get("solid", True):
            raw["solid"] = "false"
        origin = fields.get("geoOrigin")
        if origin is None:
            return f'{indent}<GeoElevationGrid {" ".join(attrs + _raw_attrs(raw))} />\n'
        return (f'{indent}<GeoElevationGrid {" ".join(attrs + _raw_attrs(raw))}>\n'
                f'{_geo_origin_xml(origin, indent + "  ")}{indent}</GeoElevationGrid>\n')
    if node == "Rectangle2D":
        size = tuple(float(v) for v in fields.get("size", (2.0, 2.0)))
        if size != (2.0, 2.0):
            attrs.append('size="' + " ".join(_fmt_length(v) for v in size[:2]) + '"')
    elif node == "Extrusion":
        attrs += _extrusion_attrs(fields)
    elif node == "ElevationGrid":
        attrs += _elevation_grid_attrs(fields)
    elif node == "Box":
        size = tuple(float(v) for v in fields.get("size", (2.0, 2.0, 2.0)))
        if size != (2.0, 2.0, 2.0):
            attrs.append(f'size="{_fmt3_length(size)}"')
    elif node == "Sphere":
        if float(fields.get("radius", 1.0)) != 1.0:
            attrs.append(f'radius="{_fmt_length(float(fields["radius"]))}"')
    else:
        radius_field = "bottomRadius" if node == "Cone" else "radius"
        if float(fields.get(radius_field, 1.0)) != 1.0:
            attrs.append(f'{radius_field}="{_fmt_length(float(fields[radius_field]))}"')
        if float(fields.get("height", 2.0)) != 2.0:
            attrs.append(f'height="{_fmt_length(float(fields["height"]))}"')
        for flag in (("bottom", "side", "top") if node == "Cylinder" else ("bottom", "side")):
            if not fields.get(flag, True):
                attrs.append(f'{flag}="false"')
    default_solid = node != "Rectangle2D"          # Geometry2D's rectangle is not solid unless the file says so
    if bool(fields.get("solid", default_solid)) != default_solid:
        attrs.append(f'solid="{"true" if not default_solid else "false"}"')
    return f'{indent}<{node}{"".join(" " + a for a in attrs)} />\n'


def _text_xml(text, indent):
    """A Blender text object as Text with its FontStyle; fields at their X3D default are left out."""
    lines = _mfstring([line.replace("\r", "") for line in text["string"]])
    style = []
    if float(text.get("size", 1.0)) != 1.0:
        style.append(f'size="{_fmt_short_length(float(text["size"]))}"')
    if float(text.get("spacing", 1.0)) != 1.0:
        style.append(f'spacing="{_fmt_short(float(text["spacing"]))}"')
    if text.get("justify", "BEGIN") != "BEGIN":
        style.append(f'justify=\'"{text["justify"]}" "FIRST"\'')
    if text.get("style", "PLAIN") != "PLAIN":
        style.append(f'style="{text["style"]}"')
    font = f"{indent}  <FontStyle {' '.join(style)} />\n" if style else ""
    if not font:
        return f"{indent}<Text string='{lines}' />\n"
    return f"{indent}<Text string='{lines}'>\n{font}{indent}</Text>\n"


def _flat(rows, width=None):
    return " ".join(_fmt_short_length(float(v)) for row in rows for v in (row if width is None else row[:width]))


def _extrusion_attrs(fields):
    """The Extrusion fields that differ from the standard's defaults."""
    attrs = []
    cross = fields.get("crossSection") or []
    if cross and cross != [[1.0, 1.0], [1.0, -1.0], [-1.0, -1.0], [-1.0, 1.0], [1.0, 1.0]]:
        attrs.append(f'crossSection="{_flat(cross, 2)}"')
    spine = fields.get("spine") or []
    if spine and spine != [[0.0, 0.0, 0.0], [0.0, 1.0, 0.0]]:
        attrs.append(f'spine="{_flat(spine, 3)}"')
    scale = fields.get("scale") or []
    if scale and scale != [[1.0, 1.0]]:
        attrs.append(f'scale="{_flat(scale, 2)}"')
    orientation = fields.get("orientation") or []
    if orientation and orientation != [[0.0, 0.0, 1.0, 0.0]]:
        attrs.append(f'orientation="{_flat(orientation, 4)}"')
    for flag in ("beginCap", "endCap", "ccw", "convex"):
        if not fields.get(flag, True):
            attrs.append(f'{flag}="false"')
    if float(fields.get("creaseAngle", 0.0)) != 0.0:
        attrs.append(f'creaseAngle="{_fmt_short(float(fields["creaseAngle"]))}"')
    return attrs


def _elevation_grid_attrs(fields):
    attrs = [f'xDimension="{int(fields.get("xDimension", 0))}"', f'zDimension="{int(fields.get("zDimension", 0))}"']
    for name in ("xSpacing", "zSpacing"):
        if float(fields.get(name, 1.0)) != 1.0:
            attrs.append(f'{name}="{_fmt_short_length(float(fields[name]))}"')
    heights = fields.get("height") or []
    if heights:
        attrs.append('height="' + " ".join(_fmt_short_length(float(h)) for h in heights) + '"')
    if not fields.get("ccw", True):
        attrs.append('ccw="false"')
    if float(fields.get("creaseAngle", 0.0)) != 0.0:
        attrs.append(f'creaseAngle="{_fmt_short(float(fields["creaseAngle"]))}"')
    return attrs


def _primitive_geometry_xml(hint, indent):
    if hint == "Box":
        return f'{indent}<Box size="1.000000 1.000000 1.000000" />\n'
    if hint == "Cone":
        return f'{indent}<Cone bottomRadius="0.500000" height="1.000000" />\n'
    if hint == "Cylinder":
        return f'{indent}<Cylinder radius="0.500000" height="1.000000" />\n'
    if hint == "Rectangle2D":
        return f'{indent}<Rectangle2D size="1.000000 1.000000" />\n'
    if hint == "Circle2D":
        return f'{indent}<Circle2D radius="0.500000" />\n'
    return f'{indent}<Sphere radius="0.750000" />\n'


# ---------------------------------------------------------------------------
# Scene


def _light_xml(light, defs: _DefNames, indent):
    light_def = defs.get("light", light.name, "LA_")
    attrs = [
        f'DEF="{light_def}"',
        f'color="{_fmt3(light.color)}"',
        f'intensity="{_fmt(light.intensity)}"',
        f'ambientIntensity="{_fmt(light.ambient_intensity)}"',
        # Each light sits inside its object's Transform. X3D scopes a light whose global field is FALSE to the
        # siblings in its parent group (DirectionalLight's default), which here is nothing, so it would light no
        # geometry. Blender lights illuminate the whole scene, so say so explicitly for every light type, except a
        # light that lit nothing in the file it was imported from (IRLight.scoped), which stays out of the scene's light.
        f'global="{"false" if light.scoped else "true"}"',
    ]
    if light.shadows:
        attrs.append('shadows="true"')
    if light.shadow_intensity is not None:
        attrs.append(f'shadowIntensity="{_fmt(light.shadow_intensity)}"')
    if light.light_type == "DIRECTIONAL":
        attrs.append(f'direction="{_fmt3(light.direction)}"')
        return f"{indent}<DirectionalLight {' '.join(attrs)} />\n"
    attrs.append(f'location="{_fmt3(light.location)}"')
    if light.attenuation is not None:
        attrs.append('attenuation="%s"' % " ".join("%.9g" % a for a in light.attenuation))   # small a2 stays
    if light.radius is not None:
        attrs.append(f'radius="{_fmt(light.radius)}"')
    if light.light_type == "SPOT":
        attrs.append(f'direction="{_fmt3(light.direction)}"')
        if light.beam_width is not None:
            attrs.append(f'beamWidth="{_fmt(light.beam_width)}"')
        if light.cut_off_angle is not None:
            attrs.append(f'cutOffAngle="{_fmt(light.cut_off_angle)}"')
        return f"{indent}<SpotLight {' '.join(attrs)} />\n"
    return f"{indent}<PointLight {' '.join(attrs)} />\n"


def _viewpoint_xml(viewpoint, defs: _DefNames, indent):
    view_def = defs.get("viewpoint", viewpoint.name or viewpoint.description or "Viewpoint", "CA_")
    attrs = [f'DEF="{view_def}"']
    if viewpoint.description:
        attrs.append(f"description={quoteattr(viewpoint.description)}")
    attrs.append(f'position="{_fmt3(viewpoint.transform.translation)}"')
    attrs.append(f'orientation="{_fmt4(viewpoint.transform.rotation_axis_angle)}"')
    ortho = getattr(viewpoint, "ortho_extents", None)
    if ortho is not None:
        attrs.append(f'fieldOfView="{" ".join(_fmt_length(v) for v in ortho)}"')
    elif viewpoint.field_of_view is not None:
        attrs.append(f'fieldOfView="{_fmt(viewpoint.field_of_view)}"')
    if viewpoint.near_distance is not None:
        attrs.append(f'nearDistance="{_fmt_length(viewpoint.near_distance)}"')
    if viewpoint.far_distance is not None:
        attrs.append(f'farDistance="{_fmt_length(viewpoint.far_distance)}"')
    return f"{indent}<{'OrthoViewpoint' if ortho is not None else 'Viewpoint'} {' '.join(attrs)} />\n"


# Upper limits of Background skyAngle and groundAngle in the X3D 4.0 schema and object model: pi and pi/2, rounded up.
_SKY_ANGLE_MAX = 3.1416
_GROUND_ANGLE_MAX = 1.5708


def _background_xml(background, indent, *, output_dir=None):
    """A Background with its sky and ground gradients. Colours are clipped to [0, 1] and angles to the ranges the
    X3D 4.0 schema gives; each angle list is cut to one less than its colours, and the colours to one more than
    the angles. One read from a TextureBackground is written as one, with its face textures (node board batch 9)."""

    def clip(values, top):
        return [min(max(float(value), 0.0), top) for value in values]

    sky_color = [tuple(clip(color, 1.0)) for color in background.sky_color] or [(0.0, 0.0, 0.0)]
    sky_angle = clip(background.sky_angle, _SKY_ANGLE_MAX)[:len(sky_color) - 1]
    sky_color = sky_color[:len(sky_angle) + 1]
    ground_color = [tuple(clip(color, 1.0)) for color in background.ground_color]
    ground_angle = clip(background.ground_angle, _GROUND_ANGLE_MAX)[:max(len(ground_color) - 1, 0)]
    ground_color = ground_color[:len(ground_angle) + 1]
    attrs = []
    if sky_angle:
        attrs.append(f'skyAngle="{" ".join(_fmt(angle) for angle in sky_angle)}"')
    attrs.append(f'skyColor="{" ".join(_fmt3(color) for color in sky_color)}"')
    if ground_angle:
        attrs.append(f'groundAngle="{" ".join(_fmt(angle) for angle in ground_angle)}"')
    if ground_color:
        attrs.append(f'groundColor="{" ".join(_fmt3(color) for color in ground_color)}"')
    transparency = clip([background.transparency], 1.0)[0]
    if transparency:
        attrs.append(f'transparency="{_fmt(transparency)}"')
    for face, ref in sorted(getattr(background, "faces", {}).items()):
        url = _texture_url(ref, output_dir)
        if url:
            attrs.append(f"{face}='{_mfstring([url])}'")
    if getattr(background, "node", "Background") == "TextureBackground":
        # no DEF: the faces are written in a fixed order, so the image names a re-import gives them do not move
        # DEF labels from one round trip to the next (a material sharing the image still writes its own)
        faces = "".join(_texture_xml(ref, indent + "  ", container_field=face, output_dir=output_dir)
                        for face, ref in sorted(background.textures.items()))
        if faces:
            return f"{indent}<TextureBackground {' '.join(attrs)}>\n{faces}{indent}</TextureBackground>\n"
        return f"{indent}<TextureBackground {' '.join(attrs)} />\n"
    return f"{indent}<Background {' '.join(attrs)} />\n"


def _fog_xml(fog, indent):
    """A Fog; fields at their X3D default (white, LINEAR, visibilityRange 0) are left out."""
    attrs = []
    if tuple(fog.color) != (1.0, 1.0, 1.0):
        attrs.append(f'color="{_fmt3(fog.color)}"')
    if fog.fog_type != "LINEAR":
        attrs.append(f'fogType="{fog.fog_type}"')
    if fog.visibility_range > 0.0:
        attrs.append(f'visibilityRange="{_fmt_length(fog.visibility_range)}"')
    return f"{indent}<Fog{''.join(' ' + a for a in attrs)} />\n"


def _metadata_xml(node, indent, container_field=None, defs=None):
    """A Metadata* node. Inside a MetadataSet the X3D 4.0 default containerField, value, applies; a node's own
    metadata field needs containerField="metadata". With ``defs``, the DEF the node had in the imported file is
    written again (made unique: a tree read through USE is stored as a copy on each host)."""
    attrs = []
    if defs is not None and node.def_name:
        attrs.append(f'DEF="{defs.get("metadata", str(id(node)), "", label=node.def_name)}"')
    if container_field:
        attrs.append(f'containerField="{container_field}"')
    if node.name is not None:
        attrs.append(f"name={quoteattr(node.name)}")
    if node.reference is not None:
        attrs.append(f"reference={quoteattr(node.reference)}")
    if node.node_type != "MetadataSet":
        if node.value is not None:
            attrs.append(f"value={quoteattr(node.value)}")
        return f"{indent}<{node.node_type} {' '.join(attrs)} />\n"
    if not node.members:
        return f"{indent}<MetadataSet {' '.join(attrs)} />\n"
    members = "".join(_metadata_xml(member, indent + "  ", defs=defs) for member in node.members)
    return f"{indent}<MetadataSet {' '.join(attrs)}>\n{members}{indent}</MetadataSet>\n"


def _with_metadata(node_xml, metadata, indent, defs=None):
    """``node_xml`` (one element, self-closing or with children, as the material writers return it) with ``metadata``
    as its first child, the node's own metadata field."""
    if metadata is None or not node_xml:
        return node_xml
    child = _metadata_xml(metadata, indent + "  ", "metadata", defs)
    head, newline, rest = node_xml.partition("\n")
    if head.endswith("/>"):
        tag = head.strip()[1:].split()[0]
        return f"{head[:-2].rstrip()}>\n{child}{indent}</{tag}>\n{rest}"
    return f"{head}\n{child}{rest}"


def _world_info_xml(hosts, defs, indent, diagnostics):
    """The WorldInfo nodes the importer kept with their Metadata; every other kept host is named in ``diagnostics``,
    since it has no Blender object the export could write it on."""
    xml = []
    for host in hosts:
        if host.host != "WorldInfo":
            where = host.def_name or host.path or "no DEF"
            diagnostics.append(f"Metadata of imported {host.host} ({where}) is kept in the .blend file "
                               "(scene property x3d_scene_metadata) but not written: no Blender object stands for that node.")
            continue
        attrs = []
        if host.def_name:
            attrs.append(f'DEF="{defs.get("worldinfo", host.def_name, "")}"')
        if host.title is not None:
            attrs.append(f"title={quoteattr(host.title)}")
        if host.info:
            attrs.append("info='" + host.info.replace("&", "&amp;").replace("<", "&lt;").replace("'", "&apos;") + "'")
        open_tag = f"{indent}<WorldInfo {' '.join(attrs)}>" if attrs else f"{indent}<WorldInfo>"
        xml.append(f"{open_tag}\n{_metadata_xml(host.metadata, indent + '  ', 'metadata', defs)}{indent}</WorldInfo>\n")
    return "".join(xml)


def _raw_attrs(fields):
    """Attributes kept as the file wrote them (geospatial doubles, quoted string lists), escaped for XML."""
    return [f"{name}={quoteattr(str(value))}" for name, value in fields.items()]


def _geo_origin_xml(origin, indent):
    return f"{indent}<GeoOrigin {' '.join(_raw_attrs(origin))} />\n" if origin is not None else ""


def _with_container(xml, field):
    """``xml`` (one element) with containerField="field" on its opening tag."""
    head, sep, rest = xml.partition("<")
    name = re.match(r"[A-Za-z0-9]+", rest).group(0)
    return f'{head}{sep}{name} containerField="{field}"{rest[len(name):]}'


GROUPS_OF_ONE = ("Billboard", "GeoLocation", "GeoLOD", "StaticGroup")     # one group of children, fields kept as the file wrote them


def _own_groups(instance, parent_chain):
    """The Switch / LOD entries above ``instance`` that its parent is not already inside (matched by key and branch)."""
    chain = instance.group_chain or []
    n = 0
    while (n < len(chain) and n < len(parent_chain) and chain[n].get("key") == parent_chain[n].get("key")
           and chain[n].get("branch") == parent_chain[n].get("branch")):
        n += 1
    return chain[n:]


def _grouped_xml(pairs, write_one, defs: _DefNames, indent):
    """Siblings written in order, those under a Switch or LOD gathered into it at the place of the first one.
    ``pairs`` is [(instance, the groups above it still to open)]; ``write_one(instance, indent)`` writes one."""
    out, done = [], set()
    for i, (instance, rest) in enumerate(pairs):
        if i in done:
            continue
        if not rest:
            out.append(write_one(instance, indent))
            continue
        head = rest[0]
        group = [(j, pair) for j, pair in enumerate(pairs)
                 if j not in done and pair[1] and pair[1][0].get("key") == head.get("key")]
        done.update(j for j, _ in group)
        out.append(_group_node_xml(head, [pair for _, pair in group], write_one, defs, indent))
    return "".join(out)


def _group_node_xml(head, pairs, write_one, defs: _DefNames, indent):
    """One Switch or LOD with every branch the import saw: a branch with nothing left on it is an empty Group, so
    whichChoice and the LOD levels still count the same children."""
    if head.get("node") in GROUPS_OF_ONE:
        node = head["node"]
        attrs = []
        # DEF on the first copy only: a USE'd grouping node comes back as one copy per use, each with its own children
        if head.get("def") and defs.first_use(node.lower(), head["key"]):
            attrs.append(f'DEF="{defs.get(node.lower(), head["key"], "", label=head["def"])}"')
        attrs += _raw_attrs(head.get("fields") or {})
        members = [(instance, rest[1:]) for instance, rest in pairs]
        inner = [_grouped_xml([member], write_one, defs, indent + "  ") for member in members]
        if node == "GeoLOD":       # the content the import read is the rootNode
            inner = [_with_container(xml, "rootNode") for xml in inner]
        # GeoOrigin after the children: x3d-4.0.xsd's sequence for GeoLOD wants it there (and then requires it)
        return (f"{indent}<{node} {' '.join(attrs)}>\n{''.join(inner)}"
                f"{_geo_origin_xml(head.get('geoOrigin'), indent + '  ')}{indent}</{node}>\n")
    node = "Switch" if head.get("node") == "Switch" else "LOD"
    attrs = []
    if head.get("def") and defs.first_use(node.lower(), head["key"]):     # DEF on the first copy only (see above)
        attrs.append(f'DEF="{defs.get(node.lower(), head["key"], "", label=head["def"])}"')
    if node == "Switch":
        attrs.append(f'whichChoice="{int(head.get("whichChoice", -1))}"')
    else:
        if head.get("range"):
            attrs.append(f'range="{" ".join(_fmt(v) for v in head["range"])}"')
        center = head.get("center") or (0.0, 0.0, 0.0)
        if any(center):
            attrs.append(f'center="{_fmt3(center)}"')
    branches = max([int(head.get("branches", 0))] + [int(p[1][0].get("branch", 0)) + 1 for p in pairs])
    xml = [f"{indent}<{node} {' '.join(attrs)}>\n"]
    for b in range(branches):
        members = [(instance, rest[1:]) for instance, rest in pairs if int(rest[0].get("branch", -1)) == b]
        if not members:
            xml.append(f"{indent}  <Group />\n")
        elif len(members) == 1:
            xml.append(_grouped_xml(members, write_one, defs, indent + "  "))
        else:
            xml.append(f"{indent}  <Group>\n{_grouped_xml(members, write_one, defs, indent + '    ')}{indent}  </Group>\n")
    xml.append(f"{indent}</{node}>\n")
    return "".join(xml)


def _subtree_hidden(instance):
    return not instance.visible and all(_subtree_hidden(child) for child in instance.children)


def _shapes_xml(instance, geometries, materials, defs: _DefNames, indent, *, output_dir=None, look: _Look = _PLAIN_LOOK,
                hide_shapes=False, container=None):
    """The Shapes of ``instance``, one indent deeper than ``indent`` (inside its Transform, or with ``container`` inside a
    CollidableShape)."""
    shape_attrs = "" if instance.cast_shadow else ' castShadow="false"'
    if hide_shapes:
        shape_attrs += ' visible="false"'
    if container:
        shape_attrs = f' containerField="{container}"' + shape_attrs
    xml = []
    for index, shape in enumerate(instance.iter_shapes()):
        xml.append(f"{indent}  <Shape{shape_attrs}>\n")
        if index == 0 and instance.metadata is not None:
            xml.append(_metadata_xml(instance.metadata, indent + "    ", "metadata", defs))
        material = materials.get(shape.material_name) if shape.material_name else None
        geometry = geometries.get(shape.geometry_name) if shape.geometry_name else None
        line_width = instance.line_width if geometry is not None and geometry.is_lines else None
        point_properties = instance.point_properties if geometry is not None and geometry.is_points else None
        if material is not None:
            xml.append(_appearance_xml(material, defs, indent + "    ", output_dir=output_dir, look=look,
                                       line_width=line_width, point_properties=point_properties))
        else:
            xml.append(_default_appearance_xml(indent + "    ", look))
        if geometry is not None:
            xml.append(_geometry_xml(geometry, defs, indent + "    "))
        elif shape.text:
            xml.append(_text_xml(shape.text, indent + "    "))
        elif shape.primitive:
            xml.append(_imported_primitive_xml(shape.primitive, defs, indent + "    "))
        else:
            xml.append(_primitive_geometry_xml(shape.geometry_hint, indent + "    "))
        xml.append(f"{indent}  </Shape>\n")
    return "".join(xml)


_BODY_NATIVE = ("position", "orientation", "mass", "fixed", "enabled", "autoDamp", "linearDampingFactor",
                "angularDampingFactor")          # written from Blender's values; the rest of a RigidBody as the file wrote it
_WORLD_NATIVE = ("gravity", "iterations")


def _rigid_bodies_xml(ir_scene, geometries, materials, defs: _DefNames, indent, *, output_dir=None,
                      look: _Look = _PLAIN_LOOK):
    """The scene's Blender rigid bodies and hinge constraints as one RigidBodyCollection (node board batch 6): each body
    a RigidBody around a CollidableShape (inside its CollidableOffsets) holding the object's Shapes; Blender's mass,
    fixed (PASSIVE), damping, enabled, gravity, iterations and the hinge's anchor, axis and limits; every other field as
    the import kept it. A CollisionCollection the file had comes back with its fields and collidables; for bodies made
    in Blender one is written with all their collidables, since X3D bodies collide only through one."""
    bodies = [instance for instance in ir_scene.iter_instances() if instance.rigid_body is not None]
    joints = [instance for instance in ir_scene.iter_instances() if instance.rigid_joint is not None]
    if not bodies:
        return ""
    world = ir_scene.rigid_world or {}
    attrs = []
    if world.get("def"):
        attrs.append(f'DEF="{defs.get("rigidworld", world["def"], "", label=world["def"])}"')
    gravity = world.get("gravity", (0.0, -9.8, 0.0))
    if any(abs(a - b) > 1e-6 for a, b in zip(gravity, (0.0, -9.8, 0.0))):
        attrs.append(f'gravity="{_fmt3_length(gravity)}"')
    if int(world.get("iterations", 10)) != 10:
        attrs.append(f'iterations="{int(world["iterations"])}"')
    attrs += _raw_attrs({k: v for k, v in (world.get("fields") or {}).items() if k not in _WORLD_NATIVE})
    xml = [f"{indent}<RigidBodyCollection{(' ' + ' '.join(attrs)) if attrs else ''}>\n"]
    body_defs, collidable_defs = {}, []
    for instance in bodies:
        body = instance.rigid_body
        body_def = defs.get("rigidbody", instance.object_name, "", label=body["def"])
        body_defs[instance.object_name] = body_def
        battrs = [f'containerField="bodies"', f'DEF="{body_def}"', f'position="{_fmt3_length(body["position"])}"',
                  f'orientation="{_fmt4(body["orientation"])}"']
        if abs(body["mass"] - 1.0) > 1e-9:
            battrs.append(f'mass="{_fmt(body["mass"])}"')
        if body["fixed"]:
            battrs.append('fixed="true"')
        if not body["enabled"]:
            battrs.append('enabled="false"')
        if body["linear_damping"] > 0.0 or body["angular_damping"] > 0.0:
            battrs += ['autoDamp="true"', f'linearDampingFactor="{_fmt(body["linear_damping"])}"',
                       f'angularDampingFactor="{_fmt(body["angular_damping"])}"']
        battrs += _raw_attrs({k: v for k, v in body["fields"].items() if k not in _BODY_NATIVE})
        xml.append(f"{indent}  <RigidBody {' '.join(battrs)}>\n")
        chain = list(body["offsets"]) + [body.get("collidable") or {"def": "", "fields": {}}]
        inner = indent + "    "
        opened = []
        for depth, item in enumerate(chain):
            node = "CollidableShape" if depth == len(chain) - 1 else "CollidableOffset"
            container = "geometry" if depth == 0 else "collidable"
            cdef = defs.get("collidable", f"{instance.object_name}:{depth}", "", label=item.get("def") or
                            f"{body['def']}_{'Shape' if node == 'CollidableShape' else 'Offset'}")
            if depth == 0:
                collidable_defs.append((cdef, node))
            cattrs = [f'containerField="{container}"', f'DEF="{cdef}"'] + _raw_attrs(item.get("fields") or {})
            xml.append(f"{inner}<{node} {' '.join(cattrs)}>\n")
            opened.append((inner, node))
            inner += "  "
        xml.append(_shapes_xml(instance, geometries, materials, defs, inner[:-2], output_dir=output_dir, look=look,
                               container="shape"))
        for opened_indent, node in reversed(opened):
            xml.append(f"{opened_indent}</{node}>\n")
        xml.append(f"{indent}  </RigidBody>\n")
    collider = world.get("collider")
    if collider is not None or not world.get("recorded"):
        collider = collider or {"def": "", "fields": {}, "collidables": None}
        cattrs = ['containerField="collider"']
        if collider.get("def"):
            cattrs.append(f'DEF="{defs.get("collider", collider["def"], "", label=collider["def"])}"')
        cattrs += _raw_attrs(collider.get("fields") or {})
        wanted = collider.get("collidables")
        uses = collidable_defs if wanted is None else [(d, n) for d, n in collidable_defs if d in set(wanted)]
        if uses:
            xml.append(f"{indent}  <CollisionCollection {' '.join(cattrs)}>\n")
            xml += [f'{indent}    <{n} USE="{d}" containerField="collidables" />\n' for d, n in uses]
            xml.append(f"{indent}  </CollisionCollection>\n")
        else:
            xml.append(f"{indent}  <CollisionCollection {' '.join(cattrs)} />\n")
    for instance in joints:
        joint = instance.rigid_joint
        if joint["body1"] not in body_defs or joint["body2"] not in body_defs:
            continue        # a body that is not written as a RigidBody (see rigid_body_of): reported there
        node = joint.get("node", "SingleAxisHingeJoint")
        jdef = defs.get("joint", instance.object_name, "", label=joint["def"])
        jattrs = ['containerField="joints"', f'DEF="{jdef}"']
        native = set()
        if node != "SliderJoint":
            jattrs.append(f'anchorPoint="{_fmt3_length(joint["anchor"])}"')
            native.add("anchorPoint")
        if "axis" in joint:
            jattrs.append(f'axis="{_fmt3(joint["axis"])}"')
            native.add("axis")
        if "axis1" in joint:
            jattrs += [f'axis1="{_fmt3(joint["axis1"])}"', f'axis2="{_fmt3(joint["axis2"])}"']
            native |= {"axis1", "axis2"}
        if "limits" in joint:
            names = ("minAngle1", "maxAngle1") if node == "DoubleAxisHingeJoint" else ("minAngle", "maxAngle")
            jattrs += [f'{names[0]}="{_fmt(joint["limits"][0])}"', f'{names[1]}="{_fmt(joint["limits"][1])}"']
            native |= set(names)
        if "separation" in joint:
            jattrs += [f'minSeparation="{_fmt_length(joint["separation"][0])}"',
                       f'maxSeparation="{_fmt_length(joint["separation"][1])}"']
            native |= {"minSeparation", "maxSeparation"}
        jattrs += _raw_attrs({k: v for k, v in joint["fields"].items() if k not in native})
        xml.append(f"{indent}  <{node} {' '.join(jattrs)}>\n"
                   f'{indent}    <RigidBody USE="{body_defs[joint["body1"]]}" containerField="body1" />\n'
                   f'{indent}    <RigidBody USE="{body_defs[joint["body2"]]}" containerField="body2" />\n'
                   f"{indent}  </{node}>\n")
    xml.append(f"{indent}</RigidBodyCollection>\n")
    return "".join(xml)


def _instance_xml(instance, geometries, materials, defs: _DefNames, indent, *, output_dir=None, humanoids=None,
                  splats=None, version="4.0", look: _Look = _PLAIN_LOOK, collections=None):
    humanoids = humanoids or {}
    collections = collections or {}
    splats = splats or {}
    tx, ty, tz = instance.transform.translation
    rx, ry, rz, ra = instance.transform.rotation_axis_angle
    sx, sy, sz = instance.transform.scale
    transform_def = defs.get("transform", instance.object_name, "OB_")
    spring_stack = defs.__dict__.setdefault("spring_stack", [])
    spring_stack.append(transform_def)
    # visible="false" on a Transform hides its whole subtree: only write it there when every descendant is hidden too,
    # else hide just this object's own Shapes
    subtree_hidden = _subtree_hidden(instance)
    visible_attr = ' visible="false"' if subtree_hidden else ""
    xml = [
        f'{indent}<Transform DEF="{transform_def}" '
        f'translation="{_fmt3_length((tx, ty, tz))}" '
        f'rotation="{_fmt4((rx, ry, rz, ra))}" '
        f'scale="{_fmt3_length((sx, sy, sz))}"{visible_attr}>\n'
    ]
    if instance.transform_metadata is not None:
        xml.append(_metadata_xml(instance.transform_metadata, indent + "  ", "metadata", defs))
    if instance.interaction is not None:
        xml.append(_sensor_xml(instance, defs, indent + "  "))
    for text in getattr(defs, "behaviour_children", {}).get(instance.object_name, ()):
        xml.append(f"{indent}  {text}\n")
    xml.append(_shapes_xml(instance, geometries, materials, defs, indent, output_dir=output_dir, look=look,
                           hide_shapes=not instance.visible and not subtree_hidden))
    if instance.humanoid_name and instance.humanoid_name in humanoids:
        humanoid = humanoids[instance.humanoid_name]
        placed = type(humanoid)(name=humanoid.name, root_joints=humanoid.root_joints,
                                standard_joint_count=humanoid.standard_joint_count,
                                skin_coord=humanoid.skin_coord, skin_shapes=humanoid.skin_shapes,
                                motions=humanoid.motions)
        xml.append(_humanoid_xml(placed, geometries, materials, defs, indent + "  ", output_dir=output_dir, look=look))
        if humanoid.spring_plan:
            xml.append(_spring_xml(humanoid, defs, indent + "  ", output_dir=output_dir))
    if instance.inline is not None:
        inline_def = defs.get("inline", instance.object_name, "IN_")
        xml.append(f"{indent}  <Inline DEF=\"{inline_def}\" url='{_mfstring([instance.inline.url])}' />\n")
    if instance.splats_name and instance.splats_name in splats:
        xml.append(_splats_xml(splats[instance.splats_name], defs, indent + "  ", version=version,
                               output_dir=output_dir))
    if instance.collection_name and instance.collection_name in collections:
        group_def = defs.get("collection", instance.collection_name, "CO_")
        if defs.first_use("collection", instance.collection_name):
            xml.append(f'{indent}  <Group DEF="{group_def}">\n')
            for member in collections[instance.collection_name]:
                xml.append(_instance_xml(member, geometries, materials, defs, indent + "    ", output_dir=output_dir,
                                         humanoids=humanoids, splats=splats, version=version, look=look,
                                         collections=collections))
            xml.append(f"{indent}  </Group>\n")
        else:
            xml.append(f'{indent}  <Group USE="{group_def}" />\n')
    if instance.light is not None:
        xml.append(_light_xml(instance.light, defs, indent + "  "))
    if instance.viewpoint is not None:
        xml.append(_viewpoint_xml(instance.viewpoint, defs, indent + "  "))
    def write_child(child, child_indent):
        return _instance_xml(child, geometries, materials, defs, child_indent, output_dir=output_dir, humanoids=humanoids,
                             splats=splats, version=version, look=look, collections=collections)
    if instance.cad is not None and instance.cad.get("node"):
        return _cad_xml(instance, xml[0], xml[1:], write_child, defs, indent)
    xml.append(_grouped_xml([(child, _own_groups(child, instance.group_chain or [])) for child in instance.children],
                            write_child, defs, indent + "  "))
    carried = getattr(defs, "carried", None)
    if carried is not None and instance.carried:
        xml.append(carried.xml(instance.carried, indent + "  "))
    xml.append(f"{indent}</Transform>\n")
    spring_stack.pop()
    return "".join(xml)


def _spring_xml(humanoid, defs: _DefNames, indent, *, output_dir=None):
    """SpringBoneChains (x3d.loom x3d.springbone) after their humanoid: ancestors are the Transforms down to the armature's,
    the HAnimHumanoid and the joints above each root; the library files are copied beside the X3D file once."""
    from . import springbone_model as sm
    xml = []
    if not getattr(defs, "spring_declared", False):
        defs.spring_declared = True
        xml.append(sm.extern_declarations(indent=indent))
        if output_dir:
            import shutil
            here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "springbone")
            for name in ("SpringBone.x3d", "springbone-script.js"):
                target = os.path.join(output_dir, name)
                if not os.path.exists(target) and os.path.exists(os.path.join(here, name)):
                    shutil.copyfile(os.path.join(here, name), target)
    humanoid_def = defs.get("humanoid", humanoid.name, "hanim_")
    outer = [("Transform", d) for d in getattr(defs, "spring_stack", [])] + [("HAnimHumanoid", humanoid_def)]
    def joint_refs(names):
        return [("HAnimJoint", _joint_def(defs, humanoid.name, n)) for n in names]
    for chain in humanoid.spring_plan:
        collider_defs = []
        for c in chain["colliders"]:
            cdef = defs.get("springcollider", f"{humanoid.name}:{chain['name']}:{c['name']}", "SB_")
            collider_defs.append(cdef)
            xml.append(sm.collider_xml(cdef, c["params"], outer + joint_refs(c["bone_path"]), indent=indent))
        chain_def = defs.get("springchain", f"{humanoid.name}:{chain['name']}", "SB_")
        xml.append(sm.chain_xml(chain_def, chain["params"], joint_refs(chain["roots"]), outer + joint_refs(chain["parent_path"]),
                                collider_defs, joint_refs(chain["exclusions"]), indent=indent))
    return "".join(xml)


# -- the CAD product structure (node board batch 12) -------------------------------------------------------------------
# x3d-4.0.xsd: a CADPart holds only CADFace nodes (and Metadata); a CADFace holds one Shape, LOD or Transform and may
# only stand in a CADPart; CADAssembly and CADLayer hold any children. So everything a part holds is written in a
# CADFace, its own Shapes in one and each child object in one (the face the import found, or a new one).
CAD_FACE_CONTENT = ("<Shape", "<LOD", "<Transform")


def _reindent(text, extra="  "):
    return "".join(extra + line if line.strip() else line for line in text.splitlines(keepends=True))


def _is_identity(transform) -> bool:
    rx, ry, rz, angle = transform.rotation_axis_angle
    return (all(abs(v) < 1e-9 for v in transform.translation) and abs(angle) < 1e-9
            and all(abs(v - 1.0) < 1e-9 for v in transform.scale))


def _cad_head(node, record, defs: _DefNames, def_name, extra=()):
    attrs = []
    if def_name:
        attrs.append(f'DEF="{def_name}"')
    attrs += _raw_attrs(record.get("fields") or {})
    attrs += list(extra)
    return f"<{node} {' '.join(attrs)}>" if attrs else f"<{node}>"


def _face_xml(face, content, defs: _DefNames, indent):
    """``content`` (already written at ``indent`` + 2) in a CADFace: the face's DEF on its first copy, its fields as
    the file wrote them. A CADFace holds one node, so anything but a single Shape, LOD or Transform goes in a Transform."""
    face = face or {}
    name = face.get("def") or ""
    def_name = name if name and defs.first_use("cadface", name) else ""
    stripped = content.lstrip()
    tops = sum(1 for line in content.splitlines() if line.startswith(indent + "  <") and not line.startswith(indent + "  </"))
    if not stripped.startswith(CAD_FACE_CONTENT) or tops != 1:
        content = f"{indent}  <Transform>\n{_reindent(content)}{indent}  </Transform>\n"
    # the node sits in the CADFace's ``shape`` field: a Shape's or Transform's default containerField is children,
    # which X_ITE rejects there ("Unknown field 'children' in node class CADFace") and drops the face; the XSD does not
    # check containerField values, so only a browser shows it
    content = re.sub(r"^(\s*<(?:Shape|LOD|Transform))(?![^>]*\bcontainerField=)", r'\1 containerField="shape"', content,
                     count=1)
    return f"{indent}{_cad_head('CADFace', face, defs, def_name)}\n{content}{indent}</CADFace>\n"


def _in_file_order(children):
    """An assembly's parts in the order the file gave them (a bill of materials reads in that order); anything made
    in Blender after them, in Blender's order."""
    return sorted(children, key=lambda child: (child.cad or {}).get("order", float("inf")))


def _name_cad(ir_scene, defs: _DefNames):
    """Before the writer names anything else: each CAD node keeps the DEF the file gave it (a CADPart's is also its
    object's transform DEF, which animation ROUTEs use), and every CADFace DEF is reserved."""
    for instance in ir_scene.iter_instances():
        record = instance.cad or {}
        if record.get("node") and record.get("def"):
            kind = "transform" if record["node"] == "CADPart" else "cad"
            defs.get(kind, instance.object_name, "", label=record["def"])
        face = record.get("face") or {}
        if face.get("def"):
            defs.reserve(face["def"])


def _cad_xml(instance, transform_head, own, write_child, defs: _DefNames, indent):
    """An object that stands for a CADPart, CADAssembly or CADLayer, written as that node (its DEF and the fields the
    file wrote; a part's pose from Blender)."""
    import dataclasses
    record = instance.cad
    node = record["node"]
    carried = getattr(defs, "carried", None)
    carried_xml = carried.xml(instance.carried, indent + "  ") if carried is not None and instance.carried else ""
    if node == "CADPart":
        # its DEF is the object's transform DEF (assigned from the file's DEF before anything was named), so an
        # animation ROUTE reaches the part, which has the Transform fields
        def_name = defs.get("transform", instance.object_name, "OB_")
        tx = instance.transform
        pose = [f'translation="{_fmt3_length(tx.translation)}"', f'rotation="{_fmt4(tx.rotation_axis_angle)}"',
                f'scale="{_fmt3_length(tx.scale)}"']
        fields = {k: v for k, v in (record.get("fields") or {}).items()}
        head = _cad_head(node, {"fields": fields}, defs, def_name if defs.first_use("cadpart", def_name) else "", pose)
        # Metadata goes in the part itself (its metadata field), not in a face; matched without a "<" literal, which
        # tests/test_io_parity.py would read as an element the writer emits
        metadata = [part for part in own if part.lstrip()[1:].startswith("Metadata")]
        body = "".join(part for part in own if part not in metadata) + carried_xml
        xml = [f"{indent}{head}\n", *metadata]
        faces = []                              # (place in the file, xml): the part's own face among its children's
        if body.strip():
            own_face = record.get("face") or {}
            faces.append((own_face.get("order", -1), _face_xml(own_face, _reindent(body), defs, indent + "  ")))
        for child in _in_file_order(instance.children):
            if child.cad is not None and child.cad.get("node"):
                # a CAD node cannot stand in a CADFace: written as a plain Transform there
                getattr(defs, "diagnostics", []).append(
                    f"{child.cad['node']} {child.object_name!r} is under CADPart {instance.object_name!r} in Blender; "
                    "X3D allows only CADFace there, so it is written as a Transform inside a CADFace.")
                child = dataclasses.replace(child, cad={"face": child.cad.get("face")} if child.cad.get("face") else None)
            face = (child.cad or {}).get("face")
            faces.append(((face or {}).get("order", float("inf")),
                          _face_xml(face, write_child(child, indent + "    "), defs, indent + "  ")))
        xml += [text for _order, text in sorted(faces, key=lambda item: item[0])]
        xml.append(f"{indent}</{node}>\n")
        return "".join(xml)
    # CADAssembly, CADLayer: no fields of their own to place children, so a moved (or animated) object keeps its
    # Transform inside the node
    cad_def = defs.get("cad", instance.object_name, "")
    head = _cad_head(node, record, defs, cad_def if defs.first_use("cad", instance.object_name) else "")
    children = _grouped_xml([(child, _own_groups(child, instance.group_chain or []))
                             for child in _in_file_order(instance.children)], write_child, defs, indent + "  ")
    inner = "".join(own) + children + carried_xml
    if _is_identity(instance.transform) and not record.get("moves"):
        return f"{indent}{head}\n{inner}{indent}</{node}>\n"
    return f"{indent}{head}\n{_reindent(transform_head)}{_reindent(inner)}{indent}  </Transform>\n{indent}</{node}>\n"


def _joint_def(defs: _DefNames, humanoid_name, joint_name):
    return defs.get("joint", f"{humanoid_name}:{joint_name}", "hanim_")


def _joint_xml(joint, humanoid_name, defs: _DefNames, indent, *, container_field="children", write_part=None):
    joint_def = _joint_def(defs, humanoid_name, joint.name)
    attrs = [f'DEF="{joint_def}"', "name=" + quoteattr(_nmtoken(joint.hanim_name or joint.name, "joint")), f'center="{_fmt3(joint.center)}"']
    if container_field != "children":
        attrs.append(f'containerField="{container_field}"')
    if joint.skin_coord_index:
        attrs.append(f'skinCoordIndex="{_fmt_ints(joint.skin_coord_index)}"')
        attrs.append(f'skinCoordWeight="{" ".join(_fmt_weight(weight) for weight in joint.skin_coord_weight)}"')
    parts = _hanim_joint_parts_xml(joint, humanoid_name, defs, indent + "  ", write_part)
    if not joint.children and not parts:
        return f"{indent}<HAnimJoint {' '.join(attrs)} />\n"
    xml = [f"{indent}<HAnimJoint {' '.join(attrs)}>\n", parts]
    for child in joint.children:
        xml.append(_joint_xml(child, humanoid_name, defs, indent + "  ", write_part=write_part))
    xml.append(f"{indent}</HAnimJoint>\n")
    return "".join(xml)


# HAnim completion (node board batch 11): HAnimSegment, HAnimSite, HAnimDisplacer and HAnimMotion written back


def _hanim_label(stored_def, fallback):
    """The DEF label of a node the import kept: its DEF as written less the writer's "hanim_" prefix."""
    stored_def = stored_def or ""
    return stored_def[6:] if stored_def.startswith("hanim_") and len(stored_def) > 6 else (stored_def or fallback)


def _hanim_kept_attrs(fields, names):
    """``name="value"`` for each of ``names`` in ``fields``: strings as written, numbers (lists) formatted."""
    out = []
    for name in names:
        value = fields.get(name)
        if value in (None, ""):
            continue
        if isinstance(value, (list, tuple)):
            value = " ".join(_fmt_short(float(v)) for v in value)
        out.append(f"{name}={quoteattr(str(value))}")
    return out


def _hanim_displacer_xml(displacer, key, defs: _DefNames, indent):
    fields = displacer.fields
    label = _hanim_label(fields.get("_def"), displacer.name or "displacer")
    attrs = [f'DEF="{defs.get("hanim_displacer", key, "hanim_", label=label)}"']
    if displacer.name:
        attrs.append("name=" + quoteattr(_nmtoken(displacer.name, "displacer")))
    attrs += _hanim_kept_attrs(fields, ("description",))
    if displacer.coord_index or "coordIndex" not in fields:     # a shape key; else kept as written
        attrs.append(f'coordIndex="{_fmt_ints(displacer.coord_index)}"')
        attrs.append(f'displacements="{_fmt_points(displacer.displacements)}"')
        attrs.append(f'weight="{_fmt_short(displacer.weight)}"')
    else:
        attrs += _hanim_kept_attrs(fields, ("coordIndex", "displacements", "weight"))
    return f"{indent}<HAnimDisplacer {' '.join(attrs)} />\n"


def _hanim_segment_def(defs: _DefNames, humanoid_name, joint):
    segment = joint.segment
    return defs.get("hanim_segment", f"{humanoid_name}:{joint.name}", "hanim_",
                    label=_hanim_label(segment.fields.get("_def"), segment.name))


def _hanim_site_def(defs: _DefNames, site):
    return defs.get("hanim_site", site.instance.object_name, "hanim_")


def _hanim_joint_parts_xml(joint, humanoid_name, defs: _DefNames, indent, write_part):
    """A joint's HAnimSegment (its Shapes, as the objects bone-parented to the bone, then its HAnimSites) and its
    HAnimDisplacers."""
    xml = []
    segment = joint.segment
    if segment is not None:
        attrs = [f'DEF="{_hanim_segment_def(defs, humanoid_name, joint)}"',
                 "name=" + quoteattr(_nmtoken(segment.name, "segment"))]
        attrs += _hanim_kept_attrs(segment.fields, ("description", "mass", "centerOfMass", "momentsOfInertia"))
        inner = []
        for instance in segment.instances:
            if write_part is not None:
                inner.append(write_part(instance, indent + "  "))
        for site in segment.sites:
            tx = site.instance.transform
            site_attrs = [f'DEF="{_hanim_site_def(defs, site)}"', "name=" + quoteattr(_nmtoken(site.name, "site"))]
            site_attrs += _hanim_kept_attrs(site.fields, ("description",))
            site_attrs += [f'translation="{_fmt3_length(tx.translation)}"', f'rotation="{_fmt4(tx.rotation_axis_angle)}"',
                           f'scale="{_fmt3_length(tx.scale)}"']
            children = "".join(write_part(child, indent + "    ") for child in site.instance.children) \
                if write_part is not None else ""
            if children:
                inner.append(f"{indent}  <HAnimSite {' '.join(site_attrs)}>\n{children}{indent}  </HAnimSite>\n")
            else:
                inner.append(f"{indent}  <HAnimSite {' '.join(site_attrs)} />\n")
        for number, displacer in enumerate(segment.displacers):
            inner.append(_hanim_displacer_xml(displacer, f"{humanoid_name}:{joint.name}:segment:{number}", defs,
                                              indent + "  "))
        if inner:
            xml.append(f"{indent}<HAnimSegment {' '.join(attrs)}>\n{''.join(inner)}{indent}</HAnimSegment>\n")
        else:
            xml.append(f"{indent}<HAnimSegment {' '.join(attrs)} />\n")
    for number, displacer in enumerate(joint.displacers):
        xml.append(_hanim_displacer_xml(displacer, f"{humanoid_name}:{joint.name}:{number}", defs, indent))
    return "".join(xml)


def _hanim_motion_xml(motion, key, defs: _DefNames, indent):
    fields = motion.fields
    label = _hanim_label(fields.get("_def"), motion.name or "motion")
    attrs = [f'DEF="{defs.get("hanim_motion", key, "hanim_", label=label)}"']
    if motion.name:
        attrs.append("name=" + quoteattr(_nmtoken(motion.name, "motion")))
    attrs += _hanim_kept_attrs(fields, ("description", "enabled", "loop", "loa", "frameDuration", "frameIncrement",
                                        "frameIndex", "startFrame", "endFrame", "channels", "channelsEnabled", "joints"))
    values = motion.raw_values if motion.raw_values is not None else " ".join(_fmt_short(v) for v in motion.values)
    if values:
        attrs.append(f"values={quoteattr(values)}")
    attrs.append('containerField="motions"')
    return f"{indent}<HAnimMotion {' '.join(attrs)} />\n"


def _humanoid_info_attr(humanoid):
    return f"info='{_humanoid_info(humanoid)}' " if humanoid.standard_joint_count else ""


def _humanoid_info(humanoid):
    total = sum(1 for _ in humanoid.iter_joints())
    return _mfstring([f"{humanoid.standard_joint_count} of {total} joints carry standard H-Anim 2.0 names; the rest keep "
                      "their Blender bone names", "exported by X3D Blender I/O"])


def _humanoid_xml(humanoid, geometries, materials, defs: _DefNames, indent, *, output_dir=None, look: _Look = _PLAIN_LOOK):
    humanoid_def = defs.get("humanoid", humanoid.name, "hanim_")
    humanoid_token = _nmtoken(humanoid.name, "humanoid")
    tx = humanoid.transform
    xml = [
        f'{indent}<HAnimHumanoid DEF="{humanoid_def}" name={quoteattr(humanoid_token)} version="2.0" '
        f"{_humanoid_info_attr(humanoid)}"
        f'skeletalConfiguration="BLENDER" '
        f'translation="{_fmt3_length(tx.translation)}" rotation="{_fmt4(tx.rotation_axis_angle)}" '
        f'scale="{_fmt3_length(tx.scale)}">\n'
    ]
    def write_part(instance, part_indent):
        return _instance_xml(instance, geometries, materials, defs, part_indent, output_dir=output_dir, look=look)
    for root in humanoid.root_joints:
        xml.append(_joint_xml(root, humanoid.name, defs, indent + "  ", container_field="skeleton",
                              write_part=write_part))
    for joint in humanoid.iter_joints():
        xml.append(f'{indent}  <HAnimJoint USE="{_joint_def(defs, humanoid.name, joint.name)}" containerField="joints" />\n')
    segmented = [joint for joint in humanoid.iter_joints() if joint.segment is not None]
    for joint in segmented:
        xml.append(f'{indent}  <HAnimSegment USE="{_hanim_segment_def(defs, humanoid.name, joint)}" '
                   'containerField="segments" />\n')
    for joint in segmented:
        for site in joint.segment.sites:
            xml.append(f'{indent}  <HAnimSite USE="{_hanim_site_def(defs, site)}" containerField="sites" />\n')
    for number, motion in enumerate(humanoid.motions):
        xml.append(_hanim_motion_xml(motion, f"{humanoid.name}:{number}", defs, indent + "  "))
    if humanoid.skin_coord:
        skin_def = next((geometries[s.geometry_name].skin_coord_def for s in humanoid.skin_shapes
                         if s.geometry_name in geometries and geometries[s.geometry_name].skin_coord_def), None)
        if skin_def and not defs.first_use("skin", skin_def):       # another humanoid wears the same skin
            xml.append(f'{indent}  <Coordinate USE="{skin_def}" containerField="skinCoord" />\n')
        elif skin_def:
            xml.append(
                f'{indent}  <Coordinate DEF="{skin_def}" containerField="skinCoord" '
                f'point="{_fmt_points(humanoid.skin_coord)}" />\n'
            )
    for shape in humanoid.skin_shapes:
        xml.append(f'{indent}  <Shape containerField="skin">\n')
        material = materials.get(shape.material_name) if shape.material_name else None
        if material is not None:
            xml.append(_appearance_xml(material, defs, indent + "    ", output_dir=output_dir, look=look))
        else:
            xml.append(_default_appearance_xml(indent + "    ", look))
        geometry = geometries.get(shape.geometry_name)
        if geometry is not None:
            xml.append(_geometry_xml(geometry, defs, indent + "    "))
        xml.append(f"{indent}  </Shape>\n")
    xml.append(f"{indent}</HAnimHumanoid>\n")
    return "".join(xml)


# A TimeSensor that only a trigger should start: with the default startTime 0 and loop false, a browser sees a cycle that
# ended long ago and sends fraction_changed 1 at load, which parks every targeted object (and the tour rig) at the END of
# its animation (X_ITE 16.7.1 did exactly that). A startTime far in the future keeps it silent until a ROUTE sets it.
_NEVER_STARTED = "1e+30"


def _triggered_targets(ir_scene):
    """Objects whose animation an authored trigger plays: they get a timer of their own instead of the scene's."""
    return {instance.interaction.target for instance in ir_scene.iter_instances()
            if instance.interaction is not None and instance.interaction.action == "animate"}


def _trigger_timer_def(defs: _DefNames, target):
    return defs.get("trigtimer", target, "TT_")


def _animation_xml(ir_scene, defs: _DefNames, indent):
    morphs = [g for g in ir_scene.geometries if g.morph_keys and ("geometry", g.name) in defs.emitted]
    if not ir_scene.animations and not morphs:
        return ""
    cycle = ir_scene.cycle_interval or 1.0
    triggered = _triggered_targets(ir_scene)
    timer_def = defs.get("timer", "SceneTimer", "")
    xml = []
    free_running = bool(morphs) or any(
        a.cycle is None and (a.target_kind != "transform" or a.target not in triggered) for a in ir_scene.animations)

    def own_timer(seconds):
        """The TimeSensor of the loops of this length (actions marked cyclic), shared by all of them."""
        return defs.get("timer", f"cycle {seconds:.6f}", "", label="CycleTimer")
    if free_running:
        xml.append(f'{indent}<TimeSensor DEF="{timer_def}" cycleInterval="{_fmt(cycle)}" loop="true" />\n')
    for target in sorted(triggered):
        played = [a for a in ir_scene.animations if a.target == target and a.target_kind == "transform"]
        if played:
            xml.append(f'{indent}<TimeSensor DEF="{_trigger_timer_def(defs, target)}" cycleInterval="{_fmt(played[0].cycle or cycle)}" '
                       f'loop="false" startTime="{_NEVER_STARTED}" />\n')
    for seconds in sorted({round(a.cycle, 6) for a in ir_scene.animations if a.cycle is not None and a.target not in triggered}):
        xml.append(f'{indent}<TimeSensor DEF="{own_timer(seconds)}" cycleInterval="{_fmt(seconds)}" loop="true" />\n')
    routes = []
    shared: dict[tuple, list] = {}  # geometries with the same keys and states share one CoordinateInterpolator
    for geometry in morphs:
        signature = (tuple(geometry.morph_keys), hash(tuple(tuple(state) for state in geometry.morph_states)))
        for owner in shared.get(signature, []):
            if owner.morph_keys == geometry.morph_keys and owner.morph_states == geometry.morph_states:
                routes.append((defs.get("coord_interpolator", owner.name, "CI_"), "value_changed",
                               defs.get("coord", geometry.name, "CO_"), "set_point"))
                break
        else:
            shared.setdefault(signature, []).append(geometry)
            node_def = defs.get("coord_interpolator", geometry.name, "CI_")
            keys = " ".join(_fmt_short(key) for key in geometry.morph_keys)
            values = " ".join(_fmt_short_length(value) for state in geometry.morph_states for point in state for value in point)
            xml.append(f'{indent}<CoordinateInterpolator DEF="{node_def}" key="{keys}" keyValue="{values}" />\n')
            routes.append((timer_def, "fraction_changed", node_def, "set_fraction"))
            routes.append((node_def, "value_changed", defs.get("coord", geometry.name, "CO_"), "set_point"))
    for animation in ir_scene.animations:
        if animation.target_kind == "joint":
            humanoid_name, _, joint_name = animation.target.partition(":")
            target_def = _joint_def(defs, humanoid_name, joint_name)
        else:
            target_def = defs.get("transform", animation.target, "OB_")
        keys = " ".join(_fmt(key) for key in animation.keys)
        safe_target = _safe_name(animation.target)
        timer_def = (_trigger_timer_def(defs, animation.target)
                     if animation.target_kind == "transform" and animation.target in triggered
                     else own_timer(round(animation.cycle, 6)) if animation.cycle is not None
                     else defs.get("timer", "SceneTimer", ""))
        if animation.translations:
            node_def = f"PI_{safe_target}"
            xml.append(
                f'{indent}<PositionInterpolator DEF="{node_def}" key="{keys}" '
                f'keyValue="{" ".join(_fmt3_length(value) for value in animation.translations)}" />\n'
            )
            routes.append((timer_def, "fraction_changed", node_def, "set_fraction"))
            routes.append((node_def, "value_changed", target_def, "set_translation"))
        if animation.rotations:
            node_def = f"OI_{safe_target}"
            xml.append(
                f'{indent}<OrientationInterpolator DEF="{node_def}" key="{keys}" '
                f'keyValue="{" ".join(_fmt4(value) for value in animation.rotations)}" />\n'
            )
            routes.append((timer_def, "fraction_changed", node_def, "set_fraction"))
            routes.append((node_def, "value_changed", target_def, "set_rotation"))
        if animation.scales:
            node_def = f"SI_{safe_target}"
            xml.append(
                f'{indent}<PositionInterpolator DEF="{node_def}" key="{keys}" '
                f'keyValue="{" ".join(_fmt3_length(value) for value in animation.scales)}" />\n'
            )
            routes.append((timer_def, "fraction_changed", node_def, "set_fraction"))
            routes.append((node_def, "value_changed", target_def, "set_scale"))
    for from_node, from_field, to_node, to_field in routes:
        xml.append(
            f'{indent}<ROUTE fromNode="{from_node}" fromField="{from_field}" '
            f'toNode="{to_node}" toField="{to_field}" />\n'
        )
    return "".join(xml)


def _sensor_def(defs: _DefNames, instance):
    prefix = "TS_" if instance.interaction.trigger == "click" else "PS_"
    return defs.get("sensor", instance.object_name, prefix)


def _sensor_xml(instance, defs: _DefNames, indent):
    """The TouchSensor or ProximitySensor an object's x3d_trigger asks for, written inside its Transform."""
    interaction = instance.interaction
    description = quoteattr(f"{interaction.action} {interaction.target}".strip())
    if interaction.trigger == "click":
        return f'{indent}<TouchSensor DEF="{_sensor_def(defs, instance)}" description={description} />\n'
    # the sensor sits inside the object's Transform, so the object's scale would scale the box: divide it back out so
    # the box is 2 x radius in world units (rotation still turns it with the object)
    size = " ".join(_fmt_short(2.0 * interaction.radius / max(abs(axis), 1e-6)) for axis in instance.transform.scale)
    return (f'{indent}<ProximitySensor DEF="{_sensor_def(defs, instance)}" description={description} '
            f'center="0 0 0" size="{size}" />\n')


def _tour_xml(tour, defs: _DefNames, indent):
    """The tour rig (a Transform carrying one Viewpoint), its timer and interpolators, and their ROUTEs."""
    keys, total = tour_timeline(tour)
    rig_def = defs.get("transform", "TourRig", "")
    view_def = defs.get("viewpoint", "TourView", "")
    timer_def = defs.get("timer", "TourTimer", "")
    first = tour.stops[0]
    fov = f' fieldOfView="{_fmt(first.field_of_view)}"' if first.field_of_view is not None else ""
    positions, rotations, key_text = [], [], " ".join(_fmt(key) for key in keys)
    for stop in tour.stops:
        positions += [_fmt3_length(stop.transform.translation)] * 2
        rotations += [_fmt4(stop.transform.rotation_axis_angle)] * 2
    loop = tour.loop or tour.autostart
    start_attr = "" if tour.autostart else ' startTime="%s"' % _NEVER_STARTED
    xml = [
        f'{indent}<Transform DEF="{rig_def}" translation="{positions[0]}" rotation="{rotations[0]}">\n',
        f'{indent}  <Viewpoint DEF="{view_def}" description="Tour"{fov} />\n',
        f"{indent}</Transform>\n",
        f'{indent}<TimeSensor DEF="{timer_def}" cycleInterval="{_fmt(max(total, 1e-3))}" loop="{"true" if loop else "false"}"'
        f'{start_attr} />\n',
        f'{indent}<PositionInterpolator DEF="PI_TourRig" key="{key_text}" keyValue="{" ".join(positions)}" />\n',
        f'{indent}<OrientationInterpolator DEF="OI_TourRig" key="{key_text}" keyValue="{" ".join(rotations)}" />\n',
    ]
    routes = [
        (timer_def, "fraction_changed", "PI_TourRig", "set_fraction"),
        (timer_def, "fraction_changed", "OI_TourRig", "set_fraction"),
        ("PI_TourRig", "value_changed", rig_def, "set_translation"),
        ("OI_TourRig", "value_changed", rig_def, "set_rotation"),
        (timer_def, "isActive", view_def, "set_bind"),
    ]
    return "".join(xml), routes


def _interaction_xml(ir_scene, defs: _DefNames, indent):
    """The tour and the ROUTEs from every authored sensor to what it fires (timers come from _animation_xml)."""
    xml, routes = [], []
    if ir_scene.tour is not None and ir_scene.tour.stops:
        tour_text, tour_routes = _tour_xml(ir_scene.tour, defs, indent)
        xml.append(tour_text)
        routes += tour_routes
    animated = {a.target for a in ir_scene.animations if a.target_kind == "transform"}
    for instance in ir_scene.iter_instances():
        interaction = instance.interaction
        if interaction is None:
            continue
        sensor = _sensor_def(defs, instance)
        click = interaction.trigger == "click"
        if interaction.action == "animate" and interaction.target in animated:
            routes.append((sensor, "touchTime" if click else "enterTime",
                           _trigger_timer_def(defs, interaction.target), "set_startTime"))
        elif interaction.action == "tour":
            routes.append((sensor, "touchTime" if click else "enterTime",
                           defs.get("timer", "TourTimer", ""), "set_startTime"))
        elif interaction.action == "viewpoint":
            view_def = defs.get("viewpoint", interaction.target, "CA_")
            if click:
                # a press binds the camera; the release must not unbind it, so only the true edge goes on
                filter_def = defs.get("filter", instance.object_name, "BF_")
                xml.append(f'{indent}<BooleanFilter DEF="{filter_def}" />\n')
                routes.append((sensor, "isActive", filter_def, "set_boolean"))
                routes.append((filter_def, "inputTrue", view_def, "set_bind"))
            else:
                routes.append((sensor, "isActive", view_def, "set_bind"))
    for from_node, from_field, to_node, to_field in routes:
        xml.append(f'{indent}<ROUTE fromNode="{from_node}" fromField="{from_field}" '
                   f'toNode="{to_node}" toField="{to_field}" />\n')
    return "".join(xml)


_SH_FIELD = "sphericalHarmonicsDegree{degree}Coef{coef}"

_FLOAT32 = struct.Struct("<f")
_FLOAT32_MAX = 3.4028234663852886e38


def _float32(value: float) -> float:
    return _FLOAT32.unpack(_FLOAT32.pack(value))[0]


def _fmt_float32(value: float) -> str:
    """Shortest ``%g`` text (6 to 9 significant digits) that reads back as the same float32."""
    target = _float32(_finite(value))
    for digits in (6, 7, 8):
        text = "%.*g" % (digits, target)
        if _float32(float(text)) == target:
            return text
    return "%.9g" % target


def _fmt_exact(values, field: str, node: str) -> str:
    """Space-separated float32-exact text for a GaussianSplats array.

    Splat data is float32 everywhere it comes from (PLY, Blender attributes,
    trainers), and ``%.6f`` is absolute precision: small scales lost most of
    their digits and some rounded to 0. The shortest ``%g`` text that reads
    back as the same float32 costs a few percent more bytes and makes export
    then import bit-exact. Non-finite values would make the file invalid
    against the 4.1 schema, so they stop the export with a message instead.
    """
    flat = list(chain.from_iterable(values)) if values and isinstance(values[0], (tuple, list)) else list(values)
    bad = sum(1 for value in flat if not math.isfinite(value) or abs(value) > _FLOAT32_MAX)
    if bad:
        raise ValueError(f"GaussianSplats '{node}': {bad} non-finite or out-of-float32-range value(s) in {field}; clean the splat data before exporting")
    return " ".join(_fmt_float32(value) for value in flat)


def _behaviour_emission(ir_scene, defs: _DefNames, diagnostics, indent):
    """The scene's behaviour graph as X3D text, or None when the scene has none.

    Runs before anything else takes a DEF: the graph's own names are reserved first, so a node called ``Timer`` in the
    editor is ``Timer`` in the file, and each target gets the DEF its Transform, Viewpoint, light or material is about to
    be written with (``defs.get`` gives one key one name). A ROUTE whose target is not exported is left out and counted:
    nothing is dropped without a line in the head. Sampled animation of a field a ROUTE now drives is not written."""
    graph = getattr(ir_scene, "behaviour", None)
    if graph is None:
        return None
    try:
        from . import behaviour_graph as bg
    except ImportError:  # pragma: no cover - standalone test fallback
        import behaviour_graph as bg
    problems = [p for p in bg.validate(graph) if p["code"] != "unbound-target"]
    for problem in problems:
        diagnostics.append(f"Behaviour graph: {problem['where']}: {problem['message']}; left out.")
    illegal = {p["where"] for p in problems}
    if illegal:
        graph.routes = [r for r in graph.routes
                        if f"ROUTE {r.from_id}.{r.from_field} -> {r.to_id}.{r.to_field}" not in illegal]
    for node in graph.nodes.values():            # the graph's names first
        if node.role != bg.TARGET:
            defs.get("behaviour", node.id, "", label=node.id)
            for inner in node.inner:
                defs.get("behaviour-inner", inner, "", label=inner)
    by_object = {instance.object_name: instance for instance in ir_scene.iter_instances()}
    used_materials = {shape.material_name for instance in by_object.values() for shape in instance.iter_shapes()}
    written_switches = {entry.get("key") for instance in by_object.values() for entry in instance.group_chain or ()
                        if entry.get("node") == "Switch" and entry.get("def")}

    # Identity: a target is written under the name it has in the graph (for an imported file, the DEF it came with), and
    # a placed sensor's parent under the DEF the importer recorded. Asking ``defs`` first fixes that name for the key, so
    # the Transform, Viewpoint, light or material written later gets the same one.
    def def_of_target(node):
        kind, name = node.binding
        instance = by_object.get(name)
        if kind == "transform" and instance is not None:
            return defs.get("transform", name, "", label=node.id)
        if kind == "viewpoint" and instance is not None and instance.viewpoint is not None:
            view = instance.viewpoint
            return defs.get("viewpoint", view.name or view.description or "Viewpoint", "", label=node.id)
        if kind == "light" and instance is not None and instance.light is not None:
            return defs.get("light", instance.light.name, "", label=node.id)
        if kind == "material" and name in used_materials:
            return defs.get("material", name, "", label=node.id)
        if kind == "switch" and name in written_switches:            # the Switch is written back (node board batch 2)
            return defs.get("switch", name, "", label=node.id)
        return None

    for node in graph.nodes.values():
        if node.role == bg.TARGET and node.binding is not None:
            def_of_target(node)
    for name, wanted in getattr(graph, "def_hints", {}).items():
        if name in by_object:
            defs.get("transform", name, "", label=wanted)

    emission = bg.emit(graph, def_of_node=lambda node_id: defs.get("behaviour", node_id, "", label=node_id),
                       def_of_target=def_of_target, indent=indent,
                       object_of_parent=lambda parent: parent if parent in by_object else None)
    defs.behaviour_children = emission.children
    diagnostics.extend(f"Behaviour graph: {message}" for message in emission.diagnostics)
    if emission.dropped_routes:
        diagnostics.append(f"Behaviour graph: {emission.dropped_routes} ROUTE(s) left out because an end is not in the "
                           f"exported file; {emission.written_routes} written.")
    driven = {name for name, field_name in emission.driven if field_name in ("translation", "rotation", "scale")}
    sampled = [a for a in ir_scene.animations if a.target_kind == "transform" and a.target in driven]
    if sampled:
        ir_scene.animations = [a for a in ir_scene.animations if a not in sampled]
        diagnostics.append("Behaviour graph: the keyframes of " + ", ".join(sorted(a.target for a in sampled)) +
                           " are not sampled into interpolators, because the behaviour graph drives those objects.")
    return emission


def _splats_xml(splats, defs: _DefNames, indent, *, version="4.0", output_dir=None):
    """GaussianSplats node for X3D 4.1; a coloured PointSet for earlier versions; an Inline of a
    KHR_gaussian_splatting glb written beside the file when the object asked for one (any version)."""
    splats_def = defs.get("splats", splats.name, "GS_")
    if splats.glb_name and output_dir:
        if not defs.first_use("splatsglb", splats.name):
            return f'{indent}<Inline USE="{splats_def}" />\n'
        payload = splat_glb_bytes(splats)
        glb_name = defs.sidecar(splats.glb_name, hashlib.sha256(payload).hexdigest())
        with open(os.path.join(output_dir, glb_name), "wb") as handle:
            handle.write(payload)
        return f"{indent}<Inline DEF=\"{splats_def}\" url='\"{escape(glb_name)}\"' />\n"
    if version == "4.1":
        if not defs.first_use("splats", splats.name):
            return f'{indent}<GaussianSplats USE="{splats_def}" />\n'
        attrs = [f'DEF="{splats_def}"']
        if splats.color_space != "SRGB_REC709_DISPLAY":
            attrs.append(f'colorSpace="{escape(splats.color_space)}"')
        name = splats.name
        attrs.append(f'positions="{_fmt_exact([p[:3] for p in splats.positions], "positions", name)}"')
        if splats.scales:
            attrs.append(f'scales="{_fmt_exact([v[:3] for v in splats.scales], "scales", name)}"')
        if splats.orientations:
            attrs.append(f'orientations="{_fmt_exact([q[:4] for q in splats.orientations], "orientations", name)}"')
        if splats.opacities:
            attrs.append(f'opacities="{_fmt_exact(splats.opacities, "opacities", name)}"')
        for (degree, coef), values in sorted(splats.sh.items()):
            if values and degree <= splats.sh_degree():
                field = _SH_FIELD.format(degree=degree, coef=coef)
                attrs.append(f'{field}="{_fmt_exact([v[:3] for v in values], field, name)}"')
        return f"{indent}<GaussianSplats {' '.join(attrs)} />\n"
    # 4.0 fallback: centres as a PointSet with the reconstructed base colour
    xml = [f"{indent}<Shape>\n"]
    if not defs.first_use("splats", splats.name):
        xml.append(f'{indent}  <PointSet USE="{splats_def}" />\n')
    else:
        xml.append(f'{indent}  <PointSet DEF="{splats_def}">\n')
        xml.append(f'{indent}    <Coordinate point="{" ".join(_fmt3(p) for p in splats.positions)}" />\n')
        dc = splats.sh.get((0, 0))
        if dc:
            colors = (sh0_to_rgb(c) + (max(0.0, min(1.0, splats.opacities[i])) if i < len(splats.opacities) else 1.0,)
                      for i, c in enumerate(dc))
            xml.append(f'{indent}    <ColorRGBA color="{" ".join(_fmt4(c) for c in colors)}" />\n')
        xml.append(f"{indent}  </PointSet>\n")
    xml.append(f"{indent}</Shape>\n")
    return "".join(xml)


def _meta(name, content):
    return f"    <meta name={quoteattr(name)} content={quoteattr(str(content))} />\n"


# Head meta the export dialog can set, in the order they are written; all but reference take one value.
_DIALOG_META = ("title", "creator", "description", "keywords", "reference", "license")
_SINGLE_VALUED_META = frozenset(_DIALOG_META) - {"reference"}


def _tool_name(generator: str) -> str:
    """A generator string without its trailing version number, so two versions of one tool compare equal."""
    return re.sub(r"\s+v?\d[\w.+-]*$", "", generator.strip())


def head_meta(metadata: IRMetadata, generator: str, diagnostics=()) -> list[tuple[str, str]]:
    """The (name, content) pairs of the head's meta statements, in the order they are written.

    The generator and filename describe this export and come first. Meta read from an imported file follows in
    file order, repeated names included. A value set in the export dialog replaces the imported meta of that
    name, except reference, which is added to the imported ones. When the imported file was written by this
    exporter, its own generator, its ``info`` diagnostics and the licence "NONE" older versions wrote are left
    out: this export writes its own. A pair that repeats an earlier one exactly is written once.
    """
    own_tool = _tool_name(generator)

    def by_this_exporter(name, content):
        return name in ("generator", "translator") and _tool_name(content) == own_tool

    imported = list(metadata.entries)
    from_this_exporter = any(by_this_exporter(name, content) for name, content in imported)
    dialog = {name: getattr(metadata, name) for name in _DIALOG_META if getattr(metadata, name, None)}
    pairs = [("generator", generator)]
    if metadata.filename:
        pairs.append(("filename", metadata.filename))
    replaced = set()
    for name, content in imported:
        if name in ("filename", RECEIPT_META) or by_this_exporter(name, content):
            continue   # an imported receipt line describes the file it came from; this export writes its own
        if from_this_exporter and (name == "info" or (name == "license" and content == "NONE")):
            continue
        if name in _SINGLE_VALUED_META and name in dialog:
            if name not in replaced:
                pairs.append((name, dialog[name]))
                replaced.add(name)
            continue
        pairs.append((name, content))
    pairs.extend((name, dialog[name]) for name in _DIALOG_META if name in dialog and name not in replaced)
    pairs.extend(("info", message) for message in diagnostics)
    unique = []
    for pair in pairs:
        if pair not in unique:
            unique.append(pair)
    return unique


# X3DUOM 4.0 component levels of the VolumeRendering nodes above level 1
_VOLUME_LEVELS = {**dict.fromkeys(("SegmentedVolumeData", "IsoSurfaceVolumeData", "BoundaryEnhancementVolumeStyle",
                                   "EdgeEnhancementVolumeStyle", "ProjectionVolumeStyle", "SilhouetteEnhancementVolumeStyle",
                                   "ToneMappedVolumeStyle"), 2),
                  **dict.fromkeys(("BlendedVolumeStyle", "CartoonVolumeStyle", "ComposedVolumeStyle", "ShadedVolumeStyle"), 3)}


def _components(ir_scene: IRScene, version: str, look=None) -> list[tuple[str, int]]:
    """(name, level) of every component statement the Immersive header needs, sorted by name.

    PhysicalMaterial (Shape 2) and UnlitMaterial (Shape 1) are left out of the
    Immersive node list in Annex E Table E.3 and in X3DUOM, although Table E.2
    gives Immersive Shape level 2; declaring Shape level 2 is conformant under
    both readings. Every Shape written for a mesh or a skin carries one of the
    two (the default appearance is a PhysicalMaterial); the 4.0 splat PointSet
    has no Appearance. Circle2D is Geometry2D level 2; Immersive has level 1.
    """
    components = {}
    if getattr(ir_scene, "physics", None):
        components["RigidBodyPhysics"] = 2      # joints are level 2; Immersive has no RigidBodyPhysics
    if version == "4.1" and ir_scene.splats:
        components["GaussianSplats"] = 1
    if ir_scene.humanoids:
        components["HAnim"] = 2 if any(humanoid.motions for humanoid in ir_scene.humanoids) else 1   # HAnimMotion: 2
    geometries = ir_scene.geometry_by_name()
    materials = ir_scene.material_by_name()
    look = look if look is not None else _PLAIN_LOOK
    if ir_scene.background is not None and getattr(ir_scene.background, "node", "") == "TextureBackground":
        components["EnvironmentalEffects"] = 3      # TextureBackground; Immersive has level 2 (Fog, Background)
    humanoids = {humanoid.name: humanoid for humanoid in ir_scene.humanoids}
    for instance in ir_scene.iter_instances():
        shapes = list(instance.iter_shapes())
        humanoid = humanoids.get(instance.humanoid_name)
        if shapes or (humanoid is not None and humanoid.skin_shapes):
            components["Shape"] = max(2, components.get("Shape", 0))
        if any(shape.geometry_name not in geometries and shape.geometry_hint == "Circle2D" for shape in shapes):
            components["Geometry2D"] = 2
        written = [geometries[shape.geometry_name] for shape in shapes if shape.geometry_name in geometries]
        # QuadSet / IndexedQuadSet (node board batch 8) are CADGeometry level 1, PointProperties Shape level 5: neither
        # is in Immersive
        if any(_quad_set_layout(geometry) is not None for geometry in written):
            components["CADGeometry"] = max(1, components.get("CADGeometry", 0))
        if instance.point_properties and any(geometry.is_points for geometry in written):
            components["Shape"] = 5
        # a TwoSidedMaterial (node board batch 9) is Shape level 4
        two_sided = [materials.get(shape.material_name) for shape in shapes if shape.material_name]
        if any(m is not None and m.two_sided is not None and _is_classic(m, look) for m in two_sided):
            components["Shape"] = max(4, components.get("Shape", 0))
        # GeoLocation, GeoLOD and GeoElevationGrid written back (node board batch 3): Geospatial level 1, not in Immersive
        if any(str(entry.get("node", "")).startswith("Geo") for entry in instance.group_chain or ()) or any(
                (shape.primitive or {}).get("node") == "GeoElevationGrid" for shape in shapes):
            components["Geospatial"] = 1
        if instance.rigid_body is not None:
            components["RigidBodyPhysics"] = 2      # not in Immersive; the joints are level 2
        # the CAD product structure (node board batch 12): CADGeometry level 2; StaticGroup is Grouping level 3
        if instance.cad is not None and (instance.cad.get("node") or instance.cad.get("face")):
            components["CADGeometry"] = 2
        if any(entry.get("node") == "StaticGroup" for entry in instance.group_chain or ()):
            components["Grouping"] = 3
        if instance.viewpoint is not None and getattr(instance.viewpoint, "ortho_extents", None) is not None:
            components["Navigation"] = 3   # OrthoViewpoint is Navigation level 3; Immersive gives level 2
        interaction = instance.interaction
        if interaction is not None:
            # X_ITE 16.7.1 ignores a TouchSensor in a file that does not declare its component
            components["PointingDeviceSensor" if interaction.trigger == "click" else "EnvironmentalSensor"] = 1
            if interaction.trigger == "click" and interaction.action == "viewpoint":
                components["EventUtilities"] = 1
    # a browser ignores the nodes of a component the file does not declare, so a volume needs its two (neither is in Immersive)
    texts = [text for instance in ir_scene.iter_instances() for text in instance.carried] + list(getattr(ir_scene, "carried_root", None) or [])
    if any("VolumeData" in text for text in texts):
        nodes = {name for text in texts if "VolumeData" in text for name in re.findall(r"<(\w*(?:Volume\w+|Texture3D))\b", text)}
        components["VolumeRendering"] = max((_VOLUME_LEVELS.get(name, 1) for name in nodes), default=1)
        components["Texturing3D"] = 2 if "ImageTexture3D" in nodes else 1
    return sorted(components.items())


def _geometries_by_material_kind(ir_scene: IRScene, display_materials=None) -> tuple[set, set]:
    """Names of the geometries drawn with a material whose colours X_ITE reads as display values (``display_materials``,
    by default the UnlitMaterials), and of those drawn with anything else."""
    unlit_materials = ({material.name for material in ir_scene.materials if material.unlit}
                       if display_materials is None else set(display_materials))
    unlit, other = set(), set()

    def visit(instances):
        for instance in instances:
            for shape in instance.iter_shapes():
                if shape.geometry_name:
                    (unlit if shape.material_name in unlit_materials else other).add(shape.geometry_name)
            visit(instance.children)

    visit(ir_scene.instances)
    for humanoid in ir_scene.humanoids:
        for shape in humanoid.skin_shapes:
            if shape.geometry_name:
                (unlit if shape.material_name in unlit_materials else other).add(shape.geometry_name)
    return unlit, other


def with_display_colours(ir_scene: IRScene, colour_space: str) -> IRScene:
    """``ir_scene`` with its UnlitMaterial colours in X3D's display encoding under ``colour_space`` 'SRGB'.

    X_ITE draws an UnlitMaterial emissiveColor of 0.5 as 128, in display space (measured 12 Nov 2026, X_ITE 16.7.1),
    while Blender holds linear colours, so they are sRGB-encoded. The per-vertex colours (ColorRGBA) of a geometry
    drawn only with an UnlitMaterial are encoded the same way: the importer turned such a Color into linear values
    (set_new_float_color_attribute), so writing them unchanged darkened every round trip (an aurora ribbon's
    0.456 0.086 0.599 came back as 0.176 0.008 0.317). The same holds for the vertex colours of geometry drawn only
    with a Material (the classic model, ``ir_scene.material_model``): X_ITE reads them as display values. The Material's
    own colours are encoded where it is written (_classic_material_xml). PhysicalMaterial colours, and the vertex
    colours of geometry drawn with one, stay linear: X_ITE lights them the glTF way and the importer keeps them as
    given. Under 'AS_IS' the scene is returned unchanged.
    """
    look = _Look(classic=ir_scene.material_model == "classic", colour_space=colour_space,
                 forced=ir_scene.material_model_forced)
    if colour_space != "SRGB" or not any(material.unlit or _is_classic(material, look) for material in ir_scene.materials):
        return ir_scene
    materials = []
    for material in ir_scene.materials:
        if material.unlit:
            colour = tuple(material.emissive_color)
            material = replace(material, emissive_color=display_colour(colour[:3], colour_space) + tuple(colour[3:]))
        materials.append(material)
    drawn_display = {m.name for m in ir_scene.materials if m.unlit or _is_classic(m, look)}
    shown, other = _geometries_by_material_kind(ir_scene, drawn_display)
    encode = shown - other
    geometries = [
        replace(geometry, color=[display_colour(c[:3], colour_space) + tuple(c[3:]) for c in geometry.color])
        if geometry.name in encode and geometry.color else geometry
        for geometry in ir_scene.geometries
    ]
    return replace(ir_scene, materials=materials, geometries=geometries)


def export_ir_scene(file, ir_scene: IRScene, *, generator: str = "io_scene_x3d", version: str = "4.0",
                    colour_space: str = "AS_IS", receipt_meta: str | None = None) -> None:
    """Write ``ir_scene`` as an X3D 4.0 (or 4.1 draft) XML document to ``file``.

    With ``version`` "4.1" Gaussian splats are written as the GaussianSplats
    node (component GaussianSplats level 1); with "4.0" they degrade to a
    coloured PointSet and a diagnostic says so. ``colour_space`` 'SRGB' writes
    UnlitMaterial colours sRGB-encoded (see ``with_display_colours``).
    """
    if version not in {"4.0", "4.1"}:
        raise ValueError(f"Unsupported X3D version for the modern writer: {version!r}")
    nonfinite_before = nonfinite_count()
    ir_scene = with_display_colours(ir_scene, colour_space)
    look = _Look(classic=ir_scene.material_model == "classic", colour_space=colour_space,
                 forced=ir_scene.material_model_forced)
    diagnostics = list(ir_scene.diagnostics)
    if version == "4.0" and ir_scene.splats:
        diagnostics.append(
            f"{len(ir_scene.splats)} Gaussian splat object(s) written as PointSet (centres and colours only: scale, "
            "opacity and anisotropy are lost) because X3D 4.0 has no GaussianSplats node; set Export > X3D Version to "
            "'X3D 4.1 draft (GaussianSplats)' to write the GaussianSplats node."
        )

    write = file.write
    output_dir = None
    output_name = getattr(file, "name", None)
    if output_name and not str(output_name).startswith("<"):
        output_dir = os.path.dirname(os.path.abspath(output_name))

    write('<?xml version="1.0" encoding="UTF-8"?>\n')
    write(f'<!DOCTYPE X3D PUBLIC "ISO//Web3D//DTD X3D {version}//EN" "https://www.web3d.org/specifications/x3d-{version}.dtd">\n')
    write(
        f'<X3D version="{version}" profile="Immersive" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema-instance" '
        f'xsd:noNamespaceSchemaLocation="https://www.web3d.org/specifications/x3d-{version}.xsd">\n'
    )
    write("  <head>\n")
    for name, level in _components(ir_scene, version, look):
        write(f'    <component name="{name}" level="{level}" />\n')
    defs = _DefNames()
    defs.carried = _Carried(ir_scene, defs, diagnostics)       # before anything is named: carried DEFs are reserved
    defs.diagnostics = diagnostics
    _name_cad(ir_scene, defs)                                  # then the CAD nodes' own DEFs, as the file wrote them
    behaviour = _behaviour_emission(ir_scene, defs, diagnostics, "    ")
    if behaviour is not None:
        defs.carried.yield_to("".join(behaviour.root), "".join(behaviour.routes))
    for name, content in head_meta(ir_scene.metadata, generator, diagnostics):
        write(_meta(name, content))
    if receipt_meta:
        write(_meta(RECEIPT_META, receipt_meta))   # the loss receipt's line (receipt.py): scene content only, stable
    write("  </head>\n")
    write("  <Scene>\n")

    geometries = ir_scene.geometry_by_name()
    materials = ir_scene.material_by_name()
    # An imported scene gets the headlight its file had (a browser's headlight lights the same faces whether or not the
    # file has lights; X3D's default is on); a scene made in Blender has none when it has lights of its own.
    headlight = ir_scene.headlight if ir_scene.headlight is not None else not ir_scene.has_lights()
    write(_world_info_xml(getattr(ir_scene, "metadata_hosts", ()), defs, "    ", diagnostics))
    write(
        f'    <NavigationInfo headlight="{"true" if headlight else "false"}" '
        "type='\"EXAMINE\" \"ANY\"' />\n"
    )
    if ir_scene.background is not None:
        write(_background_xml(ir_scene.background, "    ", output_dir=output_dir))
    elif ir_scene.background_color is not None:
        write(f'    <Background skyColor="{_fmt3(ir_scene.background_color)}" />\n')
    if getattr(ir_scene, "fog", None) is not None:
        write(_fog_xml(ir_scene.fog, "    "))
    humanoids = {humanoid.name: humanoid for humanoid in ir_scene.humanoids}
    splats = ir_scene.splats_by_name()
    def write_root(instance, root_indent):
        return _instance_xml(instance, geometries, materials, defs, root_indent, output_dir=output_dir, humanoids=humanoids,
                             splats=splats, version=version, look=look, collections=ir_scene.collections)
    # a body or a hinge's empty is written inside the RigidBodyCollection, not as a Transform of its own
    plain = [instance for instance in ir_scene.instances if instance.rigid_body is None and instance.rigid_joint is None]
    write(_grouped_xml([(instance, _own_groups(instance, [])) for instance in plain], write_root, defs, "    "))
    write(_rigid_bodies_xml(ir_scene, geometries, materials, defs, "    ", output_dir=output_dir, look=look))
    write(defs.carried.xml(ir_scene.carried_root, "    "))
    write("".join(f"    {route}\n" for route in defs.carried.routes))
    write(_animation_xml(ir_scene, defs, "    "))
    write(_interaction_xml(ir_scene, defs, "    "))
    if behaviour is not None:
        write("".join(behaviour.root))
        write("".join(behaviour.routes))
    if getattr(ir_scene, "physics", None):
        write(physics_xml(ir_scene.physics, defs, "    ", lambda name: defs.get("transform", name, "OB_")))

    write("  </Scene>\n")
    write("</X3D>\n")
    replaced = nonfinite_count() - nonfinite_before
    if replaced:
        logging.getLogger(__name__).warning(
            "%d NaN or infinite number(s) in the scene were written as 0 (X3D has no such literal)", replaced)
