import importlib.util
import json
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[3]
COMMIT = "a" * 40
TAG_OBJECT = "b" * 40
VERSION = "1.2.3"
TAG = "v" + VERSION
SLOT = "release-" + COMMIT


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from km_vms_bridge import release_images, release_publish

    return release_images, release_publish


def fixture_data(images):
    return {"schema_version": 1, "source_repo": images.OFFICIAL_REPO, "source_commit": COMMIT,
            "version": VERSION, "tag": TAG, "platforms": {"linux/amd64": {
                role: {"manifest_digest": f"sha256:{i:064x}", "image_id": f"sha256:{i + 100:064x}"}
                for i, role in enumerate(images.ROLES, 1)}}}


def packed(images, record):
    data = json.dumps(record).encode()
    return data, images.checksum(data)


def _load(path):
    name = "test_release_images_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        del sys.modules[name]


@pytest.mark.parametrize("change", ["missing image", "wrong source", "wrong version", "url as digest", "unknown platform", "duplicate"])
def test_manifest_is_bound_to_source_platform_and_all_five_roles(modules, change):
    images, _ = modules
    doc = fixture_data(images)
    if change == "missing image":
        del doc["platforms"]["linux/amd64"]["api"]
    elif change == "wrong source":
        doc["source_commit"] = "d" * 40
    elif change == "wrong version":
        doc["version"] = "7.8.9"
    elif change == "url as digest":
        doc["platforms"]["linux/amd64"]["api"]["manifest_digest"] = "https://other.invalid/redirect"
    elif change == "unknown platform":
        doc["platforms"] = {"linux/386": doc["platforms"]["linux/amd64"]}
    data = json.dumps(doc)
    if change == "duplicate":
        data = data.replace('"version":', '"version": "9.9.9", "version":')
    binary = data.encode()
    with pytest.raises(images.ImageDeliveryError):
        images.parse_manifest(binary, commit=COMMIT, version=VERSION, expected_digest=images.checksum(binary))


def _source(root, images):
    (root / "release").mkdir()
    (root / "release/km-vms-release.json").write_text(json.dumps({"version": VERSION, "tag": TAG,
        "source_ref": TAG, "source_repo": images.OFFICIAL_REPO}), encoding="utf-8")
    (root / images.POLICY).write_bytes((ROOT / images.POLICY).read_bytes())


@pytest.mark.parametrize("failure", [None, "other_commit", "other_asset_digest", "missing_asset", "duplicate_pin", "draft", "bytes_tampered"])
def test_github_tag_release_and_binary_asset_must_all_agree(modules, tmp_path, failure):
    images, _ = modules
    _source(tmp_path, images)
    assert images.requires_prebuilt(tmp_path)
    data, digest = packed(images, fixture_data(images))
    annotation = f"Release.\n\n{images.PIN_LABEL} {digest}"
    asset = {"name": images.ASSET, "state": "uploaded", "digest": digest, "id": 42, "size": len(data)}
    records = {
        f"/git/ref/tags/{TAG}": {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": TAG_OBJECT}},
        f"/git/tags/{TAG_OBJECT}": {"sha": TAG_OBJECT, "object": {"type": "commit", "sha": COMMIT}, "tag": TAG, "message": annotation},
        f"/releases/tags/{TAG}": {"draft": False, "prerelease": False, "tag_name": TAG, "assets": [asset]},
    }
    if failure == "other_commit":
        records[f"/git/tags/{TAG_OBJECT}"]["object"]["sha"] = "d" * 40
    elif failure == "duplicate_pin":
        records[f"/git/tags/{TAG_OBJECT}"]["message"] = annotation + "\n" + annotation
    elif failure == "draft":
        records[f"/releases/tags/{TAG}"]["draft"] = True
    elif failure == "missing_asset":
        records[f"/releases/tags/{TAG}"]["assets"] = []
    elif failure == "other_asset_digest":
        asset["digest"] = "sha256:" + "1" * 64
    calls = []

    def read(url, **kwargs):
        calls.append(url)
        assert kwargs["token"] == "fixture-token"
        base = f"https://api.github.com/repos/{images.OFFICIAL_REPO}"
        assert url.startswith(base + "/")
        path = url[len(base):]
        if path == "/releases/assets/42":
            assert kwargs["accept"] == "application/octet-stream"
            return data.replace(b"sha256:", b"sha999:") if failure else data
        return json.dumps(records[path]).encode()

    if failure:
        with pytest.raises(images.ImageDeliveryError):
            images.read_published_manifest(tmp_path, commit=COMMIT, version=VERSION, token="fixture-token", read=read)
        assert len(calls) < 4 or failure == "bytes_tampered"
    else:
        manifest = images.read_published_manifest(tmp_path, commit=COMMIT, version=VERSION, token="fixture-token", read=read)
        assert manifest.digest == digest and manifest.platforms == fixture_data(images)["platforms"]
        assert len(calls) == 4


def test_redirects_only_to_authorized_https_hosts_and_never_forward_authorization(modules):
    from urllib.request import Request

    images, _ = modules
    handler = images._TrustedRedirects(("release-assets.githubusercontent.com",))
    req = Request("https://api.github.com/asset")
    req.add_unredirected_header("Authorization", "Bearer fixture-token")
    redirected = handler.redirect_request(req, None, 302, "", {}, "https://release-assets.githubusercontent.com/a")
    assert "Authorization" not in redirected.header_items()
    assert not redirected.get_header("Authorization")
    with pytest.raises(images.ImageDeliveryError):
        handler.redirect_request(req, None, 302, "", {}, "https://release-assets.githubusercontent.com.other.invalid/a")


@pytest.mark.parametrize("failure", [None, "wrong platform", "wrong revision", "wrong aliases", "pull failed", "bad base"])
def test_target_uses_digest_checks_all_images_before_aliasing_and_never_builds(modules, failure):
    images, _ = modules
    doc = fixture_data(images)
    data, digest = packed(images, doc)
    manifest = images.parse_manifest(data, commit=COMMIT, version=VERSION, expected_digest=digest)
    refs = {service: images.slot_image("test-custom", SLOT, role) for service, role in images.ALIASES.items() if service not in images.PROFILED_ALIASES}
    refs.update({service: f"{base}:pinned@sha256:{'c' * 64}" for service, base in images.BASES.items()})
    if failure == "wrong aliases":
        refs["api"] = "third-party:latest"
    if failure == "bad base":
        refs["postgres"] = "postgres:16-alpine"
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[1] == "info":
            return subprocess.CompletedProcess(args, 0, "linux/aarch64\n" if failure == "wrong platform" else "linux/x86_64\n")
        if args[1] == "pull" and failure == "pull failed":
            raise images.ImageDeliveryError(kwargs["error_code"], "synthetic download error")
        if args[-2] == "{{json .}}":
            role = next(name for name in images.ROLES if args[-1].startswith(images.image_repo(name) + "@"))
            image_id = manifest.platforms["linux/amd64"][role]["image_id"]
            labels = images.image_labels(role, "f" * 40 if role == images.ROLES[-1] and failure == "wrong revision" else COMMIT, VERSION)
            return subprocess.CompletedProcess(args, 0, json.dumps({"Id": image_id, "Os": "linux", "Architecture": "amd64", "Config": {"Labels": labels}}))
        missing_base = args[-1] == refs["redis"] and args[1:3] == ["image", "inspect"]
        return subprocess.CompletedProcess(args, 1 if missing_base else 0, "")

    if failure:
        with pytest.raises(images.ImageDeliveryError):
            images.prepare_images(manifest, project="test-custom", slot_id=SLOT, refs=refs, run=run)
        assert not any(args[1] == "tag" for args in calls)
    else:
        images.prepare_images(manifest, project="test-custom", slot_id=SLOT, refs=refs, run=run)
        pulls = [args[2:] for args in calls if args[1] == "pull"]
        assert pulls == [["--platform", "linux/amd64", refs["redis"]]] + [
            ["--platform", "linux/amd64", f"{images.image_repo(role)}@{manifest.platforms['linux/amd64'][role]['manifest_digest']}"]
            for role in images.ROLES]
        assert [c[1] for c in calls[-5:]] == ["tag"] * 5
        evidence = {"services": {name: {"image_id": manifest.platforms["linux/amd64"][role]["image_id"]}
                                 for name, role in images.ALIASES.items()}}
        images.verify_cached_evidence(manifest, evidence, run)
        evidence["services"]["api"]["image_id"] = "sha256:" + "e" * 64
        with pytest.raises(images.ImageDeliveryError):
            images.verify_cached_evidence(manifest, evidence, run)
    assert all("build" not in args for args in calls)


def test_bridge_keeps_historical_releases_but_never_falls_back_for_marked_targets(monkeypatch, tmp_path):
    bridge = _load("scripts/km-vms-update-helper-bridge.py")
    assert bridge._target_image_manifest(tmp_path, COMMIT, VERSION, "") is None
    _source(tmp_path, bridge.release_images)

    def unavailable(*_, **_kw):
        raise bridge.release_images.ImageDeliveryError("slot_release_images_unavailable", "fixture not published")

    monkeypatch.setattr(bridge.release_images, "read_published_manifest", unavailable)
    with pytest.raises(bridge.BridgeError) as error:
        bridge._target_image_manifest(tmp_path, COMMIT, VERSION, "")
    assert error.value.code == "slot_release_images_unavailable"


@pytest.mark.parametrize("scenario", ["new", "retry", "already published", "altered upload", "missing from draft"])
def test_release_must_attach_and_recheck_asset_before_making_draft_public(modules, scenario):
    images, publisher = modules
    data, digest = packed(images, fixture_data(images))
    manifest = images.parse_manifest(data, commit=COMMIT, version=VERSION, expected_digest=digest)
    asset = {"name": images.ASSET, "state": "uploaded", "digest": digest, "id": 42, "size": len(data)}
    release = {"id": 100, "tag_name": TAG, "prerelease": False, "draft": True, "assets": []}
    calls = []

    def api(path, *, method="GET", payload=None, upload=None):
        calls.append((method, path))
        if path.endswith(f"/tags/{TAG}"):
            if scenario == "already published":
                return 200, {**release, "draft": False, "assets": [asset]}
            return 404, None
        if path.startswith("/releases?"):
            return 200, [{**release, "assets": [asset]}] if scenario == "retry" else []
        if path == "/releases" and method == "POST":
            assert payload["draft"] is True
            return 201, release
        if path.endswith(f"/assets?name={images.ASSET}"):
            assert upload == data
            return 201, {**asset, "digest": "sha256:" + "e" * 64} if scenario == "altered upload" else asset
        if path == "/releases/100" and method == "GET":
            return 200, {**release, "assets": [] if scenario == "missing from draft" else [asset]}
        if path == "/releases/100" and method == "PATCH":
            assert payload == {"draft": False}
            return 200, {**release, "draft": False, "assets": [asset]}
        raise AssertionError(path)

    existing = publisher.find_release(api, TAG)
    if scenario in {"altered upload", "missing from draft"}:
        with pytest.raises(images.ImageDeliveryError):
            publisher.publish_prebuilt(api, existing, {"tag_name": TAG}, manifest, data)
        assert not any(method == "PATCH" for method, _ in calls)
    else:
        assert publisher.publish_prebuilt(api, existing, {"tag_name": TAG}, manifest, data) is (scenario != "already published")
        if scenario == "new":
            assert calls[-4:] == [("POST", "/releases"), ("POST", "/releases/100/assets?name=" + images.ASSET),
                                 ("GET", "/releases/100"), ("PATCH", "/releases/100")]
        elif scenario == "retry":
            assert not any(method == "POST" for method, _ in calls)


def test_preparer_never_publishes_in_build_only_mode_and_labels_the_exact_commit(modules, tmp_path):
    images, _ = modules
    producer = _load("scripts/km-vms-prepare-release-images.py")
    calls = []

    def run(*args, capture=False):
        calls.append(args)
        if args[1:3] == ("image", "inspect"):
            role = args[-1].split(":")[0].removeprefix("km-vms-release-build-")
            return json.dumps({"Id": "sha256:" + "9" * 64, "Os": "linux", "Architecture": "amd64",
                               "Config": {"Labels": images.image_labels(role, COMMIT, VERSION)}})
        return ""

    assert producer.build_release(tmp_path, commit=COMMIT, version=VERSION, platform="linux/amd64", publish=False, run=run) == {}
    builds = [args for args in calls if args[1] == "build"]
    assert [Path(args[-1]).relative_to(tmp_path).as_posix() for args in builds] == list(images.CONTEXTS.values())
    assert all("org.opencontainers.image.revision=" + COMMIT in args for args in builds)
    assert not any(args[1] in {"push", "tag"} for args in calls)
    assert producer.push_digest("layers\ntag: digest: sha256:" + "9" * 64 + " size: 123\n", "registry/image:tag") == "sha256:" + "9" * 64
    with pytest.raises(ValueError):
        producer.push_digest("wrong-tag: digest: sha256:" + "9" * 64 + " size: 123\n", "registry/image:tag")


@pytest.mark.parametrize(
    "first_error, resolves, retries, expected_error",
    [
        ("unknown blob", True, 1, None),
        ("unknown blob", False, 2, "unknown blob"),
        ("503 Service Unavailable", True, 1, None),
        ("denied: unknown blob", False, 0, "registry access denied"),
        ("no such image", False, 0, "non-retryable"),
    ],
)
def test_registry_push_retries_only_temporary_errors_for_the_same_image(
    modules, first_error, resolves, retries, expected_error
):
    producer = _load("scripts/km-vms-prepare-release-images.py")
    calls, pauses = [], []

    def run(*args, capture=False):
        calls.append(args)
        assert capture
        if len(calls) == 1 or not resolves:
            raise subprocess.CalledProcessError(1, args, output="", stderr=first_error)
        return "ref: digest: sha256:" + "b" * 64 + " size: 345\n"

    kwargs = {"platform": "linux/arm64", "ref": "ghcr.io/example/recorder:ref", "run": run, "pause": pauses.append}
    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            producer.push_platform(**kwargs)
    else:
        assert producer.push_platform(**kwargs) == "sha256:" + "b" * 64
    assert len(calls) == retries + 1
    assert set(calls) == {("docker", "image", "push", "--platform", "linux/arm64", "ghcr.io/example/recorder:ref")}
    assert pauses == list(producer._PUSH_DELAYS[:retries])


def test_update_discovery_ignores_tags_drafts_and_prereleases(monkeypatch):
    from app.services import update_check

    def read(url, **_):
        assert urlsplit(url).path == "/repos/kmishnev87/framebastion-km-vms/releases"
        def record(tag, **flags):
            return {"tag_name": tag, "published_at": "2026-11-20T06:00:00Z", "prerelease": False, "draft": False, **flags}
        return [record("v2.5.0", draft=True), record("v2.0.0", prerelease=True),
                {"ref": "refs/tags/v100.0.0"}, record("v1.0.9"), record("v1.0.14")]

    monkeypatch.setattr(update_check, "_read_public_json_url", read)
    assert update_check._discover_latest_public_release_tag("kmishnev87/framebastion-km-vms") == "v1.0.14"
