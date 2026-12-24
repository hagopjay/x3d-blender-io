# SPDX-License-Identifier: GPL-3.0-or-later
"""Voxels in X3D: the pure half of the volume bridge (numpy only, no bpy).

A density is written as VolumeData whose voxels are an NRRD file inside the X3D, as a data: URL of an ImageTexture3D.
NRRD is what X_ITE reads natively, and what 3D Slicer and ParaView open, so the numbers never pass through 8-bit pixels.

Browsers bring 16-bit and float voxels to 8 bits by dividing by 256 (X_ITE 16.7.1, NRRDParser.raw), so values from 0 to 1
would all draw as nothing. The stored numbers are therefore the data times a power of two that fills that range. Such a
product is exact in binary floating point and in shifted integers, so the reader gets back the very bits it was given.
Only a field with negative values needs an offset as well; then the largest error is reported, not assumed.

Array order everywhere: values[z, y, x], in the local frame of the node.
"""

import base64
import binascii
import gzip
import math
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr

import numpy as np

NAME = "x3d-blender-io.volume"
SLICES = 400            # planes X_ITE stacks through the box's diagonal at its default quality (alpha is per plane)
LARGEST = 1 << 26       # voxels read from a file; a header that asks for more is refused before memory is taken
_TYPES = {"uint8": ("uint8", "unsigned char", "uchar", "uint8_t"), "uint16": ("uint16", "unsigned short", "ushort", "uint16_t"),
          "int16": ("int16", "short", "signed short", "int16_t"), "uint32": ("uint32", "unsigned int", "uint", "uint32_t"),
          "int8": ("int8", "signed char", "int8_t"), "int32": ("int32", "int", "signed int", "int32_t"),
          "float32": ("float",), "float64": ("double",)}


class VolumeError(ValueError):
    """A volume that cannot be read or written, said in a sentence."""


# -- storing numbers so that they are exact and visible ----------------------------------------------------------------

def store(values):
    """(stored array, factor, offset) with values == stored / factor + offset. factor is a power of two."""
    v = np.asarray(values, np.float32)
    if not np.isfinite(v).all():
        raise VolumeError("the grid holds values that are not finite")
    low, high = float(v.min()), float(v.max())
    offset = low if low < 0 else 0.0
    if offset:
        v = (v.astype(np.float64) - offset).astype(np.float32)
        high = float(v.max())
    if high <= 0:
        return np.zeros(v.shape, np.uint8), 1.0, offset
    if not offset and high <= 65535 and np.array_equal(v, np.rint(v)):
        kind, top = (np.uint8, 256) if high <= 255 else (np.uint16, 65536)
        shift = 0
        while high * 2 ** (shift + 1) < top:
            shift += 1
        return (v * 2.0**shift).astype(kind), 2.0**shift, 0.0
    power = 15 - math.frexp(high)[1] + 1        # the largest value lands in 32768 .. 65535
    stored = np.ldexp(v, power)
    if stored.max() >= 65536:
        power -= 1
        stored = np.ldexp(v, power)
    if not np.array_equal(np.ldexp(stored, -power), v):     # only values some 2**100 apart can lose bits
        raise VolumeError("the grid's values span more than 32-bit floats can scale without loss")
    return stored, 2.0**power, offset


def restore(stored, factor=1.0, offset=0.0):
    v = np.asarray(stored, np.float64) / factor
    return (v + offset).astype(np.float32) if offset else v.astype(np.float32)


def shown(stored):
    """What a browser's 8-bit texture holds for these stored numbers, from 0 to 1."""
    s = np.asarray(stored)
    return np.floor(s if s.dtype == np.uint8 else s / 256.0) / 255.0


def full_scale(kind):
    """The stored number that draws as 1."""
    return 255.0 if np.dtype(kind) == np.uint8 else 65280.0


# -- NRRD ---------------------------------------------------------------------------------------------------------------

def nrrd(stored, spacing=(1.0, 1.0, 1.0), notes=None):
    """NRRD bytes, gzip-compressed, the same for the same input. ``spacing`` is per axis x, y, z; voxels are centred."""
    s = np.asarray(stored)
    kind = {"uint8": "uint8", "uint16": "uint16", "float32": "float"}[s.dtype.name]
    d, h, w = s.shape
    origin = [-(n - 1) / 2 * g for n, g in zip((w, h, d), spacing)]
    row = lambda v: "(" + ",".join(f"{x:.9g}" for x in v) + ")"  # noqa: E731
    steps = " ".join(row([g if k == i else 0 for k in range(3)]) for i, g in enumerate(spacing))
    lines = ["NRRD0004", "# written by x3d-blender-io", f"type: {kind}", "dimension: 3", "space dimension: 3", f"sizes: {w} {h} {d}",
             f"space directions: {steps}", "kinds: domain domain domain", "endian: little", "encoding: gzip", f"space origin: {row(origin)}"]
    lines += [f"{k}:={v}" for k, v in (notes or {}).items()]
    body = gzip.compress(s.astype(s.dtype.newbyteorder("<")).tobytes(), 9, mtime=0)
    return ("\n".join(lines) + "\n\n").encode("ascii", "replace") + body


def read_nrrd(data):
    """(stored[z, y, x], fields) of an NRRD with 1 to 3 axes, or 4 when the first is colour (its first channel is read)."""
    if not data.startswith(b"NRRD"):
        raise VolumeError("not an NRRD file")
    cut = re.search(rb"\r?\n\r?\n", data)
    if cut is None:
        raise VolumeError("an NRRD file with a detached header or no data")
    fields = {}
    for line in data[: cut.start()].decode("ascii", "replace").splitlines()[1:]:
        if line.startswith("#"):
            continue
        key, sep, value = line.partition(":=") if ":=" in line else line.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()
    if "data file" in fields or "datafile" in fields:
        raise VolumeError("an NRRD file whose data is in another file")
    kind = next((k for k, names in _TYPES.items() if fields.get("type", "").lower() in names), None)
    if kind is None:
        raise VolumeError(f"NRRD type {fields.get('type')!r} is not read")
    try:
        sizes = [int(n) for n in fields.get("sizes", "").split()]
    except ValueError:
        sizes = []
    if not 1 <= len(sizes) <= 4 or min(sizes) < 1 or (len(sizes) == 4 and sizes[0] > 4):
        raise VolumeError(f"NRRD sizes {fields.get('sizes')!r} are not read")
    count = math.prod(sizes)
    if count > LARGEST:
        raise VolumeError(f"the volume has {count:,} voxels; at most {LARGEST:,} are read")
    dtype = np.dtype(kind).newbyteorder(">" if fields.get("endian", "little").lower() == "big" else "<")
    body, encoding, need = data[cut.end():], fields.get("encoding", "raw").lower(), count * dtype.itemsize
    if encoding in ("gz", "gzip"):
        import zlib
        try:
            body = zlib.decompressobj(31).decompress(body, need + 1)        # never more than the header promised
        except zlib.error as e:
            raise VolumeError(f"the NRRD data does not unpack: {e}") from None
    elif encoding in ("ascii", "txt", "text"):
        body = np.array(body.split()[: count + 1], dtype=np.float64).astype(dtype).tobytes()
    elif encoding == "hex":
        body = binascii.unhexlify(b"".join(body.split()))
    elif encoding != "raw":
        raise VolumeError(f"NRRD encoding {encoding!r} is not read")
    if len(body) != need:
        raise VolumeError(f"the NRRD data has {len(body)} bytes where its header asks for {need}")
    flat = np.frombuffer(body, dtype).astype(kind)
    if len(sizes) == 4:
        channels, sizes = sizes[0], sizes[1:]
        flat = flat.reshape(-1, channels)[:, 0]
    w, h, d = (sizes + [1, 1])[:3]
    return flat.reshape(d, h, w), fields


# -- the transfer function -----------------------------------------------------------------------------------------------

def encode(linear):
    c = np.clip(np.asarray(linear, float), 0, 1)
    return np.where(c <= 0.0031308, 12.92 * c, 1.055 * c ** (1 / 2.4) - 0.055)


def decode(srgb):
    c = np.clip(np.asarray(srgb, float), 0, 1)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def plane_step(dimensions):
    """How far apart the browser's planes are, in the volume's own units: opacity in X3D is per plane."""
    return math.sqrt(sum(float(d) ** 2 for d in dimensions)) / (SLICES - 1)


def table(color, extinction, step):
    """256 RGBA pixels (0 to 255) from linear colour (256, 3) and extinction per unit length (256,)."""
    alpha = 1 - np.exp(-np.maximum(np.asarray(extinction, float), 0) * step)
    pixels = np.rint(np.concatenate([encode(color), alpha[:, None]], 1) * 255).astype(int)
    seen = np.flatnonzero(pixels[:, 3])
    if len(seen):       # a clear pixel takes the colour of its nearest visible neighbour, so that blending does not darken edges
        i = np.arange(len(pixels))
        after = seen[np.minimum(np.searchsorted(seen, i), len(seen) - 1)]
        before = seen[np.maximum(np.searchsorted(seen, i, "right") - 1, 0)]
        pixels[:, :3] = pixels[np.where(abs(after - i) <= abs(i - before), after, before), :3]
    return pixels


def same_look(a, b, slack=3):
    """Whether two tables draw alike: opacity everywhere, colour where there is any."""
    a, b = np.asarray(a), np.asarray(b)
    if a.shape != b.shape:
        return False
    gap = np.abs(a - b)
    weight = np.maximum(a[:, 3], b[:, 3])[:, None] / 255
    return bool(gap[:, 3].max() <= slack and (gap[:, :3] * weight).max() <= slack)


def untable(pixels, step):
    p = np.asarray(pixels, float) / 255
    return decode(p[:, :3]), -np.log1p(-np.minimum(p[:, 3], 0.9990)) / step


# -- the node -----------------------------------------------------------------------------------------------------------

def _floats(v):
    return " ".join(repr(float(x)) for x in v)


def volume_xml(stored, spacing, factor=1.0, offset=0.0, grid="density", background=0.0, pixels=None, name="", metadata=""):
    """The VolumeData element. ``metadata`` is the XML of one Metadata* node kept inside this node's own set."""
    d, h, w = stored.shape
    size = [w * spacing[0], h * spacing[1], d * spacing[2]]
    data = nrrd(stored, spacing, {"grid": grid, "factor": repr(float(factor)), "offset": repr(float(offset))})
    text = lambda v: quoteattr('"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"')  # noqa: E731
    out = [f"<VolumeData{' DEF=' + quoteattr(name) if name else ''} dimensions=\"{_floats(size)}\">"]
    out.append(f'<MetadataSet containerField="metadata" name="{NAME}">'
               f'<MetadataString name="grid" value={text(grid)}/>'
               f'<MetadataDouble name="factor" value="{float(factor)!r}"/><MetadataDouble name="offset" value="{float(offset)!r}"/>'
               f'<MetadataDouble name="background" value="{float(background)!r}"/><MetadataDouble name="voxel" value="{_floats(spacing)}"/>'
               f"{metadata}</MetadataSet>")
    if pixels is not None:
        image = " ".join(str(int.from_bytes(bytes(int(c) for c in p), "big")) for p in pixels)     # decimal: x3d.py reads no hexadecimal
        out.append('<OpacityMapVolumeStyle><PixelTexture containerField="transferFunction" repeatS="false" repeatT="false" '
                   f'image="{len(pixels)} 1 4 {image}"/></OpacityMapVolumeStyle>')
    url = '"data:application/octet-stream;base64,' + base64.b64encode(data).decode("ascii") + '"'
    out.append(f'<ImageTexture3D containerField="voxels" repeatS="false" repeatT="false" repeatR="false" url={quoteattr(url)}/></VolumeData>')
    return "".join(out)


def _numbers(text, count=None):
    v = [float(x) for x in (text or "").replace(",", " ").split()]
    if count is not None and len(v) != count:
        raise VolumeError(f"expected {count} numbers, found {len(v)}")
    return v


def _pixel_ints(text):
    head = text.replace(",", " ").split()
    return [int(t, 0) for t in head]


def _open(url, folder):
    import os
    m = re.match(r"data:[^,]*?(;base64)?,", url)
    if m:
        try:
            return base64.b64decode(url[m.end():], validate=True) if m.group(1) else url[m.end():].encode("latin-1")
        except (binascii.Error, UnicodeEncodeError) as e:
            raise VolumeError(f"the voxels' data: URL does not decode: {e}") from None
    if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]+:", url) or folder is None:
        raise VolumeError("the voxels are not beside the file; nothing is fetched")
    base = os.path.realpath(folder)
    path = os.path.realpath(os.path.join(base, url))
    if os.path.commonpath([base, path]) != base or not os.path.isfile(path):
        raise VolumeError(f"{url!r} is not a file beside the scene")
    if os.path.getsize(path) > 8 * LARGEST:
        raise VolumeError(f"{url!r} is too large")
    with open(path, "rb") as f:
        return f.read()


def _urls(text):
    found = re.findall(r'"((?:[^"\\]|\\.)*)"', text or "")
    return found or ([text.strip()] if (text or "").strip() else [])


def read_volume(xml, folder=None):
    """What a VolumeData element says, as a dict: values[z, y, x], spacing, grid, background, pixels or None, exact
    (False when all the file had was 8-bit pixels of unknown scale), name, metadata (elements it carried of its own)."""
    root = ET.fromstring(xml) if isinstance(xml, str) else xml
    if root.tag != "VolumeData":
        raise VolumeError(f"{root.tag} is not read as a volume")
    if any(e.get("USE") for e in root.iter()):
        raise VolumeError("the volume uses nodes defined elsewhere")
    styles = [c for c in root if c.tag.endswith("VolumeStyle")]
    if len(styles) > 1 or (styles and styles[0].tag != "OpacityMapVolumeStyle"):
        raise VolumeError(f"{styles[-1].tag} has no counterpart in a Blender volume")
    size = _numbers(root.get("dimensions", "1 1 1"), 3)
    if min(size) <= 0 or not all(map(math.isfinite, size)):
        raise VolumeError("the volume has no size")
    voxels = next((c for c in root if c.tag in ("ImageTexture3D", "PixelTexture3D")), None)
    if voxels is None:
        raise VolumeError("the volume has no voxels")
    notes, own, mine = {}, [], root.find(f"MetadataSet[@name='{NAME}']")
    if mine is not None:
        for m in mine:
            if m.get("name") in ("grid", "factor", "offset", "background", "voxel") and m.tag in ("MetadataString", "MetadataDouble"):
                notes[m.get("name")] = m.get("value", "")
            else:
                own.append(m)
    own += [c for c in root if c.tag.startswith("Metadata") and c is not mine]
    if voxels.tag == "PixelTexture3D":
        v = _pixel_ints(voxels.get("image", "0 0 0 0"))
        c, w, h, d = (v + [0] * 4)[:4]
        if min(c, w, h, d) < 1 or c > 4 or w * h * d > LARGEST or len(v) != 4 + w * h * d:
            raise VolumeError("the voxels' image does not hold what its header says")
        stored = (np.array(v[4:], np.int64) >> (8 * (c - 1)) & 255).astype(np.uint8).reshape(d, h, w)
        factor, offset, exact = 255.0, 0.0, False
    else:
        problem = None
        for url in _urls(voxels.get("url")):
            try:
                stored, fields = read_nrrd(_open(url, folder))
                break
            except VolumeError as e:
                problem = problem or e
        else:
            raise problem or VolumeError("the voxels have no url")
        factor, offset, exact = float(fields.get("factor", 1.0)), float(fields.get("offset", 0.0)), True
    if "factor" in notes:
        factor, offset, exact = _numbers(notes["factor"], 1)[0], _numbers(notes.get("offset", "0"), 1)[0], True
    if not factor or not math.isfinite(factor) or not math.isfinite(offset):
        raise VolumeError("the volume's scale is not a number")
    d, h, w = stored.shape
    spacing = [size[0] / w, size[1] / h, size[2] / d]
    if "voxel" in notes and np.allclose(_numbers(notes["voxel"], 3), spacing, rtol=1e-5):
        spacing = _numbers(notes["voxel"], 3)
    pixels = None
    if styles:
        t = next((c for c in styles[0] if c.tag == "PixelTexture"), None)
        if t is None and len(styles[0]):
            raise VolumeError("the colour table is not a PixelTexture")
        if t is not None:
            p = _pixel_ints(t.get("image", "0 0 0"))
            if len(p) < 4 or p[2] not in (3, 4) or len(p) != 3 + p[0] * p[1]:
                raise VolumeError("the colour table does not hold what its header says")
            n, c = p[0], p[2]
            row = np.array(p[3 : 3 + n], np.int64)
            pixels = np.stack([row >> (8 * (c - 1 - k)) & 255 if k < c else np.full(n, 255) for k in range(4)], 1).astype(int)
    grid = _urls(notes.get("grid", ""))
    return {"values": restore(stored, factor, offset), "stored": stored, "factor": factor, "offset": offset, "spacing": spacing, "exact": exact,
            "grid": (grid[0] if grid else "") or "density", "background": _numbers(notes.get("background", "0"), 1)[0], "pixels": pixels,
            "name": root.get("DEF", ""), "metadata": own}
