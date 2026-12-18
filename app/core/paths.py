"""Read-only application resources and persistent per-installation data."""
import sys
from pathlib import Path


def directories(runtime=sys):
    if getattr(runtime, "frozen", False):
        return Path(runtime._MEIPASS), Path(runtime.executable).parent
    root = Path(__file__).resolve().parents[2]
    return root, root


BUNDLE_DIR, DATA_DIR = directories()
