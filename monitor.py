#!/usr/bin/env python3
"""Backwards-compatible launcher: `python3 monitor.py` starts the lshm dashboard.

The original menu-driven monitor grew into the `lshm` package. Install it with
`pipx install .` (or `pip install .`) and run `lshm`, or just run this file.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from lshm.cli import main
except ModuleNotFoundError as exc:  # textual / psutil missing
    print(f"Missing dependency: {exc.name}. Install with:  pip install textual psutil", file=sys.stderr)
    raise SystemExit(1)

raise SystemExit(main())
