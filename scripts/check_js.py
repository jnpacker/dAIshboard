#!/usr/bin/env python3
"""Syntax-check the dashboard's JavaScript using esprima (no Node required).

Exits 0 when all public/*.js files parse, 1 on a syntax error, 2 when
esprima is missing. Install it with:

    pip install --user --break-system-packages esprima
"""

import sys
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent.parent / "public"

try:
    import esprima
except ImportError:
    print("esprima is not installed — run: pip install --user --break-system-packages esprima")
    sys.exit(2)

failed = False
for path in sorted(PUBLIC.glob("*.js")):
    try:
        esprima.parseScript(path.read_text())
        print(f"OK   {path.relative_to(path.parent.parent)}")
    except Exception as exc:  # noqa: BLE001 — report any parse failure
        failed = True
        print(f"FAIL {path.relative_to(path.parent.parent)}: {exc}")

sys.exit(1 if failed else 0)
