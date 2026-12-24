"""Sign src/cells/directory.json with a new Ed25519 key pair.

Run from backend/ after every edit of the directory:
    poetry run python -m scripts.sign_cell_directory

Only the public key and the signature are written. The private key lives in memory and is gone when
the script ends (never saved, printed or logged), so every run makes a new pair. The signature
therefore proves that the three files belong together. It does not protect against someone with
write access to the repository, who can sign a changed directory with a key of their own.
"""

from __future__ import annotations

import base64
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.cells import CELLS_DIR, load_directory


def sign(folder: Path = CELLS_DIR) -> None:
    key = Ed25519PrivateKey.generate()
    signature = key.sign((folder / "directory.json").read_bytes())
    (folder / "directory.sig").write_bytes(base64.b64encode(signature) + b"\n")
    (folder / "directory.pub").write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    load_directory(folder)


if __name__ == "__main__":
    sign()
