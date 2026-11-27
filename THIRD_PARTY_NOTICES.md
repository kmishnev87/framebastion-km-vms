# Third-party notices and corresponding source

The [Own Use License](LICENSE) applies to the materials KM VMS is entitled to
license. Third-party code, libraries, tools, model files and other materials
remain subject to their own terms. Preserve their original license, copyright and
attribution notices. A dependency name in a lock file, or a notice in this
document, is not itself a copy of the dependency or its license.

## Materials by artifact

| Delivery | Component | Where to find the original terms and source information |
| --- | --- | --- |
| Android APK | UnifiedPush connector and Embedded FCM Distributor | [Exact versions, notices, archive and user rebuild instructions](apps/android/THIRD_PARTY.md). The built-in distributor source is not a substitute for providing the matching app build scripts and code. |
| Android APK and source tree | Android libraries and Gradle Wrapper | Keep the original notices for the resolved APK libraries. The source tree includes [Gradle's license](apps/android/gradle/wrapper/LICENSE-GRADLE.txt) and [notices](apps/android/gradle/wrapper/NOTICE-GRADLE.txt) for the checked wrapper. Bind the final companion notices to the exact signed APK hash. |
| Recorder image | PyAV with its own FFmpeg libraries | [Exact source pins, build recipe and loader check](apps/recorder/pyav-lgpl/README.md). Original copies and the build script are installed in `/usr/share/kmvms/pyav-lgpl`; the shared libraries are under `/opt/kmvms-pyav/lib`. |
| Recorder image | Debian FFmpeg command-line package | Use the Debian source package matching the installed `dpkg-query` source version, with its upstream archive, patches, packaging and license files. Include the linked third-party libraries that also require corresponding source. |
| API image | Jellyfin FFmpeg command-line package | Use the installed source revision from [Jellyfin's FFmpeg repository](https://github.com/jellyfin/jellyfin-ffmpeg). Keep the complete build recipe, patches, libraries and notices for the actual package. Its FDK AAC component is separate and must not be replaced in the source inventory by the unstripped upstream FDK AAC. |
| Recorder image | YOLOX-Tiny ONNX, ONNX Runtime, OpenVINO, Intel user-space packages | [Detector provenance and runtime separation](apps/recorder/ai-model/NOTICE.md). Engine licenses do not cover the model file. Keep the notices for the actual wheels and Intel packages. |
| API and Recorder images | PostgreSQL Python client and other Python dependencies | Preserve installed wheel notices and records for bundled native libraries. For LGPL or MPL components, record the corresponding source and applicable replacement or modification route, as appropriate to the package. |
| Web image and assets served to browsers | npm modules and Sharp/libvips | Preserve the original notices for installed modules and delivered bundles. The Sharp native package has separate library notices and matching source requirements. |
| All NAS images | Debian/Alpine packages, base runtimes, Docker CLI and plugins | Inventory the contents of the actual image per platform, including base layers. Retain original texts and exact source or build inputs when their terms require it. |
| Compose dependencies | PostgreSQL, Redis and Nginx | Upstream images referenced separately by their original names; not mirrored as KM VMS images. Recheck the terms if the distribution model changes. |

The Debian FFmpeg and Jellyfin FFmpeg executables are separate command-line
programs. Their terms still govern those executables and their bundled
libraries when they are conveyed in an image. They are not the private
FFmpeg shared libraries used by PyAV.

## Release acceptance

For each image, keep the platform, digest, observed package versions, original
notices and required corresponding source together. The source of a newer or
different package does not cover the reviewed binary. For each APK, identify
the signed artifact, the exact app source and build instructions, and the
validated original third-party materials. Preserve separate terms for vendor
assets and fixtures in the source repository.

Before publication, verify the notices and required source downloads without
an account. Source materials must stay available for the same covered artifacts
as required by their licenses. The exact YOLOX-Tiny ONNX artifact and its
upstream provenance are recorded separately from the YOLOX source license.
An engineering inventory of an earlier image does not describe a new release
or another architecture.
