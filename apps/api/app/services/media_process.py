"""Launch API media tools without application secrets or unrelated file access."""
from functools import cache
import ctypes
import logging
import os
from pathlib import Path
import platform
import shutil
import stat
import sys

_PATH = "/usr/local/bin:/usr/bin:/bin"
_SYSTEM_READ = (
    "/usr", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/hosts", "/etc/resolv.conf",
    "/etc/nsswitch.conf", "/etc/gai.conf", "/etc/host.conf", "/etc/localtime",
    "/etc/passwd", "/etc/group", "/etc/ssl/certs", "/dev/urandom",
)
_log = logging.getLogger(__name__)


@cache
def landlock_available():
    return (sys.platform == "linux" and platform.machine() in {"x86_64", "aarch64"}
            and ctypes.CDLL(None, use_errno=True).syscall(444, 0, 0, 1) >= 3)


@cache
def _log_path_isolation_unavailable():
    _log.warning("API media file scope requires Linux Landlock ABI 3; "
                 "minimal media environment and privileges still apply")


def _hardware_devices(backend, render_device):
    if backend not in {"vaapi", "qsv", "nvenc", "amf"}:
        return {}
    paths = [Path(render_device)] if render_device else []
    if backend in {"qsv", "amf"}:
        paths.extend(Path("/dev/dri").glob("renderD*"))
    if backend == "nvenc":
        paths.extend(Path("/dev").glob("nvidia[0-9]*"))
        paths.extend(Path("/dev") / name for name in ("nvidiactl", "nvidia-uvm"))
    if backend == "amf":
        paths.append(Path("/dev/kfd"))
    devices = {}
    for path in paths:
        try:
            resolved = path.resolve(strict=True)
            info = resolved.stat()
        except OSError:
            continue
        if resolved.is_relative_to("/dev") and stat.S_ISCHR(info.st_mode):
            devices[resolved] = info.st_gid
    return devices


def media_process(argv, *, read_paths=(), output_file=None, output_dir=None, backend=None, render_device=None):
    """The caller declares local I/O; network and pipe inputs grant no file access."""
    env = {"PATH": _PATH, "LANG": "C.UTF-8"}
    if timezone := os.environ.get("TZ"):
        env["TZ"] = timezone
    if sys.platform != "linux":
        env["PATH"] = os.environ.get("PATH", os.defpath)
        if sys.platform == "win32" and (system_root := os.environ.get("SystemRoot")):
            env["SystemRoot"] = system_root
        return argv, {"env": env}
    setpriv = shutil.which("setpriv", path=_PATH)
    if setpriv is None:
        raise OSError("Media privilege helper is not installed")
    devices = _hardware_devices(backend, render_device)
    confined = landlock_available()
    cmd = [setpriv, "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all"]
    if os.geteuid() == 0:
        if read_paths or output_file is not None or output_dir is not None:
            # Preserve NAS ACL access without changing archive ownership.
            cmd += ["--bounding-set=-all,+dac_override", "--regid=65534"]
        else:
            cmd += ["--bounding-set=-all", "--reuid=65534", "--regid=65534"]
        groups = sorted({gid for gid in devices.values() if gid})
        cmd += ["--groups", ",".join(map(str, groups))] if groups else ["--clear-groups"]
    options = {"env": env, "cwd": "/"}
    if not confined:
        _log_path_isolation_unavailable()
        return [*cmd, "--", *argv], options

    cmd += ["--landlock-access", "fs"]

    def allow(path, rights):
        cmd.extend(("--landlock-rule", f"path-beneath:{rights}:{Path(path).resolve(strict=True)}"))

    for path in _SYSTEM_READ:
        if not Path(path).exists() or (path in ("/lib", "/lib64") and Path(path).is_symlink()):
            continue
        rights = "read-file,read-dir" if Path(path).is_dir() else "read-file"
        allow(path, "execute," + rights if path in ("/usr", "/lib", "/lib64") else rights)
    allow("/dev/null", "read-file,write-file")
    if devices:
        for directory in ("/sys/devices", "/sys/class/drm", "/sys/dev/char", "/dev/dri"):
            if Path(directory).exists():
                allow(directory, "read-file,read-dir" if directory.startswith("/sys/") else "read-dir")
        for device in devices:
            allow(device, "read-file,write-file")
    for path in read_paths:
        allow(path, "read-file")
    if output_file is not None:
        # File rules must name an existing inode. Do not accept a symlink
        # or grant write rights to the entire sibling previews/exports folder.
        fd = os.open(output_file, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Media output must be a regular unshared file")
            allow(output_file, "read-file,write-file,truncate")
        finally:
            os.close(fd)
    if output_dir is not None:
        # HLS alone rotates chunks and renames playlists in its private folder.
        allow(output_dir, "read-file,read-dir,make-reg,remove-file,write-file,truncate,refer")
    return [*cmd, "--", *argv], options
