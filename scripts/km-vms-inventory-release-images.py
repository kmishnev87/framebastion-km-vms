#!/usr/bin/env python3
"""Record package and build identities for already-built release images."""
from __future__ import annotations

import argparse
import json
import subprocess
import zipfile
from pathlib import Path

from km_vms_bridge import release_images as images


def run(identity: str, platform: str, program: str, *args: str) -> bytes:
    return subprocess.check_output(
        ["docker", "run", "--rm", "--pull", "never", "--platform", platform, "--network", "none",
         "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true",
         "--pids-limit", "96", "--entrypoint", program, identity, *args],
        timeout=90,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--platform", required=True, choices=sorted(images.PLATFORMS))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error("Inventory output must not exist.")
    try:
        with args.manifest.open("rb") as stream:
            raw = stream.read(images.MAX_MANIFEST + 1)
        doc = images.decode(raw)
        manifest = images.parse_manifest(raw, commit=doc["source_commit"], version=doc["version"],
                                         expected_digest=images.checksum(raw))
        rows = manifest.platforms[args.platform]
        with zipfile.ZipFile(args.output, "x", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("km-vms-images.json", raw)
            for role in images.ROLES:
                identity = rows[role]["image_id"]
                view = images.decode(subprocess.check_output(
                    ["docker", "image", "inspect", "--format", "{{json .}}", identity], timeout=15
                ))
                images.inspect_image(view, role=role, platform=args.platform,
                                     commit=doc["source_commit"], version=doc["version"], image_id=identity)
                if role in {"api", "recorder"}:
                    fmt = ("${binary:Package}\t${Version}\t${Architecture}\t${source:Package}\t"
                           "${source:Version}\t${db:Status-Status}\n")
                    bundle.writestr(f"{role}/debian.tsv", run(identity, args.platform, "/usr/bin/dpkg-query", "-W", "-f=" + fmt))
                    ffmpeg = "/usr/lib/jellyfin-ffmpeg/ffmpeg" if role == "api" else "/usr/bin/ffmpeg"
                    bundle.writestr(f"{role}/ffmpeg.txt", run(identity, args.platform, ffmpeg, "-version"))
                    probe = ("import importlib.metadata as m,json;"
                             "print(json.dumps(sorted((d.metadata['Name'],d.version) "
                             "for d in m.distributions() if d.metadata['Name'])))")
                    bundle.writestr(f"{role}/python.json", run(identity, args.platform, "/usr/local/bin/python3", "-IBc", probe))
                else:
                    bundle.writestr(f"{role}/aports.txt", run(identity, args.platform, "/bin/cat", "/lib/apk/db/installed"))
                    bundle.writestr(f"{role}/alpine-release", run(identity, args.platform, "/bin/cat", "/etc/alpine-release"))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, images.ImageDeliveryError) as exc:
        parser.exit(1, f"Could not record release image inventory: {exc}\n")


if __name__ == "__main__":
    main()
