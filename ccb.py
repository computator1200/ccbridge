"""Compatibility shim: run the ccb CLI from the source checkout.

Installed copies use the ``ccb`` console script (ccbridge.cli:main) instead.
"""
from __future__ import annotations

import sys

from ccbridge.cli import main

if __name__ == "__main__":
    sys.exit(main())
