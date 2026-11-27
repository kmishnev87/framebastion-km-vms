#!/bin/sh
set -eu
umask 022
export LC_ALL=C

recipe=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
out=$1
prefix=/opt/kmvms-pyav
jobs=${KMVMS_PYAV_BUILD_JOBS:-4}
case "$jobs" in
    ""|0|*[!0-9]*) echo "Invalid PyAV build job count" >&2; exit 1 ;;
esac

work=$(mktemp -d /tmp/kmvms-pyav.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
manifest="$out/usr/share/kmvms/pyav-lgpl"
mkdir -p "$manifest/sources" "$out$prefix/lib" "$work/wheels"

while read -r digest archive url; do
    # The lock pins source archives, never a binary PyAV distribution.
    if [ -n "${KMVMS_PYAV_SOURCE_DIR:-}" ]; then
        cp -- "$KMVMS_PYAV_SOURCE_DIR/$archive" "$manifest/sources/$archive"
    else
        curl -fsSL --proto '=https' --proto-redir '=https' \
            --connect-timeout 25 --speed-limit 4096 --speed-time 60 \
            --retry 3 --max-time 300 "$url" -o "$manifest/sources/$archive"
    fi
    printf '%s  %s\n' "$digest" "$manifest/sources/$archive" | sha256sum -c -
    tar -xf "$manifest/sources/$archive" -C "$work"
done < "$recipe/sources.lock"

python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
    -r "$recipe/requirements-build.lock"

# Preserve software AV1 decoding with the same pinned BSD library on both
# architectures; our code does not initialize hardware AV1 decoding here.
meson setup "$work/dav1d-build" "$work/dav1d-1.5.3" \
    --prefix="$work/dav1d" --libdir=lib --buildtype=release \
    -Ddefault_library=static -Db_staticpic=true -Denable_tools=false \
    -Denable_tests=false -Dxxhash_muxer=disabled
meson compile -C "$work/dav1d-build" -j "$jobs"
meson install -C "$work/dav1d-build"

(
    cd "$work/ffmpeg-8.0.3"
    # Write RUNPATH into the ELF libraries, not into pkg-config metadata:
    # PyAV's build only accepts a limited set of pkg-config flags.
    PKG_CONFIG_PATH="$work/dav1d/lib/pkgconfig" \
    PKG_CONFIG_LIBDIR="$work/dav1d/lib/pkgconfig" \
        ./configure --prefix="$prefix" --extra-ldsoflags="-Wl,-rpath,$prefix/lib" \
        --disable-autodetect --disable-gpl --disable-nonfree \
        --enable-shared --disable-static --disable-programs --disable-doc --disable-debug \
        --enable-libdav1d --disable-decoder=av1 --pkg-config-flags=--static
    make -j"$jobs"
    make install
)

# Restrict discovery to this prefix; never link to Debian's libav* packages.
PKG_CONFIG_PATH="$prefix/lib/pkgconfig" \
PKG_CONFIG_LIBDIR="$prefix/lib/pkgconfig" \
LDFLAGS="-Wl,-rpath,$prefix/lib" \
    python -m pip wheel --no-build-isolation --no-deps --no-index \
    --wheel-dir "$work/wheels" "$work/av-16.1.0"
python -m pip install --no-index --no-deps --prefix "$out/usr/local" \
    "$work/wheels/"av-16.1.0-*.whl

for library in avcodec avdevice avfilter avformat avutil swresample swscale; do
    cp -a -- "$prefix/lib/lib$library.so."* "$out$prefix/lib/"
done
cp -- "$recipe/build.sh" "$recipe/sources.lock" "$recipe/requirements-build.lock" \
    "$recipe/verify_runtime.py" "$recipe/README.md" "$manifest/"
cp -- "$work/ffmpeg-8.0.3/COPYING.LGPLv2.1" "$manifest/FFmpeg-COPYING.LGPLv2.1"
cp -- "$work/ffmpeg-8.0.3/LICENSE.md" "$manifest/FFmpeg-LICENSE.md"
cp -- "$work/dav1d-1.5.3/COPYING" "$manifest/dav1d-COPYING"
cp -- "$work/av-16.1.0/LICENSE.txt" "$manifest/PyAV-LICENSE.txt"
