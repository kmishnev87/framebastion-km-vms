"""One logout marker, in the existing installation-local session state.

This module neither rotates account generations nor writes to the database.
Callers derive the marker only after validating the existing signed credential.
"""
import hashlib
import os
import re
import time

from app.core.user_sessions import _path

_DIGEST = re.compile(r"[0-9a-f]{64}")
_DAY = 86400


def access_session_ref(token: str, claims: dict) -> tuple[str, int]:
    # An exchanged legacy browser credential keeps the original identity.
    session = claims.get("sid")
    if session is None:
        jti = claims.get("jti")
        material = f"access-jti:{jti}" if isinstance(jti, str) and jti else f"access-token:{token}"
        session = hashlib.sha256(material.encode("utf-8")).hexdigest()
    expires = claims.get("exp")
    _bucket(session, expires)
    return session, expires


def _bucket(session, expires) -> str:
    if not isinstance(session, str) or not _DIGEST.fullmatch(session) or type(expires) is not int or expires <= 0:
        raise ValueError("access_session_invalid")
    return str(expires // _DAY)


def _marker(session, expires):
    return _path().parent / "revoked" / _bucket(session, expires) / session


def require_live_session(session, expires) -> None:
    try:
        _marker(session, expires).lstat()
    except FileNotFoundError:
        return
    raise ValueError("access_session_revoked")


def revoke_session(session, expires) -> None:
    marker = _marker(session, expires)
    marker.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    for directory in (marker.parent, marker.parent.parent, marker.parent.parent.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _prune(marker.parent.parent)


def _prune(root) -> None:
    # Retain one complete extra UTC day. Clean at most 128 expired logout
    # markers opportunistically; no background work when no one signs out.
    cutoff = int(time.time()) // _DAY - 1
    remaining = 128
    try:
        with os.scandir(root) as buckets:
            for bucket in buckets:
                if not (bucket.name.isascii() and bucket.name.isdigit() and len(bucket.name) <= 9
                        and int(bucket.name) < cutoff and bucket.is_dir(follow_symlinks=False)):
                    continue
                with os.scandir(bucket.path) as entries:
                    for entry in entries:
                        if _DIGEST.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                            os.unlink(entry.path)
                            remaining -= 1
                            if not remaining:
                                return
                os.rmdir(bucket.path)
    except OSError:
        # A concurrent logout may have finished cleanup first.
        return
