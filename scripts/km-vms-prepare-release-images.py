#!/usr/bin/env python3
"""Build a committed release on a release host. Publication is strictly opt-in."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from km_vms_bridge import release_images as images


def command(*args, capture=False):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None).stdout


def push_digest(output: str, tag: str) -> str:
    tag = tag.rsplit(":", 1)[1]
    matches = re.findall(rf"^{re.escape(tag)}: digest: (sha256:[0-9a-f]{{64}}) size: [1-9][0-9]*\s*$", output, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Docker did not report exactly one manifest digest for the pushed tag.")
    return matches[0]


def build_release(source: Path, *, commit: str, version: str, platform: str, publish: bool, run=command) -> dict:
    architecture = platform.split("/", 1)[1]
    tag = f"sha-{commit}-{architecture}"
    built = {}
    for role in images.ROLES:
        ref = f"km-vms-release-build-{role}:{tag}"
        labels = [part for key, val in images.image_labels(role, commit, version).items() for part in ("--label", f"{key}={val}")]
        run("docker", "build", "--platform", platform, *labels, "--tag", ref, str(source / images.CONTEXTS[role]))
        payload = images.decode(run("docker", "image", "inspect", "--format", "{{json .}}", ref, capture=True).encode("utf-8"))
        image_id = payload.get("Id")
        if not isinstance(image_id, str) or not images.DIGEST.fullmatch(image_id):
            raise ValueError(f"Missing Docker image ID for {role}.")
        images.inspect_image(payload, role=role, platform=platform, commit=commit, version=version, image_id=image_id)
        built[role] = image_id

    published = {}
    if publish:
        for role, image_id in built.items():
            pushed = f"{images.image_repo(role)}:{tag}"
            run("docker", "tag", image_id, pushed)
            # Export the platform manifest itself, not an index which may include attestations.
            digest = push_digest(run("docker", "image", "push", "--platform", platform, pushed, capture=True), pushed)
            published[role] = {"manifest_digest": digest, "image_id": image_id}
            print(f"{role}: {digest}", flush=True)
    return published


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True, help="Full release source commit, never a branch or movable tag.")
    parser.add_argument("--platform", default="linux/amd64", choices=sorted(images.PLATFORMS))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build-only", action="store_true")
    mode.add_argument("--publish-to-ghcr", action="store_true")
    parser.add_argument("--output", type=Path, help="New km-vms-images.json file; required with --publish-to-ghcr.")
    args = parser.parse_args()
    if not images.SHA.fullmatch(args.commit):
        parser.error("--commit must be a full lower-case 40-hex source commit")
    if args.publish_to_ghcr != (args.output is not None):
        parser.error("--output is required only with --publish-to-ghcr")
    if args.output is not None and (args.output.name != images.ASSET or args.output.exists() or args.output.is_symlink() or not args.output.parent.is_dir()):
        parser.error(f"--output must be a new {images.ASSET} in an existing directory")

    paths = sorted({*images.CONTEXTS.values(), images.POLICY, "release/km-vms-release.json"})
    try:
        # Stage only Git blobs from this commit; no dirty tree, build cache, local settings or secrets enter the contexts.
        with tempfile.TemporaryDirectory(prefix="km-vms-release-images-") as temp:
            directory = Path(temp)
            command("git", "archive", "--format=tar", "-o", str(directory / "source.tar"), args.commit, "--", *paths)
            # The supported release runner has Python 3.12+ with the safe tar extraction filter.
            with tarfile.open(directory / "source.tar") as archive:
                archive.extractall(directory, filter="data")
            if not images.requires_prebuilt(directory):
                raise ValueError("This commit is not a prebuilt-image release.")
            version = images.decode((directory / "release/km-vms-release.json").read_bytes()).get("version")
            if not isinstance(version, str):
                raise ValueError("Release descriptor has no version.")
            tag = images.target_tag(directory, version)
            published = build_release(directory, commit=args.commit, version=version, platform=args.platform,
                                      publish=args.publish_to_ghcr)
        if args.output:
            data = (json.dumps({"schema_version": 1, "source_repo": images.OFFICIAL_REPO, "source_commit": args.commit,
                                "version": version, "tag": tag, "platforms": {args.platform: published}},
                               indent=2, sort_keys=True) + "\n").encode("utf-8")
            digest = images.checksum(data)
            images.parse_manifest(data, commit=args.commit, version=version, expected_digest=digest)
            with args.output.open("xb") as stream:
                stream.write(data)
            print(f"{images.PIN_LABEL} {digest}")
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError, images.ImageDeliveryError) as exc:
        parser.exit(1, f"Release image preparation failed: {exc}\n")


if __name__ == "__main__":
    main()
