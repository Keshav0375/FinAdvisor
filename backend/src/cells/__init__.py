"""The cell directory: a static signed JSON in the repo (arch 05 5.7, ADR-049).

`directory.json` has a detached Ed25519 signature (`directory.sig`, base64) made by
scripts/sign_cell_directory.py, which shows that the three files belong together. It is no defence
against someone with write access to the repository, who can replace all three.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from src.errors import DirectoryInvalid

CELLS_DIR = Path(__file__).parent


def load_directory(folder: Path | None = None) -> dict[str, Any]:
    """The cells by id, only if the signature verifies."""
    folder = folder or CELLS_DIR
    try:
        data = (folder / "directory.json").read_bytes()
        signature = base64.b64decode((folder / "directory.sig").read_bytes().strip(), validate=True)
        key = load_pem_public_key((folder / "directory.pub").read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise DirectoryInvalid("the cell directory key is not an Ed25519 public key")
        key.verify(signature, data)
        cells: dict[str, Any] = json.loads(data)
    except (OSError, ValueError, InvalidSignature, UnsupportedAlgorithm) as exc:
        raise DirectoryInvalid(f"cell directory not verified: {type(exc).__name__}") from exc
    return cells
