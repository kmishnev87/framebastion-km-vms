"""Reject a Recorder image that loads the wrong FFmpeg when it imports PyAV."""

from ctypes import CDLL, c_char_p
from importlib.metadata import version
from pathlib import Path
from shlex import split

import av


LIBDIR = Path("/opt/kmvms-pyav/lib")
LIBRARIES = ("avcodec", "avdevice", "avfilter", "avformat", "avutil", "swresample", "swscale")
REQUIRED_FLAGS = {"--disable-autodetect", "--disable-gpl", "--disable-nonfree", "--enable-libdav1d"}
FORBIDDEN_FLAGS = {"--enable-gpl", "--enable-nonfree", "--enable-libx264", "--enable-libx265"}


def mapped_shared_objects():
    lines = Path("/proc/self/maps").read_text().splitlines()
    return {
        Path(columns[5])
        for line in lines
        if len(columns := line.split(maxsplit=5)) == 6 and columns[5].startswith("/")
    }


def check_runtime():
    if version("av") != "16.1.0" or av.__version__ != "16.1.0":
        raise RuntimeError("Unexpected PyAV version")
    paths = mapped_shared_objects()
    if any(path.name.startswith(("libx264", "libx265")) for path in paths):
        raise RuntimeError("A GPL encoder was loaded into the PyAV process")

    for name in LIBRARIES:
        loaded = {path.resolve() for path in paths if path.name.startswith(f"lib{name}.so.")}
        if len(loaded) != 1 or any(path.parent != LIBDIR for path in loaded):
            raise RuntimeError(f"PyAV did not resolve private lib{name}: {sorted(loaded)}")
        library = CDLL(str(loaded.pop()))
        license_fn = getattr(library, f"{name}_license")
        license_fn.restype = c_char_p
        if not license_fn().startswith(b"LGPL"):
            raise RuntimeError(f"Unexpected FFmpeg license for {name}: {license_fn()!r}")
        configuration = getattr(library, f"{name}_configuration")
        configuration.restype = c_char_p
        flags = set(split(configuration().decode("ascii")))
        if REQUIRED_FLAGS - flags or flags & FORBIDDEN_FLAGS:
            raise RuntimeError(f"Unexpected FFmpeg build flags for {name}")

    if any(name.startswith(("libx264", "libx265")) for name in av.codecs_available):
        raise RuntimeError("A GPL encoder is exposed to PyAV")
    for decoder in ("h264", "hevc", "mjpeg", "mpeg4", "aac"):
        av.CodecContext.create(decoder, "r")
    av.CodecContext.create("mjpeg", "w")
    if av.CodecContext.create("av1", "r").codec.name != "libdav1d":
        raise RuntimeError("No software AV1 decoder")
    for container in ("nut", "mp4", "matroska"):
        if container not in av.formats_available:
            raise RuntimeError(f"Missing container support: {container}")
    print("PyAV 16.1.0: isolated LGPL FFmpeg libraries, required codecs and containers verified")


if __name__ == "__main__":
    check_runtime()
