"""Server-local reader for the optional Recorder media tap; never opens RTSP."""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import socket
import stat
import sys


@dataclass(frozen=True)
class RecorderIngress:
    path: Path
    identity: bytes

    @classmethod
    def candidate(cls, preview_root, camera, stream, url):
        if sys.platform != "linux" or stream not in {"main", "sub"}:
            return None
        original = camera.rtsp_main_url if stream == "main" else camera.rtsp_sub_url
        if not original or original != url or not url.lower().startswith(("rtsp://", "rtsps://")):
            return None
        transport = (camera.rtsp_transport or "tcp").lower()
        base = Path(preview_root) / ".ai-events" / ".live-relay"
        path = base / f"{int(camera.id)}-{stream}.sock"
        try:
            info = base.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or not stat.S_ISSOCK(path.lstat().st_mode):
                return None
        except OSError:
            return None
        fingerprint = hashlib.sha256("\0".join((str(camera.id), stream, transport, url)).encode()).hexdigest()
        return cls(path, b"KMVMSR1 " + fingerprint.encode("ascii"))

    def connect(self):
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            peer.settimeout(0.25)
            peer.connect(str(self.path))
            prefix = bytearray()
            while len(prefix) < len(self.identity):
                chunk = peer.recv(len(self.identity) - len(prefix))
                if not chunk:
                    raise OSError("Recorder ingress closed before identification")
                prefix.extend(chunk)
            if prefix != self.identity:
                raise OSError("Recorder ingress does not match the camera configuration")
            peer.setblocking(True)
            return peer
        except BaseException:
            peer.close()
            raise
