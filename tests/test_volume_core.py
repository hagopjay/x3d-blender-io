# SPDX-License-Identifier: GPL-3.0-or-later
"""Voxels as NRRD inside VolumeData: exact bits, honest refusals. No Blender needed, but numpy is: Blender brings it, the CI unit job does not."""

import base64
import gzip
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import numpy as np
    from source import volume_core as vc
    HAVE_NUMPY = True
except ImportError as error:
    if error.name != "numpy":
        raise
    HAVE_NUMPY = False


def _with(data):
    url = "data:application/octet-stream;base64," + base64.b64encode(data).decode()
    return f'<VolumeData dimensions="1 1 1"><ImageTexture3D url=\'"{url}"\'/></VolumeData>'


REFUSED = [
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
]


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed (the CI unit job installs only ruff, x3d and pyyaml; the Blender jobs run this)")
class VolumeCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rng = rng = np.random.default_rng(7)
        cls.fields = {
            "small floats": rng.random((5, 6, 7), np.float32) * 1e-7,
            "huge floats": rng.random((5, 6, 7), np.float32) * 1e12,
            "bytes": rng.integers(0, 256, (4, 3, 2)).astype(np.float32),
            "labels": rng.integers(0, 9, (4, 3, 2)).astype(np.float32),
            "counts": rng.integers(0, 40000, (4, 3, 2)).astype(np.float32),
            "one voxel": np.array([[[0.1]]], np.float32),
            "empty": np.zeros((2, 2, 2), np.float32),
            "tiny beside large": np.array([[[1.0, 1e-20, 0.0, 3.3333333]]], np.float32),
        }

    def test_values_return_bit_for_bit(self):
        for name, v in self.fields.items():
            with self.subTest(name):
                stored, factor, offset = vc.store(v)
                got = vc.read_volume(vc.volume_xml(stored, (0.1, 0.2, 0.3), factor, offset, grid="heat"))
                self.assertEqual((got["values"].dtype, got["values"].tobytes()), (np.float32, v.tobytes()))
                self.assertEqual((got["grid"], got["exact"], got["spacing"]), ("heat", True, [0.1, 0.2, 0.3]))

    def test_the_largest_value_can_be_seen(self):
        for name in self.fields.keys() - {"empty"}:
            with self.subTest(name):
                top = vc.shown(vc.store(self.fields[name])[0]).max()
                self.assertGreater(top, 0.49)
                self.assertLessEqual(top, 1.0)

    def test_negative_values_say_their_error(self):
        v = (self.rng.random((6, 6, 6), np.float32) - 0.5) * 30
        stored, factor, offset = vc.store(v)
        self.assertLess(offset, 0)
        self.assertLessEqual(np.abs(vc.restore(stored, factor, offset) - v).max(), np.ptp(v) * 2.0**-22)

    def test_the_same_volume_is_the_same_file(self):
        v = self.fields["small floats"]
        self.assertEqual(vc.volume_xml(*vc.store(v)[:1], (1, 1, 1)), vc.volume_xml(*vc.store(v)[:1], (1, 1, 1)))

    def test_opacity_survives_the_table(self):
        color, sigma = np.linspace(0, 1, 256)[:, None] * [[1, 0.5, 0.2]], np.linspace(0, 40, 256)
        step = vc.plane_step((2, 2, 2))
        c, s = vc.untable(vc.table(color, sigma, step), step)
        self.assertLess(np.abs(c - color).max(), 0.009)
        self.assertLess(np.abs(s - sigma).max(), 0.5)

    def test_pixel_voxels_are_read_and_not_called_exact(self):
        got = vc.read_volume('<VolumeData dimensions="2 1 1"><PixelTexture3D containerField="voxels" image="1 2 1 1 0 255"/></VolumeData>')
        self.assertEqual((got["values"].ravel().tolist(), bool(got["exact"])), ([0.0, 1.0], False))

    def test_an_ordinary_nrrd_is_read(self):
        body = np.arange(24, dtype=">i2")
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "a.nrrd").write_bytes(b"NRRD0005\n# x\ntype: short\ndimension: 3\nsizes: 4 3 2\nendian: big\nencoding: raw\n\n" + body.tobytes())
            got = vc.read_volume('<VolumeData dimensions="4 3 2"><ImageTexture3D url=\'"a.nrrd"\'/></VolumeData>', folder)
        self.assertEqual((got["values"][1, 2, 3], got["values"].shape), (23, (2, 3, 4)))

    def test_what_cannot_be_read_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            for xml in REFUSED:
                with self.subTest(xml[:90]), self.assertRaises(vc.VolumeError):
                    vc.read_volume(xml, folder)

    def test_a_packed_bomb_is_not_unpacked(self):
        with self.assertRaises(vc.VolumeError):
            vc.read_volume(_with(b"NRRD0004\ntype: uint8\nsizes: 2 2 2\nencoding: gzip\n\n" + gzip.compress(bytes(50_000_000))))

    def test_values_that_are_not_numbers_are_refused(self):
        with self.assertRaises(vc.VolumeError):
            vc.store(np.array([[[np.nan]]], np.float32))


if __name__ == "__main__":
    unittest.main()
