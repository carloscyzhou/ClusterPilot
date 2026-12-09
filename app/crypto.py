from __future__ import annotations

import os
from cryptography.fernet import Fernet
from app.config import SECRET_KEY_PATH, ensure_dirs

_fernet: Fernet | None = None


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is not None:
        return _fernet

    env_key = os.environ.get("CLUSTERPILOT_SECRET_KEY", "").strip()
    if env_key:
        key = env_key.encode("utf-8")
    else:
        ensure_dirs()
        if SECRET_KEY_PATH.exists():
            key = SECRET_KEY_PATH.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            SECRET_KEY_PATH.write_bytes(key)
            try:
                os.chmod(SECRET_KEY_PATH, 0o600)
            except OSError:
                pass
    _fernet = Fernet(key)
    return _fernet


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    return _get_fernet().decrypt(token.encode("utf-8")).decode("utf-8")
