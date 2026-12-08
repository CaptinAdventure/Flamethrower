"""Installed entry point for the bundled, project-scoped API helper."""

import runpy
from pathlib import Path


if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).parent / "skill_bundle" / "flamethrower-api" / "scripts" / "flamethrower_api.py"),
        run_name="__main__",
    )
