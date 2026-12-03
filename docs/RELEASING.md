# Publishing a KM VMS release

This is the maintainer workflow, not an installation/update instruction for users. Normal installation and updates are described in [INSTALL.md](INSTALL.md).

1. Validate the complete product on the development NAS. Keep credentials, local infrastructure, reports, databases and video outside the product commit.
2. Run `sh scripts/km-vms-release-cycle.sh --prepare-version X.Y.Z --allow-dirty`. Fill the new title, summary and changelog, including complete `en`, `ru` and `zh-CN` maps in `release/km-vms-release.json`.
3. Run `sh scripts/km-vms-release-cycle.sh --check --allow-dirty` and the checks relevant to the changes. After authorization, commit the validated product and push `main`. For a commit declaring `release/km-vms-image-delivery.json`, follow [Preparing and binding ready images](#preparing-and-binding-ready-images) before creating the tag. Never rewrite an already published version tag.
4. Use `scripts/km-vms-publish-github-release.sh` after commit/tag/push to create the actual GitHub Release card. A Git tag alone is not a complete GitHub Release. For a release with ready images the publisher checks the manifest and anonymous registry access, creates or resumes a draft, attaches the manifest, verifies the uploaded asset, and only then publishes the draft.

The standard release check rejects `requires_backup`, `requires_manual_action` and `requires_migration` when any is true: these flags block installation from both web and Android. They describe steps outside the updater, not its own safeguards. Keep managed schema checks, backup and rollback enabled where required by the update path. Use `--allow-out-of-band-update` only for an explicitly planned release with documented manual steps.

The ready-image workflow must pass `scripts/km-vms-check-release-upgrade.py` before the amd64 images can be uploaded. It starts a disposable, offline PostgreSQL; seeds it using the actual source from the immediate previous tag and the nearest earlier schema family; then runs the candidate's normal admission, automatic backup and migration pipeline. The same test starts the previous runtime against the migrated database and checks a write, and verifies a fresh candidate database. A missing tag, changed shape, blocked update, or failed rollback stops release preparation. This is a database/runtime gate; still check the real installer and slot activation for changes to those layers.

```sh
KM_VMS_GITHUB_RELEASE_TOKEN_FILE=/private/path/to/release-token \
  sh scripts/km-vms-publish-github-release.sh --publish --tag vX.Y.Z --images-manifest /private/path/km-vms-images.json
```

Omit `--images-manifest` only when publishing a historical release without the image delivery policy. `--check` is read-only and accepts the same tag and manifest options.

The token is a maintainer-only secret with the necessary repository contents permission. It is not needed by users installing/updating from the public repository. Never put its value in Git, release notes, logs, screenshots or diagnostic reports.

When `--tag` is used, it must match the current release descriptor. The descriptor must agree on version, tag, repository and source reference. If `commit_sha` is present, it must match the resolved tag commit. The publisher validates this evidence and does not mutate product files after publication.

Finally verify the published Release, tag/commit and installed application identity, and complete the installation's supported release closeout. Use the existing deployment owner and preserve application state and every archive mount; changing identity text is not a substitute for deploying the matching application images.

## Android APK and third-party materials

Before publishing a signed APK, verify the published package identity and
certificate against the previous official APK; test an in-place update using
the higher version code. Keep the Android signing key private. A locally
relinked build uses a different application ID and is never a release asset.

Check that the final APK includes the UnifiedPush notice, license texts and
corresponding distributor source archive under
`assets/third-party/unifiedpush/`. Publish a clear UnifiedPush notice with the
APK and provide access to the matching KM VMS source and scripts from the
same release. [Android third-party materials](../apps/android/THIRD_PARTY.md)
describes how to build against a locally modified copy of the library.
The separate APK and NAS third-party inventories must also be ready before
publication.

For an Android-only release, leave the NAS version and existing releases
unchanged. Use a new `android-vX.Y.Z` tag and publish it as a stable GitHub
release without setting it as the latest repository release. Verify the
public APK and its companion materials before advancing
`apps/android/release.json` on `main`. Keep the source web snapshot aligned;
it will ship with the next NAS release. The in-app Android updater reads
the live metadata on `main` and accepts only its named APK.

## Preparing and binding ready images

1. In the official repository dispatch **Prepare KM VMS release images** at the accepted tip of `main` with its full commit SHA and `publish_images=true`. The manually authorized [workflow](../.github/workflows/release-images.yml) uses only that commit's build contexts and prepares separate Linux `amd64` and `arm64` image sets for API, Recorder, web, update helper and update control. Schema, discovery, restore and auxiliary update services share those images. For a non-publishing rehearsal on a Linux release host with Python 3.12+, use `python3 scripts/km-vms-prepare-release-images.py --commit FULL_SHA --build-only`.
2. Download `km-vms-images.json` from the successful workflow run for that exact commit. Keep the bytes unchanged. On first use make all five GHCR packages readable by unauthenticated users and enable workflow access to them. The release script verifies package availability without your credentials; the NAS never needs a GHCR token. Keep the published digests available, even when a new version is built.
3. Create and push an annotated tag only after the artifact exists. Include one line in its message, `KMVMS-Images-SHA256: sha256:<sha256-of-the-artifact>`, and point it directly at the same source commit. `sh scripts/km-vms-release-cycle.sh --print-github-release-commands --version X.Y.Z` prints the ordered commands without running them.
4. Pass the manifest to the publication helper. If it refuses verification or attachment, leave the release as a draft, fix the cause, and retry with the same file. Never overwrite a published asset, change the tag, or publish Docker references by a movable tag. Normal update discovery lists published releases, not unpublished tags. When ready images become publicly available for the first time, test a fresh install and an upgrade from the last released version on a separate NAS test instance with no PyPI access, and check rollback with the public image registry disconnected.

One GitHub release can carry both platform entries in its manifest. Intel and AMD x86-64 use the same `linux/amd64` entry. `linux/arm64` uses a second set of the same five roles from the same commit; the dispatch workflow merges the two platform results into one manifest. Pin one completed manifest containing the entries actually published, not a reference to a trial image.

For each final image digest, inventory what the image actually contains and match its package versions, notices and required corresponding sources to the third-party companions. Bind the Android materials separately to the signed APK hash. Test the companion downloads without signing in. See [Third-party notices and corresponding source](../THIRD_PARTY_NOTICES.md).

References: [GitHub Container Registry and digest pulls](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry), [GitHub Release assets API](https://docs.github.com/en/rest/releases/assets).
