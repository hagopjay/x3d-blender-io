# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate X3D files against the Web3D schemas bundled with x3d_mcp: check_x3d.py <x3d_mcp/src> <file.x3d>..."""

import sys

sys.path.insert(0, sys.argv[1])
from x3d_mcp.validation.validate import validate_xml  # noqa: E402

failed = 0
for path in sys.argv[2:]:
    with open(path, encoding="utf-8") as f:
        result = validate_xml(f.read())
    result = result if isinstance(result, dict) else vars(result)
    errors = result.get("errors") or []
    failed += bool(errors) or not result.get("valid", not errors)
    print(("ok  " if not errors else "FAIL"), path.rsplit("/", 1)[-1], *[str(e)[:260] for e in errors[:3]], sep="  ")
sys.exit(bool(failed))
