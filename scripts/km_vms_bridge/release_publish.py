"""Draft-first publication for releases which require downloadable images."""
from .release_images import ASSET, ImageDeliveryError, Manifest, validate_asset


def _release_state(release, tag):
    if (not isinstance(release, dict) or release.get("tag_name") != tag
            or type(release.get("id")) is not int or release["id"] <= 0
            or type(release.get("draft")) is not bool or release.get("prerelease") is not False
            or not isinstance(release.get("assets"), list)):
        raise ImageDeliveryError("slot_release_images_invalid", "GitHub returned ambiguous release metadata.")
    return release


def find_release(api, tag):
    status, published = api(f"/releases/tags/{tag}")
    if status != 404:
        return _release_state(published, tag)
    # GitHub's by-tag endpoint may omit drafts. Search the authenticated list before creating one.
    for page in range(1, 21):
        status, releases = api(f"/releases?per_page=30&page={page}")
        if status != 200 or not isinstance(releases, list):
            break
        matches = [item for item in releases if isinstance(item, dict) and item.get("tag_name") == tag]
        if len(matches) > 1:
            break
        if matches:
            return _release_state(matches[0], tag)
        if len(releases) < 30:
            return None
    raise ImageDeliveryError("slot_release_images_invalid", "Could not unambiguously find the existing release or draft.")


def require_uploaded(release, manifest: Manifest, data: bytes):
    asset = validate_asset(release, f"v{manifest.version}", manifest.digest)
    if asset["size"] != len(data):
        raise ImageDeliveryError("slot_release_images_invalid", "Uploaded manifest has the wrong size.")


def publish_prebuilt(api, release, payload, manifest: Manifest, data: bytes) -> bool:
    """Return False for an existing valid release. Never edit an existing public release."""
    tag = f"v{manifest.version}"
    if release is not None and not release["draft"]:
        require_uploaded(release, manifest, data)
        return False
    if release is None:
        status, release = api("/releases", method="POST", payload={**payload, "draft": True})
        release = _release_state(release, tag)
        if status != 201 or not release["draft"]:
            raise ImageDeliveryError("slot_release_images_invalid", "Failed to create a draft for the release images.")
    release_id = release["id"]
    if not any(isinstance(a, dict) and a.get("name") == ASSET for a in release["assets"]):
        status, asset = api(f"/releases/{release_id}/assets?name={ASSET}", method="POST", upload=data)
        if status != 201:
            raise ImageDeliveryError("slot_release_images_unavailable", "GitHub did not accept the image manifest; release remains a draft.")
        require_uploaded({"tag_name": tag, "assets": [asset]}, manifest, data)
    # Re-read the draft by ID. A successful upload response alone is not evidence it is attached.
    status, draft = api(f"/releases/{release_id}")
    draft = _release_state(draft, tag)
    if status != 200 or draft["id"] != release_id or not draft["draft"]:
        raise ImageDeliveryError("slot_release_images_invalid", "GitHub draft changed before release publication.")
    require_uploaded(draft, manifest, data)
    status, result = api(f"/releases/{release_id}", method="PATCH", payload={"draft": False})
    result = _release_state(result, tag)
    if status != 200 or result["id"] != release_id or result["draft"]:
        raise ImageDeliveryError("slot_release_images_invalid", "GitHub did not confirm publication of the draft.")
    require_uploaded(result, manifest, data)
    return True
