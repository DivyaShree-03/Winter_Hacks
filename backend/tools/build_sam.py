"""Stage only runtime files and run local SAM build for Python 3.12 (Gate 4A)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGE_DIR = REPO_ROOT / ".aws-sam" / "stage"
RUNTIME_PACKAGES = ("aws", "common", "handlers", "seed")


def stage_runtime_tree(stage_dir: Path = STAGE_DIR) -> Path:
    """Copy only runtime Python packages and seed data into gitignored stage_dir."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    backend_dst = stage_dir / "backend"
    backend_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "backend" / "__init__.py", backend_dst / "__init__.py")
    shutil.copy2(REPO_ROOT / "requirements.txt", stage_dir / "requirements.txt")

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    for pkg in RUNTIME_PACKAGES:
        shutil.copytree(REPO_ROOT / "backend" / pkg, backend_dst / pkg, ignore=ignore)
    return stage_dir


def main() -> int:
    """Stage minimal runtime source and invoke sam build."""
    stage_dir = stage_runtime_tree()
    env = os.environ.copy()
    py312_dir = Path(env.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312"
    if py312_dir.exists():
        env["PATH"] = f"{py312_dir};{py312_dir / 'Scripts'};{env.get('PATH', '')}"
    env.setdefault("SAM_CLI_TELEMETRY", "0")

    sam_exe = shutil.which("sam")
    if sam_exe is None:
        raise FileNotFoundError("SAM CLI ('sam') not found in PATH.")

    cmd = [
        sam_exe,
        "build",
        "--template-file",
        str(REPO_ROOT / "template.yaml"),
        "--base-dir",
        str(stage_dir),
        "--region",
        "ap-southeast-2",
    ]
    return subprocess.call(cmd, cwd=str(REPO_ROOT), env=env)


if __name__ == "__main__":
    raise SystemExit(main())
