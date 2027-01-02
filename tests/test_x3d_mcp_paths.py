# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Nothing here may reach x3d_mcp through a path it no longer has (tools/x3d_mcp_paths.py)."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import x3d_mcp_paths as guard   # noqa: E402

SCHEMA = "validation/schemas/x3d-4.0.xsd"


class X3dMcpPathsTests(unittest.TestCase):

    def check(self, source, layout=None):
        """Findings for a one-file repository, against a planted checkout whose schema sits at ``layout``."""
        with tempfile.TemporaryDirectory() as folder:
            repo, checkout = Path(folder, "repo"), Path(folder, "checkout")
            repo.mkdir()
            (repo / "reader.py").write_text(source, encoding="utf-8")
            if layout:
                (checkout / layout).parent.mkdir(parents=True)
                (checkout / layout).touch()
            read, stale = guard.findings(repo, checkout if layout else None)
            self.assertEqual(read, 1)
            return stale

    def test_this_repository_has_no_old_paths(self):
        read, stale = guard.findings(ROOT)
        self.assertGreater(read, 100)
        self.assertEqual(stale, [])

    def test_this_repository_matches_the_checkout_beside_it(self):
        checkout = ROOT.parent / "x3d_mcp"
        if not (checkout / "src").is_dir():
            self.skipTest("no x3d_mcp checkout beside this repository")
        self.assertEqual(guard.findings(ROOT, checkout)[1], [])

    def test_the_old_layout_is_caught_in_every_spelling(self):
        for source in (f'XSD = "/home/user/x3d_mcp/src/{SCHEMA}"\n',
                       'XSD = ROOT / "x3d_mcp" / "src" / "validation" / "schemas"\n',
                       'XSD = os.path.join(ROOT, "x3d_mcp", "src", "validation")\n',
                       "from validation.validate import validate_xml\n"):
            with self.subTest(source=source):
                self.assertEqual(len(self.check(source)), 1)

    def test_a_planted_move_is_caught(self):
        source = f'XSD = "/home/user/x3d_mcp/src/x3d_mcp/{SCHEMA}"\n'
        self.assertEqual(self.check(source, f"src/x3d_mcp/{SCHEMA}"), [])
        self.assertEqual(len(self.check(source, f"src/x3d_mcp/rules/{SCHEMA}")), 1)

    def test_lookalikes_are_left_alone(self):
        for source in (f'XSD = "/home/user/x3d.chess/vendor/x3d_mcp/src/{SCHEMA}"\n',
                       "try:\n    from x3d_mcp.validation.validate import validate_xml\n"
                       "except ImportError:\n    from validation.validate import validate_xml\n",
                       "from validation_rules import RULES\n",
                       'print("clone x3d_mcp, then pass x3d_mcp/src")\n'):
            with self.subTest(source=source):
                self.assertEqual(self.check(source), [])


if __name__ == "__main__":
    unittest.main()
