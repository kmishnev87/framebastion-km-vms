#!/usr/bin/env python3
"""Build a committed release on a release host. Publication is strictly opt-in."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from km_vms_bridge import release_images as images


def command(*args, capture=False):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None).stdout


def push_digest(output: str, tag: str) -> str:
    tag = tag.rsplit(":", 1)[1]
    matches = re.findall(rf"^{re.escape(tag)}: digest: (sha256:[0-9a-f]{{64}}) size: [1-9][0-9]*\s*$", output, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Docker did not report exactly one manifest digest for the pushed tag.")
    return matches[0]


_TRANSIENT_PUSH = re.compile(
    r"unknown blob|manifest blob unknown|connection (?:reset|timed out)|TLS handshake timeout"
    r"|unexpected EOF|\b(?:429|502|503|504)\b|i/o timeout",
    re.IGNORECASE,
)
_PERMISSION_PUSH = re.compile(r"unauthorized|permission denied|denied:|\b(?:401|403)\b", re.IGNORECASE)
_PUSH_DELAYS = (5, 15)


def push_platform(*, platform: str, ref: str, run=command, pause=time.sleep) -> str:
    """Retry a temporary registry failure on this same already-built platform image."""
    for attempt in range(len(_PUSH_DELAYS) + 1):
        try:
            return push_digest(run("docker", "image", "push", "--platform", platform, ref, capture=True), ref)
        except subprocess.CalledProcessError as exc:
            diagnostic = "\n".join((exc.stderr or "", exc.stdout or ""))
            transient = _TRANSIENT_PUSH.search(diagnostic)
            if (_PERMISSION_PUSH.search(diagnostic) or not transient or attempt == len(_PUSH_DELAYS)):
                # Avoid logging registry response URLs that can carry credentials.
                reason = transient.group(0) if transient else "non-retryable Docker error"
                if _PERMISSION_PUSH.search(diagnostic):
                    reason = "registry access denied"
                raise ValueError(f"Docker push failed for {ref}: {reason}.") from exc
            delay = _PUSH_DELAYS[attempt]
            print(f"Registry returned {transient.group(0)} for {ref}; retrying the upload in {delay}s.", flush=True)
            pause(delay)
    raise AssertionError("push retry did not terminate")


def build_release(source: Path, *, commit: str, version: str, platform: str, publish: bool, verify_upgrade=False, run=command) -> dict:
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

    if verify_upgrade and platform == "linux/amd64":
        run(sys.executable, str(Path(__file__).with_name("km-vms-check-release-upgrade.py")),
            "--commit", commit, "--image", built["api"])

    published = {}
    if publish:
        for role, image_id in built.items():
            pushed = f"{images.image_repo(role)}:{tag}"
            run("docker", "tag", image_id, pushed)
            # Export the platform manifest itself, not an index which may include attestations.
            digest = push_platform(platform=platform, ref=pushed, run=run)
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
                                      publish=args.publish_to_ghcr, verify_upgrade=args.publish_to_ghcr)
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
