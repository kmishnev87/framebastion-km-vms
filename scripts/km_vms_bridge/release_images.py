"""Official prebuilt images, pinned by the same annotated tag as the source."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


OFFICIAL_REPO = "kmishnev87/framebastion-km-vms"
SOURCE_LABEL = f"https://github.com/{OFFICIAL_REPO}"
REGISTRY = "ghcr.io"
POLICY = "release/km-vms-image-delivery.json"
ASSET = "km-vms-images.json"
PIN_LABEL = "KMVMS-Images-SHA256:"
ROLES = ("api", "recorder", "web", "update-helper", "update-control")
CONTEXTS = {**{role: f"apps/{role}" for role in ROLES}, "update-control": "apps/update-control-plane"}
ALIASES = {
    "schema-update": "api", "camera-discovery": "api", "api": "api", "restore-executor": "api",
    "recorder": "recorder", "web": "web", "update-helper": "update-helper",
    "update-helper-bootstrap": "update-helper", "update-status-reader": "update-control",
    "update-retry-admission": "update-control",
}
BASES = {"postgres": "postgres", "redis": "redis", "nginx": "nginx", "setup-helper": "docker"}
PROFILED_ALIASES = {"restore-executor"}
PLATFORMS = {"linux/amd64", "linux/arm64"}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
MAX_MANIFEST = 64 * 1024
MAX_METADATA = 1024 * 1024


class ImageDeliveryError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _require(ok, message: str, code: str = "slot_release_images_invalid") -> None:
    if not ok:
        raise ImageDeliveryError(code, message)


def _unique_fields(pairs):
    fields = {}
    for name, value in pairs:
        _require(name not in fields, "Duplicate field in release-image metadata.")
        fields[name] = value
    return fields


def decode(data: bytes, limit: int = MAX_METADATA) -> dict:
    _require(isinstance(data, bytes) and 0 < len(data) <= limit, "Release-image metadata size is invalid.")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ImageDeliveryError("slot_release_images_invalid", "Release-image metadata is not valid JSON.") from exc
    _require(type(value) is dict, "Release-image metadata must be a JSON object.")
    return value


def checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def requires_prebuilt(source: Path) -> bool:
    path = source / POLICY
    if not path.exists() and not path.is_symlink():
        return False  # A historical release whose source still used local builds.
    _require(not path.is_symlink() and path.is_file(), "Unsafe release-image policy.")
    with path.open("rb") as stream:
        validate_policy(stream.read(MAX_MANIFEST + 1))
    return True


def validate_policy(data: bytes) -> None:
    policy = decode(data, MAX_MANIFEST)
    _require(type(policy.get("schema_version")) is int and policy == {
        "schema_version": 1, "mode": "github-registry", "manifest_asset": ASSET,
    }, "Unsupported release-image policy.")


def target_tag(source: Path, version: str) -> str:
    _require(VERSION.fullmatch(version), "Prebuilt delivery requires a stable release version.")
    tag = f"v{version}"
    path = source / "release/km-vms-release.json"
    _require(not path.is_symlink() and path.is_file(), "Missing official release descriptor.")
    with path.open("rb") as stream:
        descriptor = decode(stream.read(MAX_METADATA + 1))
    _require(descriptor.get("source_repo") == OFFICIAL_REPO and descriptor.get("version") == version
             and descriptor.get("tag") == tag and descriptor.get("source_ref") == tag,
             "Release-image delivery requires the exact official repository and version.")
    return tag


def annotation_digest(message: str) -> str:
    _require(isinstance(message, str), "The release tag must be annotated.")
    lines = [line.strip().removeprefix(PIN_LABEL).strip() for line in message.splitlines()
             if line.strip().startswith(PIN_LABEL)]
    _require(len(lines) == 1 and DIGEST.fullmatch(lines[0]), "The release tag must pin exactly one image-manifest SHA-256.")
    return lines[0]


def image_repo(role: str) -> str:
    _require(role in ROLES, "Unknown published image role.")
    return f"{REGISTRY}/kmishnev87/framebastion-km-vms-{role}"


def image_labels(role: str, commit: str, version: str) -> dict[str, str]:
    return {
        "org.opencontainers.image.source": SOURCE_LABEL,
        "org.opencontainers.image.revision": commit,
        "org.opencontainers.image.version": version,
        "org.km-vms.image.role": role,
    }


@dataclass(frozen=True)
class Manifest:
    commit: str
    version: str
    digest: str
    platforms: dict


def parse_manifest(data: bytes, *, commit: str, version: str, expected_digest: str) -> Manifest:
    _require(SHA.fullmatch(commit) and VERSION.fullmatch(version) and DIGEST.fullmatch(expected_digest),
             "Invalid release-image identity.")
    doc = decode(data, MAX_MANIFEST)
    _require(checksum(data) == expected_digest, "The image manifest SHA-256 does not match the annotated tag.")
    _require(set(doc) == {"schema_version", "source_repo", "source_commit", "version", "tag", "platforms"}
             and type(doc["schema_version"]) is int and doc["schema_version"] == 1
             and doc["source_repo"] == OFFICIAL_REPO and doc["source_commit"] == commit
             and doc["version"] == version and doc["tag"] == f"v{version}",
             "Image manifest belongs to a different release or repository.")
    platforms = doc["platforms"]
    _require(type(platforms) is dict and platforms and set(platforms) <= PLATFORMS,
             "The image manifest does not declare supported platforms.")
    for images in platforms.values():
        _require(type(images) is dict and set(images) == set(ROLES), "The image manifest does not contain all required images.")
        for item in images.values():
            _require(type(item) is dict and set(item) == {"manifest_digest", "image_id"}
                     and all(isinstance(value, str) and DIGEST.fullmatch(value) for value in item.values()),
                     "A published image is not pinned by digest and image ID.")
    return Manifest(commit, version, expected_digest, platforms)


class _TrustedRedirects(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        _require(dest.scheme == "https" and dest.netloc in self.hosts,
                 "Release-image download redirected outside the trusted HTTPS endpoints.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, *, limit: int, accept: str = "application/vnd.github+json", token: str = "",
          redirects=()) -> bytes:
    """Only built-in callers choose endpoints. Credentials never follow redirects."""
    request = Request(url, headers={"Accept": accept, "User-Agent": "km-vms-release-images"})
    if token:
        request.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with build_opener(_TrustedRedirects(redirects)).open(request, timeout=22) as response:
            result = response.read(limit + 1)
    except (URLError, OSError, ValueError) as exc:
        raise ImageDeliveryError("slot_release_images_unavailable", "Could not read the pinned release images from GitHub.") from exc
    _require(0 < len(result) <= limit, "Release-image download is empty or too large.")
    return result


def validate_asset(release: dict, tag: str, expected_digest: str) -> dict:
    _require(release.get("tag_name") == tag and isinstance(release.get("assets"), list),
             "GitHub returned metadata for the wrong release.")
    matches = [asset for asset in release["assets"] if type(asset) is dict and asset.get("name") == ASSET]
    _require(len(matches) == 1, "Published release is missing its image manifest.", "slot_release_images_unavailable")
    asset = matches[0]
    _require(asset.get("state") == "uploaded" and asset.get("digest") == expected_digest
             and type(asset.get("id")) is int and asset["id"] > 0
             and type(asset.get("size")) is int and 0 < asset["size"] <= MAX_MANIFEST,
             "GitHub's image asset size or SHA-256 does not match the pinned manifest.")
    return asset


def read_published_manifest(source: Path, *, commit: str, version: str, token: str = "", read=fetch) -> Manifest:
    tag = target_tag(source, version)
    _require(SHA.fullmatch(commit), "Prebuilt delivery needs the full trusted source commit.")
    api = f"https://api.github.com/repos/{OFFICIAL_REPO}"

    def api_json(path):
        return decode(read(api + path, limit=MAX_METADATA, token=token))

    ref = api_json(f"/git/ref/tags/{tag}")
    obj = ref.get("object")
    _require(ref.get("ref") == f"refs/tags/{tag}" and type(obj) is dict and obj.get("type") == "tag"
             and isinstance(obj.get("sha"), str) and SHA.fullmatch(obj["sha"]), "Official release tag is not annotated.")
    annotated = api_json(f"/git/tags/{obj['sha']}")
    target = annotated.get("object")
    _require(annotated.get("sha") == obj["sha"] and annotated.get("tag") == tag and type(target) is dict
             and target.get("type") == "commit" and target.get("sha") == commit,
             "Published release tag no longer identifies the trusted source commit.")
    digest = annotation_digest(annotated.get("message"))
    release = api_json(f"/releases/tags/{tag}")
    _require(release.get("draft") is False and release.get("prerelease") is False, "Official release is not published.",
             "slot_release_images_unavailable")
    asset = validate_asset(release, tag, digest)
    # Public binary assets use the canonical downloads URL; private assets
    # use API authentication only on the first request.
    url = (api + f"/releases/assets/{asset['id']}" if token else
           f"{SOURCE_LABEL}/releases/download/{tag}/{ASSET}")
    binary = read(url, limit=MAX_MANIFEST, accept="application/octet-stream", token=token,
                  redirects=("release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com"))
    _require(len(binary) == asset["size"], "Downloaded image manifest has an unexpected size.")
    return parse_manifest(binary, commit=commit, version=version, expected_digest=digest)


def normalize_platform(value: str) -> str:
    value = {"linux/x86_64": "linux/amd64", "linux/aarch64": "linux/arm64"}.get(value, value)
    _require(value in PLATFORMS, "No prebuilt images for this Docker platform.", "slot_release_platform_unavailable")
    return value


def inspect_image(payload: dict, *, role: str, platform: str, commit: str, version: str, image_id: str) -> None:
    platform_os, architecture = platform.split("/")
    config = payload.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    _require(payload.get("Id") == image_id and payload.get("Os") == platform_os and payload.get("Architecture") == architecture
             and isinstance(labels, dict) and all(labels.get(key) == value for key, value in image_labels(role, commit, version).items()),
             f"The {role} image identity, source, version or platform does not match its release manifest.")


def slot_image(project: str, slot_id: str, role: str) -> str:
    prefix = "km-vms-" if role in {"update-helper", "update-control"} else ""
    return f"{prefix}{project}-{role}:{slot_id}"


def _platform_images(manifest: Manifest, run) -> tuple[str, dict]:
    platform = normalize_platform(run(
        ["docker", "info", "--format", "{{.OSType}}/{{.Architecture}}"], timeout=30,
        error_code="slot_release_platform_unavailable", error_message="Docker platform could not be determined.",
    ).stdout.strip())
    images = manifest.platforms.get(platform)
    _require(images, f"No prebuilt images in this release for {platform}.", "slot_release_platform_unavailable")
    return platform, images


def verify_cached_evidence(manifest: Manifest, evidence: dict, run) -> None:
    """Existing immutable aliases are verified by the slot engine; bind their IDs to this release."""
    _, images = _platform_images(manifest, run)
    services = evidence.get("services", {})
    # At least one recorded identity per built role; check every other recorded alias as well.
    _require(set(ALIASES[name] for name in services if name in ALIASES) == set(ROLES)
             and all(services[name]["image_id"] == images[role]["image_id"]
                     for name, role in ALIASES.items() if name in services),
             "Stored target images differ from the pinned release manifest.")


def prepare_images(manifest: Manifest, *, project: str, slot_id: str, refs: dict, run) -> None:
    _require(PROJECT.fullmatch(project) and slot_id == f"release-{manifest.commit}", "Wrong project or slot for prebuilt images.")
    # Check the full planned names before dealing with any image aliases.
    for service, role in ALIASES.items():
        if service in PROFILED_ALIASES and service not in refs:
            continue
        _require(refs.get(service) == slot_image(project, slot_id, role), "Release-image Compose aliases contradict the slot.")
    for service, base in BASES.items():
        ref = refs.get(service)
        _require(isinstance(ref, str) and re.fullmatch(rf"(?:docker\.io/library/)?{base}:[0-9A-Za-z._-]+@sha256:[a-f0-9]{{64}}", ref),
                 "An infrastructure image is not pinned to its official repository and digest.")

    def docker(*args, timeout=30, check=True):
        return run(["docker", *args], timeout=timeout, check=check,
                   error_code="slot_release_image_pull_failed", error_message="A verified release image could not be obtained. The installed release was not switched.")

    platform, images = _platform_images(manifest, run)
    for service in BASES:
        ref = refs[service]
        if docker("image", "inspect", "--format", "{{.Id}}", ref, check=False).returncode:
            docker("pull", "--platform", platform, ref, timeout=900)
    verified = {}
    for role in ROLES:
        item = images[role]
        ref = f"{image_repo(role)}@{item['manifest_digest']}"
        docker("pull", "--platform", platform, ref, timeout=900)
        data = decode(docker("image", "inspect", "--format", "{{json .}}", ref).stdout.encode("utf-8"))
        inspect_image(data, role=role, platform=platform, commit=manifest.commit,
                      version=manifest.version, image_id=item["image_id"])
        verified[role] = item["image_id"]
    for role, image_id in verified.items():
        docker("tag", image_id, slot_image(project, slot_id, role))


def verify_anonymous_registry(manifest: Manifest, read=fetch) -> None:
    """Publication preflight: a consumer must be able to read each pinned OCI manifest."""
    for platform, images in manifest.platforms.items():
        for role, item in images.items():
            path = image_repo(role).split("/", 1)[1]
            query = urlencode({"service": REGISTRY, "scope": f"repository:{path}:pull"})
            token = decode(read(f"https://{REGISTRY}/token?{query}", limit=MAX_METADATA)).get("token")
            _require(isinstance(token, str) and token, f"The {role} image must be readable anonymously.")
            digest = item["manifest_digest"]
            data = read(f"https://{REGISTRY}/v2/{path}/manifests/{digest}", limit=MAX_METADATA, token=token,
                        accept="application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")
            content = decode(data)
            config = content.get("config")
            _require(checksum(data) == digest and content.get("schemaVersion") == 2 and type(config) is dict
                     and config.get("digest") == item["image_id"], f"The public {role} image for {platform} has the wrong digest or config.")
