"""Package the repo for a rented machine, without the ROM or any secret.

Stages exactly the files git would ship (`git ls-files -co --exclude-standard`).
Both ROMs and secrets are gitignored, so they cannot be in that set, but the
archive is checked anyway before it leaves this computer.
"""

from __future__ import annotations

import subprocess
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROM_SUFFIXES = (".gb", ".gbc", ".ram", ".sav", ".state")
SECRET_NAMES = (".env",)


def build_archive(dest: Path) -> int:
    """Write the git-visible file set to a .tar.gz; return the file count."""
    listing = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    # A listed path can be deleted from the working tree, or be a nested repo.
    files = [rel for rel in listing if (REPO_ROOT / rel).is_file()]
    leaks = [
        rel
        for rel in files
        if Path(rel).suffix in ROM_SUFFIXES or Path(rel).name in SECRET_NAMES or Path(rel).name.startswith("api-key-")
    ]
    if leaks:
        raise SystemExit(f"REFUSING to upload: {len(leaks)} ROM/secret file(s) staged, e.g. {leaks[0]}")
    with tarfile.open(dest, "w:gz") as tar:
        for rel in files:
            tar.add(REPO_ROOT / rel, arcname=rel)
    return len(files)
