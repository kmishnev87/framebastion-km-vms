"""Keep recorder credentials and unrelated archive files out of media children."""
from __future__ import annotations

import ctypes
from functools import cache
import logging
import os
from pathlib import Path
import platform
import sys

_log = logging.getLogger(__name__)
_NO_PRIVILEGE_UID = 65534
_MEDIA_PATH = "/usr/local/bin:/usr/bin:/bin"
_FILE_ABI = 3  # Includes truncation; Docker images ship a compatible setpriv.
_SYSTEM_FILES = (
    "/etc/ld.so.cache", "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf",
    "/etc/gai.conf", "/etc/host.conf", "/etc/localtime", "/etc/passwd", "/etc/group",
    "/etc/ssl/certs", "/dev/urandom", "/dev/null",
)


@cache
def landlock_available() -> bool:
    # These Linux architectures share the syscall number in the kernel ABI.
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.syscall(444, 0, 0, 1) >= _FILE_ABI


@cache
def _warn_path_isolation_unavailable():
    _log.warning("Recorder media file isolation requires Linux Landlock ABI 3; "
                 "minimal environment and process privileges still apply")


def local_media_inputs(argv: list[str]) -> tuple[Path, ...]:
    # RTSP inputs get no filesystem read authority from the camera URL.
    files = []
    for i, arg in enumerate(argv[:-1]):
        if arg != "-i" or "://" in argv[i + 1]:
            continue
        path = Path(argv[i + 1])
        if path.is_absolute() and path.is_file():
            files.append(path)
    return tuple(files)


def media_command(argv: list[str], *, read_paths=(), output_file=None, output_dir=None, timestamp_zone=None):
    """Return an argv and an environment; never pass shell text or service env."""
    env = {"PATH": _MEDIA_PATH, "LANG": "C.UTF-8"}
    if tz := timestamp_zone or os.environ.get("TZ"):
        env["TZ"] = tz
    if sys.platform != "linux":
        return argv, env

    scoped_files = bool(read_paths or output_file is not None or output_dir is not None)
    confined = landlock_available()
    prefix = ["setpriv", "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all"]
    if os.geteuid() == 0:
        if scoped_files:
            # Archives can have pre-existing NAS owners and ACLs. Preserve
            # access to the declared paths, without other capabilities/groups.
            prefix += ["--bounding-set=-all,+dac_override", "--regid=65534", "--clear-groups"]
        else:
            prefix += ["--bounding-set=-all", f"--reuid={_NO_PRIVILEGE_UID}",
                       f"--regid={_NO_PRIVILEGE_UID}", "--clear-groups"]
    if not confined:
        _warn_path_isolation_unavailable()
        return [*prefix, "--", *argv], env

    prefix += ["--landlock-access", "fs"]

    def allow(path, rights):
        prefix.extend(("--landlock-rule", f"path-beneath:{rights}:{Path(path).resolve(strict=True)}"))

    allow("/usr", "execute,read-file,read-dir")
    # Some Linux base images use real library directories rather than symlinks.
    for library in ("/lib", "/lib64"):
        if Path(library).is_dir() and not Path(library).is_symlink():
            allow(library, "execute,read-file,read-dir")
    for name in _SYSTEM_FILES:
        if Path(name).exists():
            rights = "read-file,read-dir" if Path(name).is_dir() else "read-file"
            if name == "/dev/null":
                rights += ",write-file"
            allow(name, rights)
    for path in read_paths:
        allow(path, "read-file")
    if output_file is not None:
        allow(output_file, "read-file,write-file,truncate")
    if output_dir is not None:
        allow(output_dir, "read-file,read-dir,make-reg,write-file,truncate")
    return [*prefix, "--", *argv], env
