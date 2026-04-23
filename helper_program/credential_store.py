"""Per-session encrypted credential storage.

Each session gets its own credential file at
``~/.helper-program/sessions/{session_id}/credentials.json``. The contents
are AES-encrypted via Fernet using a key derived from the session_id.

Threat model — read this before relying on it:

The session_id is not a secret (it appears in the DB and in dashboard
URLs). Anyone who can read the session_id and the encrypted file can
decrypt it. This module exists to prevent **casual filesystem access** —
e.g. a backup capturing the file in plain text, a log line accidentally
echoing it, a stray ``cat`` revealing API keys to anyone glancing at the
terminal. It is NOT a defence against a determined attacker who can read
both the DB and the credential dir.

For real secrets a proper KDF + per-user master key would be required;
the user explicitly asked for "AES with the session id as the key" and
this is the safe interpretation of that constraint.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

_ROOT = Path.home() / ".helper-program" / "sessions"


def _session_dir(session_id: str) -> Path:
    return _ROOT / session_id


def _credentials_path(session_id: str) -> Path:
    return _session_dir(session_id) / "credentials.json"


def _fernet_for(session_id: str) -> Fernet:
    """Derive a Fernet key from the session_id.

    Fernet requires a 32-byte url-safe base64 key. We hash the session_id
    with SHA-256 (which produces exactly 32 bytes) and base64-encode it.
    Salt-free by design — see module docstring threat model.
    """
    digest = hashlib.sha256(session_id.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def save_credentials(session_id: str, credentials: dict[str, str]) -> Path:
    """Encrypt and persist ``credentials`` for ``session_id``.

    The on-disk file is a single Fernet token — opening it in a text
    editor reveals only opaque ciphertext. Returns the file path so
    callers can log it.
    """
    if not session_id:
        raise ValueError("session_id is required")
    if not isinstance(credentials, dict):
        raise TypeError("credentials must be a dict")

    path = _credentials_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Restrict the parent dir so other local users can't enumerate sessions.
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    payload = json.dumps(credentials, sort_keys=True).encode("utf-8")
    token = _fernet_for(session_id).encrypt(payload)
    # Atomic replace: write to a tempfile then rename, so a crash mid-write
    # never leaves a half-encrypted file behind.
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(token)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    logger.info(
        f"[{session_id}] saved {len(credentials)} encrypted credential(s) -> {path}"
    )
    return path


def load_credentials(session_id: str) -> dict[str, str]:
    """Return decrypted credentials for ``session_id`` or {} if absent."""
    if not session_id:
        return {}
    path = _credentials_path(session_id)
    if not path.exists():
        return {}
    try:
        token = path.read_bytes()
        plaintext = _fernet_for(session_id).decrypt(token)
        data = json.loads(plaintext.decode("utf-8"))
        if not isinstance(data, dict):
            logger.warning(
                f"[{session_id}] credential file decoded to non-dict; ignoring"
            )
            return {}
        return {str(k): str(v) for k, v in data.items()}
    except InvalidToken:
        # Either the file is corrupt or the session_id changed — neither
        # is recoverable. Don't crash the dashboard; just log loudly.
        logger.error(
            f"[{session_id}] credential file is unreadable (InvalidToken) — "
            f"prior encrypted blob will be overwritten on next save"
        )
        return {}
    except Exception as e:
        logger.error(f"[{session_id}] credential load failed: {e}")
        return {}


def list_prior_sessions_with_credentials() -> list[str]:
    """Return session_ids that have a stored credential file. Used to power
    the "reuse credentials from a prior session" prompt in the wizard."""
    if not _ROOT.exists():
        return []
    out: list[str] = []
    for entry in _ROOT.iterdir():
        if entry.is_dir() and (entry / "credentials.json").exists():
            out.append(entry.name)
    return sorted(out)


def load_prior_credentials(prior_session_id: str) -> dict[str, str]:
    """Convenience wrapper used by the cross-session reuse flow."""
    return load_credentials(prior_session_id)


def delete_credentials(session_id: str) -> bool:
    """Remove a session's encrypted credential file. Idempotent."""
    path = _credentials_path(session_id)
    if path.exists():
        try:
            path.unlink()
            logger.info(f"[{session_id}] deleted credential file {path}")
            return True
        except OSError as e:
            logger.warning(f"[{session_id}] failed to delete {path}: {e}")
    return False
