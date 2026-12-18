"""Read workflow definitions for offline tests."""

from pathlib import Path

import yaml


def workflow(name: str) -> dict:
    root = Path(__file__).resolve().parents[2]
    return yaml.safe_load((root / ".github" / "workflows" / f"{name}.yml").read_text())
