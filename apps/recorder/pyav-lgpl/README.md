# Recorder's PyAV runtime

PyAV 16.1.0 is built from source against private LGPL FFmpeg 8.0.3 libraries.
The PyPI binary distribution of PyAV is not used in the Recorder image.
The Debian command-line FFmpeg in Recorder and the Jellyfin build in API are
independent and keep their existing packages.

The private FFmpeg build uses shared libraries with GPL and non-redistributable
options disabled. It keeps H.264, HEVC and JPEG decoding and JPEG encoding.
The pinned BSD-licensed dav1d library provides software AV1 decoding. PyAV
copies compressed video and audio packets for buffered recording without
initializing a video encoder. This is independent of GPU/CPU inference in the
application.

The corresponding source archives, their SHA-256 checksums, license notices
and build recipe are included at /usr/share/kmvms/pyav-lgpl/. They retain their
original licenses. The FFmpeg archive includes the source tree's original
notices, including those of files not compiled into the shared libraries.

To rebuild, use the Recorder Dockerfile's builder packages and this recipe
on the same architecture and base image. Source archives can be supplied
through the optional build-time variable KMVMS_PYAV_SOURCE_DIR; the script
checks the hashes in either case. For a modified, ABI-compatible LGPL library,
a derived image can replace its files under /opt/kmvms-pyav/lib/ with the
rebuilt shared files and their SONAME links. If the ABI changes, rebuild the
bindings against the matching libraries. Do not apply system-wide loader
configuration or change the separate command-line FFmpeg packages.
The official image runs verify_runtime.py at build time.
