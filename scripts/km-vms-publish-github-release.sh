#!/usr/bin/env sh
set -eu

usage() {
  cat <<'EOF'
KM VMS GitHub Release publication helper

Usage:
  sh scripts/km-vms-publish-github-release.sh --check [--tag vX.Y.Z] [--images-manifest PATH]
  sh scripts/km-vms-publish-github-release.sh --publish [--tag vX.Y.Z] [--images-manifest PATH]
  sh scripts/km-vms-publish-github-release.sh --help

Token sources for --publish:
  KM_VMS_GITHUB_RELEASE_TOKEN_FILE
  KM_VMS_GITHUB_RELEASE_TOKEN

This helper validates release descriptor, tag and commit evidence. It does not
create commits or tags, and it never prints token values.
The manifest is required when the tagged source declares ready Docker images.
EOF
}

MODE=""
TAG_OVERRIDE=""
IMAGES_MANIFEST=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --check)
      [ -z "$MODE" ] || { printf '%s\n' "Only one mode can be selected" >&2; exit 2; }
      MODE="check"; shift ;;
    --publish)
      [ -z "$MODE" ] || { printf '%s\n' "Only one mode can be selected" >&2; exit 2; }
      MODE="publish"; shift ;;
    --tag)
      [ "$#" -ge 2 ] || { printf '%s\n' "--tag requires a value" >&2; exit 2; }
      TAG_OVERRIDE="$2"; shift 2 ;;
    --images-manifest)
      [ "$#" -ge 2 ] && [ -n "$2" ] || { printf '%s\n' "--images-manifest requires a path" >&2; exit 2; }
      IMAGES_MANIFEST="$2"; shift 2 ;;
    --help|-h)
      usage; exit 0 ;;
    *)
      printf 'Unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2 ;;
  esac
done

[ -n "$MODE" ] || { usage >&2; exit 2; }

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
python3 - "$MODE" "$TAG_OVERRIDE" "$SCRIPT_DIR" "$IMAGES_MANIFEST" <<'PY'
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

mode = sys.argv[1]
tag_override = sys.argv[2]
root = Path.cwd()
sys.path.insert(0, sys.argv[3])
from km_vms_bridge import release_images, release_publish

manifest_path = sys.argv[4]

SAFE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def warn(message: str) -> None:
    print(f"WARN: {message}")


def info(message: str) -> None:
    print(f"INFO: {message}")


def run_git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def git_out(*args: str) -> str:
    try:
        return run_git(*args).stdout.strip()
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.strip() or exc.stdout.strip() or "git command failed"
        fail(message)


def load_descriptor() -> dict:
    path = root / "release/km-vms-release.json"
    if not path.is_file():
        fail("release descriptor is missing: release/km-vms-release.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        fail("release descriptor is not valid JSON")


def resolve_repo() -> str:
    env_repo = os.environ.get("KM_VMS_GITHUB_REPO", "").strip()
    if env_repo:
        if not SAFE_REPO_RE.fullmatch(env_repo):
            fail("KM_VMS_GITHUB_REPO must be OWNER/REPO")
        return env_repo

    remote = git_out("remote", "get-url", "origin")
    patterns = [
        r"^git@github\.com:([^/]+)/(.+?)(?:\.git)?$",
        r"^git@github\.com-[^:]+:([^/]+)/(.+?)(?:\.git)?$",
        r"^https://github\.com/([^/]+)/(.+?)(?:\.git)?$",
        r"^ssh://git@github\.com/([^/]+)/(.+?)(?:\.git)?$",
    ]
    for pattern in patterns:
        match = re.match(pattern, remote)
        if match:
            repo = f"{match.group(1)}/{match.group(2)}"
            if SAFE_REPO_RE.fullmatch(repo):
                return repo
    fail("cannot determine GitHub repo from KM_VMS_GITHUB_REPO or origin remote")


def token_from_env() -> str | None:
    token_file = os.environ.get("KM_VMS_GITHUB_RELEASE_TOKEN_FILE", "").strip()
    if token_file:
        path = Path(token_file)
        if not path.is_file():
            fail("GitHub release token file is not readable")
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            fail("GitHub release token file is empty")
        return token
    token = os.environ.get("KM_VMS_GITHUB_RELEASE_TOKEN", "").strip()
    return token or None


def api_request(repo: str, path: str, token: str, method: str = "GET", payload: dict | None = None,
                upload: bytes | None = None) -> tuple[int, object]:
    body = None
    host = "api.github.com"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "km-vms-release-helper",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif upload is not None:
        if method != "POST" or not re.fullmatch(r"/releases/[1-9][0-9]*/assets\?name=km-vms-images\.json", path):
            fail("invalid release image asset upload path")
        host = "uploads.github.com"
        body = upload
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"https://{host}/repos/{repo}{path}",
        data=body,
        headers=headers,
        method=method,
    )
    request.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            content = response.read().decode("utf-8")
            return response.status, json.loads(content) if content else None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return 404, None
        if exc.code in {401, 403, 500, 502, 503, 504}:
            fail(f"GitHub API returned HTTP {exc.code}")
        fail(f"GitHub API returned HTTP {exc.code}")
    except urllib.error.URLError:
        fail("GitHub API request failed")


def tag_commit(tag: str) -> tuple[str, str]:
    ref = f"refs/tags/{tag}"
    object_type = run_git("cat-file", "-t", ref, check=False)
    if object_type.returncode != 0:
        fail(f"local tag is missing or invalid: {tag}")
    if object_type.stdout.strip() != "tag":
        fail(f"local release tag must be annotated: {tag}")
    tag_object = git_out("rev-parse", "--verify", ref)
    commit = git_out("rev-parse", "--verify", f"{ref}^{{commit}}")
    if not SHA_RE.fullmatch(tag_object):
        fail("local tag object evidence is invalid")
    if not SHA_RE.fullmatch(commit):
        fail("local tag commit evidence is invalid")
    return tag_object.lower(), commit.lower()


def remote_tag_commit(tag: str) -> tuple[str, str]:
    direct_ref = f"refs/tags/{tag}"
    dereferenced_ref = f"{direct_ref}^{{}}"
    output = git_out(
        "ls-remote",
        "--tags",
        "origin",
        direct_ref,
        dereferenced_ref,
    )
    evidence: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[1] not in {direct_ref, dereferenced_ref}:
            fail("remote tag evidence is malformed")
        if parts[1] in evidence:
            fail("remote tag evidence contains duplicate refs")
        evidence[parts[1]] = parts[0]
    if direct_ref not in evidence:
        fail(f"remote tag is missing: {tag}")
    if dereferenced_ref not in evidence:
        fail(f"remote release tag must be annotated: {tag}")
    tag_object = evidence[direct_ref]
    commit = evidence[dereferenced_ref]
    if not SHA_RE.fullmatch(tag_object):
        fail("remote tag object evidence is invalid")
    if not SHA_RE.fullmatch(commit):
        fail("remote tag commit evidence is invalid")
    return tag_object.lower(), commit.lower()


def origin_main_contains(commit: str) -> bool:
    result = run_git("merge-base", "--is-ancestor", commit, "origin/main", check=False)
    return result.returncode == 0


def validate_descriptor(descriptor: dict, tag: str) -> tuple[str | None, str]:
    version = descriptor.get("version")
    descriptor_tag = descriptor.get("tag") or descriptor.get("source_ref")
    source_repo = descriptor.get("source_repo")
    if not isinstance(version, str) or not SAFE_TAG_RE.fullmatch(f"v{version}"):
        fail("release descriptor version is invalid")
    if descriptor_tag != f"v{version}" or descriptor.get("source_ref") != f"v{version}":
        fail("release descriptor tag/source_ref must match version")
    if tag != descriptor_tag:
        fail("requested tag must match current release descriptor tag/source_ref")
    if not isinstance(source_repo, str) or not SAFE_REPO_RE.fullmatch(source_repo):
        fail("release descriptor source_repo must be OWNER/REPO")
    info(f"descriptor version {version} matches {tag}")
    commit = descriptor.get("commit_sha")
    if commit is not None and not (isinstance(commit, str) and SHA_RE.fullmatch(commit)):
        fail("release descriptor commit_sha must be null or a full SHA")
    return commit, source_repo


def validate_release_object(
    repo: str,
    tag: str,
    token: str,
    expected_tag_object: str,
    expected_commit: str,
) -> bool:
    api_request(repo, "", token)
    status, release = api_request(repo, f"/releases/tags/{tag}", token)
    if status == 404:
        return False
    if not release or release.get("tag_name") != tag:
        fail("GitHub Release object tag_name does not match expected tag")
    remote_tag_object, remote_commit = remote_tag_commit(tag)
    if remote_tag_object != expected_tag_object:
        fail("GitHub Release tag object evidence does not match expected tag object")
    if remote_commit != expected_commit:
        fail("GitHub Release tag commit evidence does not match expected commit")
    info(f"existing GitHub Release validated for {tag}")
    return True


def release_payload(tag: str, descriptor: dict, expected_commit: str) -> dict:
    title = descriptor.get("title") or f"KM VMS {tag}"
    summary = descriptor.get("summary") or f"KM VMS {tag}"
    body_lines = [str(summary), "", f"Commit evidence: {expected_commit}"]
    changelog = descriptor.get("changelog")
    if isinstance(changelog, list) and changelog:
        body_lines.extend(["", "Changes:"])
        body_lines.extend(f"- {item}" for item in changelog if isinstance(item, str))
    return {
        "tag_name": tag,
        "name": title,
        "body": "\n".join(body_lines),
        "draft": False,
        "prerelease": False,
    }


def create_release(repo: str, tag: str, token: str, descriptor: dict, expected_commit: str) -> None:
    api_request(repo, "/releases", token, method="POST", payload=release_payload(tag, descriptor, expected_commit))
    info(f"GitHub Release published for {tag}")


def image_evidence(commit: str, tag_object: str, descriptor: dict, tag: str):
    policy = release_images.POLICY
    entry = git_out("ls-tree", commit, "--", policy)
    if not entry:
        if manifest_path:
            fail("the tagged release has no image delivery policy")
        return None
    if not re.fullmatch(rf"100644 blob [0-9a-f]{{40}}\t{re.escape(policy)}", entry):
        fail("the tagged image delivery policy is not a regular file")
    release_images.validate_policy(git_out("show", f"{commit}:{policy}").encode("utf-8"))
    committed_descriptor = release_images.decode(git_out("show", f"{commit}:release/km-vms-release.json").encode("utf-8"))
    if descriptor != committed_descriptor or descriptor.get("source_repo") != release_images.OFFICIAL_REPO:
        fail("release descriptor must match the tagged official source")
    raw = git_out("cat-file", "tag", tag_object)
    header, sep, message = raw.partition("\n\n")
    if not sep or header.splitlines()[:3] != [f"object {commit}", "type commit", f"tag {tag}"]:
        fail("release tag must identify this exact release commit directly")
    pinned = release_images.annotation_digest(message)
    path = Path(manifest_path)
    if not manifest_path or path.name != release_images.ASSET or path.is_symlink() or not path.is_file():
        fail(f"--images-manifest must identify the {release_images.ASSET} artifact from the release image workflow")
    with path.open("rb") as stream:
        data = stream.read(release_images.MAX_MANIFEST + 1)
    manifest = release_images.parse_manifest(data, commit=commit, version=descriptor["version"], expected_digest=pinned)
    release_images.verify_anonymous_registry(manifest)
    info(f"pinned Docker images verified for {tag}")
    return manifest, data


def main() -> None:
    descriptor = load_descriptor()
    descriptor_tag = descriptor.get("tag") or descriptor.get("source_ref")
    tag = tag_override or descriptor_tag
    if not isinstance(tag, str) or not SAFE_TAG_RE.fullmatch(tag):
        fail("tag must match vX.Y.Z")

    descriptor_commit, descriptor_repo = validate_descriptor(descriptor, tag)
    repo = resolve_repo()
    if repo.casefold() != descriptor_repo.casefold():
        fail(
            "resolved GitHub repository does not match "
            "release descriptor source_repo"
        )
    info(f"resolved repository matches descriptor source_repo: {descriptor_repo}")
    local_tag_object, local_commit = tag_commit(tag)
    remote_tag_object, remote_commit = remote_tag_commit(tag)
    if local_tag_object != remote_tag_object:
        fail("local and remote annotated tag object evidence do not match")
    if local_commit != remote_commit:
        fail("local and remote tag commit evidence do not match")
    expected_commit = descriptor_commit or remote_commit
    if descriptor_commit and descriptor_commit != remote_commit:
        fail("descriptor commit_sha does not match tag commit evidence")
    if descriptor_commit is None:
        info("descriptor commit_sha is null; trusted commit evidence is resolved from the immutable semver tag")

    token = token_from_env()
    if mode == "publish" and not token:
        fail("GitHub release token is required for --publish")
    prepared = image_evidence(expected_commit, local_tag_object, descriptor, tag)
    if prepared is not None:
        manifest, data = prepared
        if not token:
            print(f"PASS: local/public release checks complete for {repo} {tag} {expected_commit}")
            return

        def api(path, **kwargs):
            if kwargs.get("method") == "PATCH" and remote_tag_commit(tag) != (local_tag_object, expected_commit):
                fail("the remote tag changed before draft publication")
            return api_request(repo, path, token, **kwargs)

        release = release_publish.find_release(api, tag)
        if mode == "check":
            if release is not None and not release["draft"]:
                release_publish.require_uploaded(release, manifest, data)
            info(f"release images and tag validated for {tag}")
        else:
            if not origin_main_contains(expected_commit):
                fail("tag commit is not reachable from origin/main")
            if not tag_override and git_out("rev-parse", "HEAD") != expected_commit:
                fail("current HEAD does not match release tag commit")
            if release_publish.publish_prebuilt(api, release, release_payload(tag, descriptor, expected_commit), manifest, data):
                info(f"GitHub Release published for {tag}")
            else:
                info(f"GitHub Release already exists and is valid for {tag}")
        print(f"PASS: {mode} validation complete for {repo} {tag} {expected_commit}")
        return

    if mode == "publish":
        if not origin_main_contains(expected_commit):
            fail("tag commit is not reachable from origin/main")
        if not tag_override:
            head = git_out("rev-parse", "HEAD")
            if head != expected_commit:
                fail("current HEAD does not match release tag commit")
        exists = validate_release_object(
            repo,
            tag,
            token,
            local_tag_object,
            expected_commit,
        )
        if exists:
            info(f"GitHub Release already exists and is valid for {tag}")
        else:
            create_release(repo, tag, token, descriptor, expected_commit)
        print(f"PASS: publish validation complete for {repo} {tag} {expected_commit}")
        return

    if token:
        exists = validate_release_object(
            repo,
            tag,
            token,
            local_tag_object,
            expected_commit,
        )
        if exists:
            print(f"PASS: check complete for {repo} {tag} {expected_commit}")
        else:
            warn(f"GitHub Release is not published yet for {tag}")
            print(f"PASS: release is ready to publish for {repo} {tag} {expected_commit}")
    else:
        warn("authenticated GitHub Release validation skipped because token is not configured")
        print(f"PASS: local/public release checks complete for {repo} {tag} {expected_commit}")


try:
    main()
except (release_images.ImageDeliveryError, OSError, ValueError) as exc:
    fail(str(exc))
PY
