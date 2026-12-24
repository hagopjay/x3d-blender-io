# SPDX-License-Identifier: GPL-3.0-or-later
"""Voxels as NRRD inside VolumeData: exact bits, honest refusals. No Blender needed."""

import base64
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from source import volume_core as vc  # noqa: E402

RNG = np.random.default_rng(7)
FIELDS = {
    "small floats": RNG.random((5, 6, 7), np.float32) * 1e-7,
    "huge floats": RNG.random((5, 6, 7), np.float32) * 1e12,
    "bytes": RNG.integers(0, 256, (4, 3, 2)).astype(np.float32),
    "labels": RNG.integers(0, 9, (4, 3, 2)).astype(np.float32),
    "counts": RNG.integers(0, 40000, (4, 3, 2)).astype(np.float32),
    "one voxel": np.array([[[0.1]]], np.float32),
    "empty": np.zeros((2, 2, 2), np.float32),
    "tiny beside large": np.array([[[1.0, 1e-20, 0.0, 3.3333333]]], np.float32),
}


@pytest.mark.parametrize("name", FIELDS)
def test_values_return_bit_for_bit(name):
    v = FIELDS[name]
    stored, factor, offset = vc.store(v)
    xml = vc.volume_xml(stored, (0.1, 0.2, 0.3), factor, offset, grid="heat")
    got = vc.read_volume(xml)
    assert got["values"].dtype == np.float32 and got["values"].tobytes() == v.tobytes()
    assert got["grid"] == "heat" and got["exact"] and got["spacing"] == [0.1, 0.2, 0.3]


@pytest.mark.parametrize("name", [n for n in FIELDS if n != "empty"])
def test_the_largest_value_can_be_seen(name):
    stored, _, _ = vc.store(FIELDS[name])
    assert 0.49 < vc.shown(stored).max() <= 1.0


def test_negative_values_say_their_error():
    v = (RNG.random((6, 6, 6), np.float32) - 0.5) * 30
    stored, factor, offset = vc.store(v)
    assert offset < 0 and np.abs(vc.restore(stored, factor, offset) - v).max() <= np.ptp(v) * 2.0**-22


def test_the_same_volume_is_the_same_file():
    v = FIELDS["small floats"]
    assert vc.volume_xml(*vc.store(v)[:1], (1, 1, 1)) == vc.volume_xml(*vc.store(v)[:1], (1, 1, 1))


def test_opacity_survives_the_table():
    color, sigma = np.linspace(0, 1, 256)[:, None] * [[1, 0.5, 0.2]], np.linspace(0, 40, 256)
    step = vc.plane_step((2, 2, 2))
    c, s = vc.untable(vc.table(color, sigma, step), step)
    assert np.abs(c - color).max() < 0.009 and np.abs(s - sigma).max() < 0.5


def test_pixel_voxels_are_read_and_not_called_exact():
    got = vc.read_volume('<VolumeData dimensions="2 1 1"><PixelTexture3D containerField="voxels" image="1 2 1 1 0 255"/></VolumeData>')
    assert got["values"].ravel().tolist() == [0.0, 1.0] and not got["exact"]


def test_an_ordinary_nrrd_is_read(tmp_path):
    body = np.arange(24, dtype=">i2")
    (tmp_path / "a.nrrd").write_bytes(b"NRRD0005\n# x\ntype: short\ndimension: 3\nsizes: 4 3 2\nendian: big\nencoding: raw\n\n" + body.tobytes())
    got = vc.read_volume('<VolumeData dimensions="4 3 2"><ImageTexture3D url=\'"a.nrrd"\'/></VolumeData>', str(tmp_path))
    assert got["values"][1, 2, 3] == 23 and got["values"].shape == (2, 3, 4)


def _with(data):
    url = "data:application/octet-stream;base64," + base64.b64encode(data).decode()
    return f'<VolumeData dimensions="1 1 1"><ImageTexture3D url=\'"{url}"\'/></VolumeData>'


@pytest.mark.parametrize("xml", [
    '<VolumeData dimensions="1 1 1"/>',
    '<VolumeData dimensions="0 1 1"><PixelTexture3D image="1 1 1 1 0"/></VolumeData>',
    '<VolumeData dimensions="1 1 1"><PixelTexture3D image="1 9 9 9 0"/></VolumeData>',
    '<VolumeData dimensions="1 1 1"><CartoonVolumeStyle/><PixelTexture3D image="1 1 1 1 0"/></VolumeData>',
    '<VolumeData dimensions="1 1 1"><ImageTexture3D USE="V"/></VolumeData>',
    '<VolumeData dimensions="1 1 1"><ImageTexture3D url=\'"https://example.org/a.nrrd"\'/></VolumeData>',
    '<VolumeData dimensions="1 1 1"><ImageTexture3D url=\'"../../etc/passwd"\'/></VolumeData>',
    "<SegmentedVolumeData/>",
    _with(b"NRRD0004\ntype: float\nsizes: 90000 90000 90000\nencoding: gzip\n\nxx"),
    _with(b"NRRD0004\ntype: float\nsizes: 2 2 2\nencoding: raw\n\nxx"),
    _with(b"NRRD0004\ntype: float\nsizes: 2 2 2\nencoding: gzip\n\nxx"),
    _with(b"NRRD0004\ntype: float\nsizes: 2 2 2\ndata file: /etc/passwd\n\n"),
    _with(b"hello"),
])
def test_what_cannot_be_read_is_refused(xml, tmp_path):
    with pytest.raises(vc.VolumeError):
        vc.read_volume(xml, str(tmp_path))


def test_a_packed_bomb_is_not_unpacked():
    import gzip
    with pytest.raises(vc.VolumeError):
        vc.read_volume(_with(b"NRRD0004\ntype: uint8\nsizes: 2 2 2\nencoding: gzip\n\n" + gzip.compress(bytes(50_000_000))))


def test_values_that_are_not_numbers_are_refused():
    with pytest.raises(vc.VolumeError):
        vc.store(np.array([[[np.nan]]], np.float32))
