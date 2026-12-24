# SPDX-License-Identifier: GPL-3.0-or-later
"""Put the Hugging Face Space together: python space/pack.py <new folder>. Upload that folder as it is."""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    out = os.path.abspath(sys.argv[1])
    os.makedirs(out)
    for folder in ("x3d_arsenal", "studio"):
        shutil.copytree(
            os.path.join(ROOT, folder), os.path.join(out, folder), ignore=shutil.ignore_patterns("__pycache__")
        )
    for source, name in (
        ("requirements.txt", "requirements.txt"),
        ("space/Dockerfile", "Dockerfile"),
        ("space/README.md", "README.md"),
        ("LICENSE", "LICENSE"),
    ):
        shutil.copy(os.path.join(ROOT, source), os.path.join(out, name))
    print(out)
