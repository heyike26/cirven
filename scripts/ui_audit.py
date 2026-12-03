"""Run a UI audit from a checkout or the bundled Windows Python runtime."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from packages.ui_audit.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
