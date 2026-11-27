#!/usr/bin/env python3
"""Combine separately built, digest-pinned platform sets for one release."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from km_vms_bridge import release_images as images


def combine(parts: list[bytes], *, commit: str, version: str) -> bytes:
    if len(parts) != len(images.PLATFORMS):
        raise ValueError("Expected exactly one image manifest per supported platform.")
    platforms = {}
    for content in parts:
        manifest = images.parse_manifest(
            content, commit=commit, version=version, expected_digest=images.checksum(content)
        )
        if len(manifest.platforms) != 1 or platforms.keys() & manifest.platforms.keys():
            raise ValueError("Platform image manifests overlap or do not represent a single platform.")
        platforms.update(manifest.platforms)
    if set(platforms) != images.PLATFORMS:
        raise ValueError("The release image manifest must cover both Linux platforms.")
    data = (json.dumps(
        {"schema_version": 1, "source_repo": images.OFFICIAL_REPO, "source_commit": commit,
         "version": version, "tag": f"v{version}", "platforms": platforms},
        indent=2, sort_keys=True,
    ) + "\n").encode("utf-8")
    images.parse_manifest(data, commit=commit, version=version, expected_digest=images.checksum(data))
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("parts", nargs=2, type=Path)
    args = parser.parse_args()
    if not images.SHA.fullmatch(args.commit):
        parser.error("Expected the full release commit.")
    if args.output.name != images.ASSET or args.output.exists() or args.output.is_symlink():
        parser.error(f"Expected a new {images.ASSET} path.")
    try:
        descriptor = images.decode((Path(__file__).resolve().parents[1] / "release/km-vms-release.json").read_bytes())
        if descriptor.get("source_repo") != images.OFFICIAL_REPO:
            raise ValueError("Release descriptor belongs to a different repository.")
        parts = []
        for path in args.parts:
            with path.open("rb") as stream:
                parts.append(stream.read(images.MAX_MANIFEST + 1))
        data = combine(parts, commit=args.commit, version=descriptor["version"])
        with args.output.open("xb") as stream:
            stream.write(data)
        print(f"{images.PIN_LABEL} {images.checksum(data)}")
    except (OSError, ValueError, KeyError, images.ImageDeliveryError) as exc:
        parser.exit(1, f"Release image merge failed: {exc}\n")


if __name__ == "__main__":
    main()
