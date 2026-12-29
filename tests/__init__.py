"""Make the source-layout package importable by the standard unittest command."""

from pathlib import Path
import sys

SOURCE_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SOURCE_DIR not in sys.path:
    sys.path.insert(0, SOURCE_DIR)

