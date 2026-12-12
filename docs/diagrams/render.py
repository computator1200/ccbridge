#!/usr/bin/env python3
"""Render every D2 diagram in this folder to light and dark SVGs.

Each .d2 file carries a light `theme-overrides` block (GitHub's light UI
palette) and a matching `dark-theme-overrides` block.  The light render uses
the source as-is; the dark render substitutes the dark palette and then
renders with the same neutral base theme, so both SVGs are self-contained.

Usage:
    python docs/diagrams/render.py

Set D2_BIN to the d2 executable if it is not named `d2` on PATH.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# GitHub UI palettes.  Keys are the light values found in the .d2 sources.
DARK = {
    "#ffffff": "#0d1117",  # background
    "#f6f8fa": "#161b22",  # node fill
    "#d0d7de": "#30363d",  # borders
    "#1f2328": "#e6edf3",  # text
    "#57606a": "#8b949e",  # connections
    "#b45309": "#f59e0b",  # accent
}

HEX = re.compile("|".join(re.escape(k) for k in DARK), re.IGNORECASE)


def dark_source(text: str) -> str:
    return HEX.sub(lambda m: DARK[m.group(0).lower()], text)


def run(d2: str, source: Path, output: Path) -> None:
    cmd = [
        d2,
        "--layout", "elk",
        "--pad", "20",
        "--sketch=false",
        "--theme", "0",
        str(source),
        str(output),
    ]
    subprocess.run(cmd, check=True)


def main() -> int:
    d2 = os.environ.get("D2_BIN") or "d2"
    sources = sorted(HERE.glob("*.d2"))
    if not sources:
        print(f"no .d2 files in {HERE}", file=sys.stderr)
        return 1

    for source in sources:
        light = HERE / f"{source.stem}-light.svg"
        dark = HERE / f"{source.stem}-dark.svg"
        run(d2, source, light)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".d2", prefix=f"{source.stem}-dark-", dir=HERE,
            delete=False, encoding="utf-8",
        ) as tmp:
            tmp.write(dark_source(source.read_text(encoding="utf-8")))
            tmp_path = Path(tmp.name)
        try:
            run(d2, tmp_path, dark)
        finally:
            tmp_path.unlink(missing_ok=True)
        print(f"{source.name}: {light.name}, {dark.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
