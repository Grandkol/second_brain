import subprocess
import sys
from pathlib import Path


def test_installed_package_imports_outside_project(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-I", "-c", "import second_brain"],
        cwd=tmp_path,
        check=True,
    )
