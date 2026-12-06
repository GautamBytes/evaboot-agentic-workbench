"""Package-safe loader for bundled synthetic JSON fixtures."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any


def load_bundled_json_fixture(filename: str, fixture_path: Path | None = None) -> Any:
    """Load a fixture from an explicit path, installed package data, or repo-root fallback."""
    if fixture_path is not None:
        return json.loads(Path(fixture_path).read_text(encoding="utf-8"))

    repo_fallback = Path(__file__).resolve().parents[2] / "fixtures" / filename
    if repo_fallback.exists():
        return json.loads(repo_fallback.read_text(encoding="utf-8"))

    pkg_file = resources.files("evaboot_workbench.fixtures").joinpath(filename)
    return json.loads(pkg_file.read_text(encoding="utf-8"))
