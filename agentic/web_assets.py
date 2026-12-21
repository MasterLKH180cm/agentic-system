"""Load the same browser sources from an installed wheel or an editable checkout."""
import json
from pathlib import Path


def source_root() -> Path:
    package = Path(__file__).resolve().parent
    packaged = package / "frontend"
    if packaged.is_dir():
        return packaged
    if (package.parent / "pyproject.toml").is_file():
        return package.parent / "frontend"
    raise FileNotFoundError("Frontend missing from package")


def javascript() -> str:
    """Join the fixed, reviewed code in one private scope, without a Node build."""
    root = source_root()
    names = json.loads((root / "entry.json").read_text(encoding="utf-8"))
    chunks = [(root / "js" / name).read_text(encoding="utf-8") for name in names]
    return "(() => {\n'use strict';\n" + "\n".join(chunks) + "})();\n"
