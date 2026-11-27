# UnifiedPush components in the Android APK

The official APK uses the unmodified Embedded FCM Distributor 3.1.0 AAR and
the separate UnifiedPush Android connector 3.3.5. Both are unchanged at runtime.
The [distributor source tag](https://codeberg.org/UnifiedPush/android-embedded_fcm_distributor/src/tag/3.1.0)
contains LGPL 2.1 even though the Maven POM labels it Apache 2.0. The separate
[connector source tag](https://codeberg.org/UnifiedPush/android-connector/src/tag/3.3.5)
uses Apache 2.0.

Each APK includes `assets/third-party/unifiedpush/NOTICE.txt`, the unmodified
license texts, and a source-only `.tgz` archive for the distributor. An APK is a ZIP:
these files can be read or extracted with an ordinary archive manager. The
archive contains the distributor source, manifest, build configuration and
upstream notices; it excludes upstream CI files and the Gradle wrapper binary.
All 13 Kotlin files match the published 3.1.0 Maven source JAR byte for byte.
The stock Gradle build verifies the AAR, source bundle and license hashes.

For publication, provide access to the matching KM VMS source tree and its
build scripts alongside the APK; the small archive alone is not a replacement
for those materials. The application's own license does not remove the
rights granted by the LGPL or Apache license. This notice covers UnifiedPush;
the general third-party inventory is separate.

## Rebuild with your own changes

1. Take the matching KM VMS source tree. Use JDK 17, the Gradle 8.13 wrapper,
   Android SDK Platform 36 and build-tools 36.0.0.
2. Extract the source archive from the APK (or from
   `app/src/main/assets/third-party/unifiedpush/`) to a directory outside
   the project. Its root contains `embedded_fcm_distributor/src/main`.
   Edit the source in that copy. The provided adapter uses the app's
   toolchain and the original library manifest and consumer rules.
3. Run from `apps/android`, supplying the extracted root (Linux/macOS example):

   ```sh
   ./gradlew -Pkmvms.embeddedPushSource=/absolute/path/to/extracted/source :app:assembleDebug
   ```

   On Windows:

   ```powershell
   .\gradlew.bat "-Pkmvms.embeddedPushSource=C:\path\to\extracted\source" :app:assembleDebug
   ```

4. Install `app/build/outputs/apk/debug/app-debug.apk`. This variant uses the
   local debug signing certificate and the separate application ID
   `ru.kmvms.mobile.debug`. It can coexist with `ru.kmvms.mobile`; it does not
   replace it or share its private data. Add a NAS profile and authorize the
   desired push provider normally. Access to the official key is not required.
   Android does not accept an in-place update under a different certificate.

The override disables the official release variant. Leave the property unset
for a normal build. The APK notice/archive identify the original shipped code;
retain your own changes separately for any distribution allowed by the
respective licenses. Do not distribute a local build as an official update.
