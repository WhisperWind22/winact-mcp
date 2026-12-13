"""Repository identity and a reproducible digest of packaged Python sources."""

from __future__ import annotations

import hashlib
import json
from importlib import resources
from pathlib import Path

from . import __repository__


def build_identity() -> dict[str, str]:
    """Return bounded build provenance stamped by the repository build script."""
    try:
        data = json.loads(resources.files("winact_mcp.data").joinpath("deployment-build.json").read_text(encoding="utf-8"))
        for key, length in (("source_commit", 40), ("source_sha256", 64)):
            value = data[key]
            if not isinstance(value, str) or len(value) != length or any(c not in "0123456789abcdef" for c in value):
                raise ValueError("invalid build identity")
        return {"repository": __repository__, "source_commit": data["source_commit"], "source_sha256": data["source_sha256"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"repository": __repository__, "source_commit": "unavailable", "source_sha256": "unavailable"}


def source_identity(root: Path | None = None) -> dict[str, str]:
    """Identify actual source bytes without exposing machine-local paths.

    A frozen executable needs its signed bundle hash as well; this digest does
    not claim that an unrelated installed executable was built from this tree.
    """
    package = root if root is not None else Path(__file__).parent
    digest = hashlib.sha256()
    files = sorted(path for path in package.rglob("*.py") if not path.is_symlink())
    if not files:
        return {"repository": __repository__, "source_sha256": "unavailable"}
    for path in files:
        relative = path.relative_to(package).as_posix().encode("utf-8")
        payload = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)
    return {"repository": __repository__, "source_sha256": digest.hexdigest()}
