# SPDX-License-Identifier: GPL-3.0-or-later
"""Gaussian splats out of Blender 5.3, which imports and renders them but has no exporter and breaks them on Apply
Transform.

read / write_cloud   Blender's native splat PointCloud <-> plain arrays
transform            move, turn and scale splats correctly: centre, covariance axes and spherical harmonics together
from_mesh            any mesh as splats, carrying whatever colours it has (bake Cycles light first and the splats keep
                     it)
write_spz            Niantic SPZ version 3
fragment             X3D 4.1 GaussianSplats
"""

import gzip
import struct
from dataclasses import dataclass, replace

import bpy
import numpy as np

from .core import ArsenalError, Fragment, el, evaluated_mesh, nmtoken, nums, srgb

SH0 = 0.28209479177387814
_ZUP_TO_YUP = np.array([[1.0, 0, 0], [0, 0, 1], [0, -1, 0]])


@dataclass
class Splats:
    positions: np.ndarray  # (N, 3)
    scales: np.ndarray  # (N, 3) linear standard deviations
    rotations: np.ndarray  # (N, 4) x y z w
    opacity: np.ndarray  # (N,) 0..1
    sh: np.ndarray  # (N, (degree + 1)^2, 3); 3DGS basis and sign

    def __len__(self):
        return len(self.positions)

    @property
    def degree(self):
        return int(np.sqrt(self.sh.shape[1])) - 1


# -- rotations
# -----------------------------------------------------------------------------------------------------------


def matrix_to_quat(m):
    """(N, 3, 3) rotations to x y z w, without branches that lose precision near 180 degrees."""
    m = np.asarray(m, dtype=np.float64)
    t = np.stack(
        [
            1 + m[:, 0, 0] - m[:, 1, 1] - m[:, 2, 2],
            1 - m[:, 0, 0] + m[:, 1, 1] - m[:, 2, 2],
            1 - m[:, 0, 0] - m[:, 1, 1] + m[:, 2, 2],
            1 + m[:, 0, 0] + m[:, 1, 1] + m[:, 2, 2],
        ],
        1,
    )
    k = t.argmax(1)
    a, b, c = m[:, 2, 1] - m[:, 1, 2], m[:, 0, 2] - m[:, 2, 0], m[:, 1, 0] - m[:, 0, 1]
    xy, xz, yz = m[:, 0, 1] + m[:, 1, 0], m[:, 0, 2] + m[:, 2, 0], m[:, 1, 2] + m[:, 2, 1]
    rows = np.stack(
        [
            np.stack([t[:, 0], xy, xz, a], 1),
            np.stack([xy, t[:, 1], yz, b], 1),
            np.stack([xz, yz, t[:, 2], c], 1),
            np.stack([a, b, c, t[:, 3]], 1),
        ],
        1,
    )
    q = rows[np.arange(len(m)), k]
    return q / np.linalg.norm(q, axis=1, keepdims=True)


def quat_multiply(a, b):
    ax, ay, az, aw = np.moveaxis(np.asarray(a, float), -1, 0)
    bx, by, bz, bw = np.moveaxis(np.asarray(b, float), -1, 0)
    return np.stack(
        [
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz,
        ],
        -1,
    )


def sh_basis(d, degree):
    """Real spherical harmonics in the order and signs 3D Gaussian Splatting files use."""
    x, y, z = np.moveaxis(d, -1, 0)
    cols = [np.full_like(x, SH0)]
    if degree >= 1:
        c = 0.4886025119029199
        cols += [-c * y, c * z, -c * x]
    if degree >= 2:
        cols += [
            1.0925484305920792 * x * y,
            -1.0925484305920792 * y * z,
            0.31539156525252005 * (3 * z * z - 1),
            -1.0925484305920792 * x * z,
            0.5462742152960396 * (x * x - y * y),
        ]
    if degree >= 3:
        cols += [
            -0.5900435899266435 * y * (3 * x * x - y * y),
            2.890611442640554 * x * y * z,
            -0.4570457994644658 * y * (5 * z * z - 1),
            0.3731763325901154 * z * (5 * z * z - 3),
            -0.4570457994644658 * x * (5 * z * z - 1),
            1.445305721320277 * z * (x * x - y * y),
            -0.5900435899266435 * x * (x * x - 3 * y * y),
        ]
    return np.stack(cols, -1)


def sh_rotation(rotation, degree):
    """M with sh' = M sh, so that the turned splat shows direction R d what the original showed d. Solved, not
    tabulated."""
    d = np.random.default_rng(7).normal(size=(256, 3))
    d /= np.linalg.norm(d, axis=1, keepdims=True)
    return np.linalg.lstsq(sh_basis(d, degree), sh_basis(d @ np.asarray(rotation), degree), rcond=None)[0]


def transform(splats, matrix):
    """Apply a rotation, uniform scale and translation to everything a splat is made of."""
    m = np.array(matrix, dtype=np.float64)
    size = np.linalg.norm(m[:3, :3], axis=0)
    if np.ptp(size) > 1e-4 * size.max() or np.linalg.det(m[:3, :3]) <= 0:
        raise ArsenalError(
            "splats can be moved, turned and scaled evenly; a sheared, mirrored or uneven matrix is refused"
        )
    r = m[:3, :3] / size
    turn = matrix_to_quat(r[None])[0]
    return replace(
        splats,
        positions=splats.positions @ m[:3, :3].T + m[:3, 3],
        scales=splats.scales * size.mean(),
        rotations=quat_multiply(turn, splats.rotations),
        sh=np.einsum("ij,njc->nic", sh_rotation(r, splats.degree), splats.sh),
    )


# -- Blender
# -------------------------------------------------------------------------------------------------------------


def _get(cloud, name, key, width):
    a = cloud.attributes.get(name)
    if a is None:
        return None
    out = np.empty(len(a.data) * width, np.float32)
    a.data.foreach_get(key, out)
    return out.reshape(-1, width).astype(np.float64)


def read(obj, world=True):
    """The evaluated splats of a native cloud, so a geometry-node edit on them is included."""
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    geometry = ev.evaluated_geometry()
    cloud = geometry.pointcloud
    base = _get(cloud, "radiance:base", "vector", 4) if cloud else None
    if base is None:
        raise ArsenalError(f"{obj.name} is not a Gaussian splat cloud")
    bands = [base[:, :3]]
    while (band := _get(cloud, f"radiance:sh_{len(bands) - 1}", "vector", 3)) is not None:
        bands.append(band)
    whole = int(np.sqrt(len(bands))) ** 2
    out = Splats(
        _get(cloud, "position", "vector", 3),
        _get(cloud, "scale", "vector", 3),
        _get(cloud, "rotation", "value", 4)[:, [1, 2, 3, 0]],
        base[:, 3],
        np.stack(bands[:whole], 1),
    )
    return transform(out, ev.matrix_world) if world else out


def write_cloud(splats, name="Splats"):
    """A new native splat object in the current scene."""
    cloud = bpy.data.pointclouds.new(name)
    cloud.resize(len(splats))
    bands = {f"radiance:sh_{i - 1}": splats.sh[:, i] for i in range(1, splats.sh.shape[1])}
    for attr, kind, key, values in [
        ("position", "FLOAT_VECTOR", "vector", splats.positions),
        ("scale", "FLOAT_VECTOR", "vector", splats.scales),
        ("rotation", "QUATERNION", "value", splats.rotations[:, [3, 0, 1, 2]]),
        ("radiance:base", "FLOAT4", "vector", np.column_stack([splats.sh[:, 0], splats.opacity])),
        *[(n, "FLOAT_VECTOR", "vector", v) for n, v in bands.items()],
    ]:
        a = cloud.attributes.get(attr) or cloud.attributes.new(attr, kind, "POINT")
        a.data.foreach_set(key, np.asarray(values, np.float32).ravel())
    cloud.type = "GAUSSIAN_SPLAT"
    obj = bpy.data.objects.new(name, cloud)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def from_mesh(obj, count=20000, cover=1.6, thickness=0.12, seed=0, material_color=(0.8, 0.8, 0.8)):
    """Surface splats: discs lying on the mesh, spaced evenly by area, coloured by its (possibly baked) colour
    attribute."""
    m = evaluated_mesh(obj)
    rng = np.random.default_rng(seed)
    p = m.points[m.triangles]
    cross = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    area = np.linalg.norm(cross, axis=1) / 2
    pick = np.searchsorted(np.cumsum(area), (np.arange(count) + rng.random(count)) / count * area.sum()).clip(
        0, len(area) - 1
    )
    u, v = rng.random((2, count))
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    w = np.stack([1 - u - v, u, v], 1)

    def blend(values):
        return (values[m.triangles[pick]] * w[..., None]).sum(1)

    n = blend(m.normals)
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-9)
    side = np.where(np.abs(n[:, 2:3]) < 0.9, [[0, 0, 1.0]], [[1.0, 0, 0]])
    t = np.cross(side, n)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    frame = np.stack([t, np.cross(n, t), n], 2)
    radius = cover * np.sqrt(area.sum() / count / np.pi) / 2
    rgb = blend(m.colors)[:, :3] if m.colors is not None else np.tile(material_color, (count, 1))
    return Splats(
        blend(m.points),
        np.tile([radius, radius, radius * thickness], (count, 1)),
        matrix_to_quat(frame),
        np.full(count, 0.97),
        ((srgb(rgb) - 0.5) / SH0)[:, None, :],
    )


# -- files
# ---------------------------------------------------------------------------------------------------------------


def to_yup(splats):
    m = np.eye(4)
    m[:3, :3] = _ZUP_TO_YUP
    return transform(splats, m)


def write_spz(splats, path, fractional_bits=12):
    """SPZ v3: 24-bit fixed-point centres, smallest-three quaternions, 8-bit log scales; Y up as the format
    specifies."""
    s = to_yup(splats)
    fixed = np.round(s.positions * (1 << fractional_bits)).astype(np.int64)
    if np.abs(fixed).max(initial=0) >= 1 << 23:
        raise ArsenalError(
            f"splats reach {np.abs(s.positions).max():.0f} m; SPZ holds {(1 << 23) / (1 << fractional_bits):.0f} m "
            f"at {fractional_bits} fractional bits, so centre the scene or pass fewer"
        )
    centre = np.stack([(fixed >> shift) & 255 for shift in (0, 8, 16)], -1).astype(np.uint8)

    def byte(v):
        return np.clip(np.round(v), 0, 255).astype(np.uint8)

    q = s.rotations / np.linalg.norm(s.rotations, axis=1, keepdims=True)
    big = np.abs(q).argmax(1)
    q = q * np.where(q[np.arange(len(q)), big] < 0, -1, 1)[:, None]
    packed = big.astype(np.uint32)
    for i in range(4):
        part = (np.uint32(1) * (q[:, i] < 0) << 9) | np.floor(511 * np.abs(q[:, i]) * np.sqrt(2) + 0.5).clip(
            0, 511
        ).astype(np.uint32)
        packed = np.where(big == i, packed, (packed << np.uint32(10)) | part.astype(np.uint32)).astype(np.uint32)
    rest = b""
    if s.degree:
        step = np.where(np.arange(1, s.sh.shape[1]) < 4, 8, 16)[None, :, None]  # 5 bits for degree 1, 4 above
        coarse = np.round(s.sh[:, 1:] * 128) + 128
        rest = np.clip((coarse + step // 2) // step * step, 0, 255).astype(np.uint8).tobytes()
    body = struct.pack("<IIIBBBB", 0x5053474E, 3, len(s), s.degree, fractional_bits, 0, 0) + b"".join(
        [
            centre.tobytes(),
            byte(s.opacity * 255).tobytes(),
            byte((s.sh[:, 0] * 0.15 + 0.5) * 255).tobytes(),
            byte((np.log(np.maximum(s.scales, 1e-9)) + 10) * 16).tobytes(),
            packed.astype("<u4").tobytes(),
            rest,
        ]
    )
    with open(path, "wb") as f:
        f.write(gzip.compress(body, 6, mtime=0))
    return path


def fragment(splats, name="Splats", digits=4):
    """GaussianSplats is an X3D 4.1 draft node; X_ITE draws it. Quaternions are x y z w, as in
    KHR_gaussian_splatting."""
    s, name = to_yup(splats), nmtoken(name)
    fields = {"sphericalHarmonicsDegree0Coef0": nums(s.sh[:, 0], 3)}
    for degree in range(1, s.degree + 1):
        for k in range(2 * degree + 1):
            fields[f"sphericalHarmonicsDegree{degree}Coef{k}"] = nums(s.sh[:, degree * degree + k], 3)
    node = el(
        "GaussianSplats",
        DEF=name,
        positions=nums(s.positions, digits),
        scales=nums(s.scales, 5),
        orientations=nums(s.rotations, 4),
        opacities=nums(s.opacity, 3),
        **fields,
    )
    return Fragment(name, [node], [], {"GaussianSplats": 1}, {"tool": "splats", "count": len(s), "sh_degree": s.degree})
