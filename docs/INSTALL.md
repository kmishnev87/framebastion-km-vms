# Installing KM VMS

This guide covers a new KM VMS installation on a NAS or Linux server, first-run browser setup, and the normal update path. It describes the current user workflow, not historical development stages.

KM VMS is a Docker-based VMS/NVR for RTSP and ONVIF cameras. The web interface supports **English, Simplified Chinese (简体中文), and Russian (Русский)**.

## Before you start

Prepare the following on the NAS/server:

- Docker Engine **25.0 or later** and Docker Compose **2.20.2 or later**, or an implementation compatible with `healthcheck.start_interval`.
- Python 3, `curl`, a POSIX `sh`, archive utilities, and a working `getfacl` for filesystem permission inspection.
- A user with permission to run Docker and write to the intended application directory.
- Sufficient persistent storage for Docker images, application data, and your planned video archive.
- Network access to GitHub and the Docker registries. Releases that ship ready images use GitHub Container Registry (`ghcr.io`) and Docker Hub; they do not contact PyPI from the NAS. Older source-build releases also require access to their build dependency registries.
- An available HTTP port; the default is **8088**.

Docker and host packages are not installed automatically. Host Node.js, npm, and Git are not required for the normal public GitHub installation.

Tested on Intel platforms, Intel integrated graphics, and ARM64 in an emulator. Intel and AMD x86-64 hosts use the same `linux/amd64` build. ARM64 uses a separate `linux/arm64` build. A NAS brand name alone does not establish compatibility. Hardware acceleration is optional and depends on the hardware, drivers, and video format.

A GPU and `/dev/dri` are **not required**. The shared installer/update/restart launcher adds DRM device passthrough only when it is available on the Docker host; otherwise KM VMS uses software video processing. Helpers check the Docker host rather than mistaking their own private `/dev` for it. No periodic GPU probe runs in the background. To explicitly install in CPU-only mode, prefix the install command with `LIVE_HWACCEL_MODE=off`; this setting is retained in the installation's private `.env`.

## 1. Install a published release

The following commands select **[1.0.27](https://github.com/kmishnev87/framebastion-km-vms/releases/tag/v1.0.27)** explicitly. Run them in a writable directory in the NAS/server terminal or over SSH:

```sh
curl -fsSL https://raw.githubusercontent.com/kmishnev87/framebastion-km-vms/v1.0.27/scripts/install.sh -o km-vms-install.sh
sh km-vms-install.sh --branch v1.0.27
```

The first command downloads the installer. You can inspect it before running the second command.

The interactive default is `$HOME/km-vms` for application files/data and port `8088` for the web interface. Confirm the directory-creation prompt when it matches your intended location.

To choose your NAS's persistent application directory, replace `/path/to/km-vms` below with your own unused directory:

```sh
sh km-vms-install.sh --branch v1.0.27 --app-dir /path/to/km-vms
```

For unattended installation, both an explicit directory and confirmation flag are required:

```sh
sh km-vms-install.sh --branch v1.0.27 --app-dir /path/to/km-vms --yes
```

Optional flags:

| Flag | Purpose |
| --- | --- |
| `--app-dir PATH` | Set the application/configuration/data directory. |
| `--http-port PORT` | Change the web port from `8088`. |
| `--project-name NAME` | Set a separate Compose/container identity; useful for isolated installations. |
| `--branch vX.Y.Z` | Select an immutable published release tag. `--ref` is an alias. |
| `--dry-run` | Validate inputs and print an installation plan without starting installation; requires an explicit application directory. |

Use a project name beginning with a lowercase letter and containing only lowercase letters, digits, dashes, or underscores. Separate installations need separate application directories, project identities, and web ports.

The installer publishes one web port (8088 by default). The same port serves the browser and Android app; Nginx forwards API requests inside Docker. If you choose another port, use it in the setup URL and for any existing remote-access configuration. Updates keep the installed `HTTP_PORT`. A legacy `API_PORT` entry is no longer used by this release.

When using a dedicated HTTPS reverse proxy, configure it to preserve the public `Host` and overwrite `X-Forwarded-Proto` with the actual scheme. For separate sign-in rate limits, configure the proxy to overwrite `X-Real-IP` with the single verified client address, not copy the incoming header. Set `KMVMS_TLS_PROXY_IPS` in the installation's `.env` to the proxy's exact source IP address as seen by KM VMS (comma-separated for several dedicated proxies), then recreate the API service through the installation's Compose workflow. Do not list a common router or Docker gateway shared with direct clients. KM VMS uses this setting for Secure cookies and to accept the verified client address for sign-in only. Direct LAN HTTP needs no change.

Check [GitHub Releases](https://github.com/kmishnev87/framebastion-km-vms/releases) for newer published versions. If selecting another release, use its tag in both the installer download URL and `--branch`. Do not omit the release selection for an ordinary installation: the installer's default `main` is a moving development source, not automatic selection of the latest published release.

The public repository does not require a GitHub token. Git clone is not part of this normal installation path.

## 2. Let the installer prepare the services

The installer downloads the selected release, prepares Docker services, generates initial configuration and secrets, and starts setup mode. For a release that declares ready images, it verifies `km-vms-images.json` against the annotated tag, selects the entry for the Docker host, and downloads the matching images from GitHub Container Registry. One release can list both `linux/amd64` and `linux/arm64`; there is no separate installer for Intel and AMD. Check the manifest if a host platform is not listed. The NAS does not build the application images or contact PyPI for a ready-image release. The `v1.0.27` example uses this ready-image path. `--source-dir` is the separate developer/testing path.

It refuses dangerous application paths and unsuitable pre-existing directories. It does not install Docker, erase unrelated directories, or create a default administrator account.

The application directory and video archive location are separate:

- The **application directory** holds configuration, database/application state, and update-control data. Choose persistent storage with suitable permissions.
- The **archive location** holds video and is selected through browser setup. Do not place database backups inside the video archive.

Do not change permissions recursively across your NAS to work around an error. Fix the specific missing prerequisite or unsuitable target directory instead.

## 3. Complete browser setup

After the installer reports that setup mode is starting, open:

```text
http://<NAS-IP>:8088/setup
```

Replace `<NAS-IP>` with your server's address, and use the chosen port if you changed it.

Follow the wizard to select archive storage, complete the displayed initial settings, and create your owner account. Storage activation is handled by the wizard; normal setup does not require manually running storage/restart scripts after choosing the archive.

There is no shipped default owner/admin password. Keep your new account credentials private.

After setup, open the normal application address:

```text
http://<NAS-IP>:8088/
```

## 4. Add cameras and choose your language

In **Cameras**, add a camera using its RTSP or ONVIF connection details. Verify the connection, choose the appropriate lens/video source and streams where available, select an archive folder in the storage rules, and save. Use **AI & Recording** to change how recording is triggered.

ONVIF Media1/Media2 configuration is available when the camera exposes the required services and options. RTSP, H.265/browser playback, and hardware acceleration are not universal across all devices and clients.

**Find on network** is available for both connection methods. Local ONVIF WS-Discovery runs on the NAS host network, not inside the API's isolated Docker network. A separate restricted helper exposes no public control port and runs searches only on request; normal operation does not poll cameras in the background.

For a routed LAN or VPN, select a detected route or enter specific private IPv4 addresses/CIDRs. A search is limited to 1,024 addresses and twelve ports per protocol; the default ports include ONVIF 2020 for compatible devices and RTSP 554/8554. Advanced ports can be entered explicitly. Progress counts checked addresses; a time-limited or interrupted search is reported as partial rather than as a complete empty result. Existing cameras remain visible in discovery, and selecting a result does not modify or delete an existing camera.

Discovery does not configure a VPN, forward multicast through routers, guess camera passwords, or prove that every device in a subnet is reachable. A device must answer ONVIF discovery, the anonymous ONVIF device request, or RTSP OPTIONS on a tested port. Some cameras require a different port, manual address/path, or a protocol enabled in their own settings. RTSP-only discovery identifies a server, not its authenticated stream path; the normal connection check still applies. IPv6-only discovery is not included.

In **Storage → Configure cameras**, edit the archive folder, segment duration, retention days, and archive limit for multiple cameras without leaving Storage. Saving validates the changed rules together; conflicting external edits require a reload. A lower retention or size limit can make older recordings eligible for cleanup. These rules don't change connection settings, analytics, or whether a camera is paused.

### Archive time

KM VMS indexes all recordings, exports, and their links to events in UTC. The browser and Android display the time in the KM VMS system timezone. A calendar-day filter and the retention cutoff use midnight in that same timezone. Original video filenames show the local start time and its numeric UTC offset at the time of recording; changing the system timezone does not rename existing files or shift their position in the archive.

In **Chronology → Create clip**, select a camera or several cameras from the current workspace. After setting the start, the form shows the latest end time (24 elapsed hours). The web calendar disables dates and times outside the range, and a later end typed manually is set to the limit. The preview shows which cameras have video for the selected period. A single clip is an MKV. A multi-camera job always creates one ZIP with an MP4 per available camera, a manifest and `Chronology.html`; extract the whole ZIP before opening the HTML. The shared timeline preserves gaps, while the individual MP4s skip them. The preview shows the size of the source recordings; the ZIP may be larger when tracks need conversion. You can close the window and download from **Saved clips** when it finishes. Android saves the ZIP to **Downloads**.

The engineering transition from the former mixed-clock archive requires a clean recording archive. Do not run the new reader and retention rules over unconverted old media metadata. Use the verified recording removal workflow for the approved legacy videos before deploying; do not clear the database, events, event photos, or storage configuration.

### Use more than one archive folder

Add a folder in **Storage → Archive roots** and wait until it is ready before assigning cameras to it. Multiple ready folders can accept recordings at the same time; choose them by their NAS path. Changing a camera's folder affects new recording segments. Earlier footage remains available in **Recordings** and **Chronology**, and you can optionally move it in the background. A batch change offers a single selection of which cameras' recordings to move.

To retire an archive folder with cameras or recordings on it, select another ready folder. You can transfer old recordings to that folder, or explicitly confirm how many recordings you are deleting. KM VMS rechecks the selection before deletion and does not delete the physical volume or unrelated files. Recent recordings may have to finish or pass the safety window before a move can finish. A regular manual archive move is still available separately.

Optional **Emergency recording** in Storage is off by default. If the selected volume fails or is absent when KM VMS starts, future segments can be recorded on the eligible healthy volume with the most free space. With the switch off, affected cameras wait; cameras on healthy volumes can still record. As long as the installation and database are available, a missing archive volume does not block sign-in, even when all archive volumes are offline.

The camera's saved destination and rules remain unchanged. Unavailable archives keep their catalogue entries. After the original volume is verified and consistently available, KM VMS closes the current recording segments and reconnects the archive. This can briefly interrupt viewing and recording while the affected services restart. Recordings made on the fallback volume stay there and remain in the same timeline. If the original volume was never verified by this version before it went offline, review its identity before reconnecting it. Do not recreate a missing archive path on another disk. Emergency recording does not protect footage already on a failed disk.

Use **Settings → Language** to choose **English**, **简体中文**, or **Русский**.

## Camera events

History and camera event conditions support eleven useful types: motion, person, vehicle, animal, zone intrusion, line crossing, loitering, tampering, sound, wrong direction, and smoke/flame. Only reported camera semantics are used. A rule can retain several object classes, and the event can match either its rule or class filter. Clock synchronization, known service messages, and excluded abandoned/removed-object messages do not enter history. Unfamiliar signals are bounded receiver diagnostics, not generic detection spam. These conditions don't change the camera's NTP or detection settings.

Use the bell to open camera events. To receive ONVIF detections, choose **Camera events** as the source in **AI & Recording**. Select all or specific types under **Conditions**, for continuous or event-based recording. One managed subscription serves an opted-in physical device; reported source identifiers distinguish lenses where available. Changing the camera's source preserves its history and does not change the device's own detection settings.

In web **History**, **Source** filters camera events and NAS AI separately. Select **NAS AI** to narrow the results by a rule from that camera and period, or by condition. This does not change what is detected, recorded or delivered.

**Notifications** changes only your account's delivery preferences. Select common hours or per-camera schedules in the NAS time zone. Intervals can cross midnight; equal start and end times mean all day. Muting delivery does not stop event reception or recording and does not change the shared unread status. Owners, administrators, and operators can acknowledge events for the entire NAS; a viewer can open available snapshots or Live without marking an event as read. The Android **Alerts on this phone** switch affects only delivery to that phone.

Switch between the compact history and large photos in web or Android. In Android, use the existing filters to select a specific day or a custom date range. The history can still open the camera live or take you to the archive.

In the web **Recordings** and **Chronology** workspaces, open **Event feed** to filter photo cards by date, camera, type, and source. Deleted cameras with retained recordings are grouped separately. Click outside a filter to dismiss it, and fold the feed away or reopen it without losing your place, including in fullscreen. Double-click a card or use its play button to start the archive about five seconds before the event where footage exists. In Chronology the feed adds the event camera without replacing the active views. A timeline marker shows its available snapshot on hover. An event doesn't create missing footage; the app briefly tells you if the archive cannot be opened.

The **Recording** action in an alert starts Chronology when footage is available. In web and Android single-camera fullscreen, use the lower timeline to see recorded spans and preview the time while dragging. Releasing seeks the shared timeline; it doesn't start playback if you paused it.

Browser notifications require the web application to be open. Native mobile push uses a compatible provider as described below.

If the selected cameras have a gap but there is video ahead, the shared Chronology clock can keep playing through the gap. Use **Next recording** in the web or Android player to jump straight to the next recorded interval.

The first accepted detection starts an episode, without waiting for a video file. Later matching activity on that camera extends the episode, even when its type or AI rule differs, without another history row or push. With event-based recording, use the recording policy's **After** interval. With continuous recording and analytics, choose **After** in the **Alerts** profile. The camera can alert again after that many quiet minutes. This does not change personal alert preferences.

For a camera visible in Live, ordinary notifications are quiet in the client where it is open. Events and snapshots stay in history, and critical alarms still appear. In the Android **AI & Recording** list, tap a camera's status to open its diagnostics when available.

Use the eye/check icon above history to mark selected events, or all retained events when none are selected. This acknowledges the events for the NAS; it does not delete them. Events arriving after the loaded list snapshot remain unviewed. The normal published updater applies the registered schema migration for the camera reception choice; no manual database editing is required.

With camera-management permission, the adjacent trash icon deletes selected events or the full retained snapshot after confirmation. After selecting the current page, **Select all matching** freezes the filtered selection across pages and permits individual exclusions. Newer arrivals are not silently added. Deletion affects shared event history and its read markers, not video files, camera configuration, personal notification settings or administrative audit history.

## AI & Recording

Open **AI & Recording** to configure continuous, scheduled, event-based or linked recording. In Scheduled mode, use the calendar button to set weekly recording intervals; the gear remains available for AI rules. Camera or AI detections do not start scheduled recording; if you select an alert source, choose whether it notifies at all times or within the same schedule. See the [AI & Recording guide](AI-RECORDING.md) for prebuffer options, group recording, drawing rules, emergency recording, and hardware limits.

## Live mode: Fast or Stable

Open **Settings → Live mode**, immediately after the recording format. The same setting is available in Android **Settings → NAS settings**. An owner or administrator changes it for the whole NAS, not just the current account or phone.

- **Fast** sends live video continuously over WebSocket/fMP4 instead of waiting for HLS segments. It reduces viewing delay and usually improves startup, but provides less protection against connection interruptions.
- **Stable** is the default on new installations and upgrades. It preserves the existing HLS viewing path; opening a PTZ control panel enables the fast path for that camera only.

In Fast mode, a confirmed unsupported stream/client combination switches only that stream to HLS and shows an incompatibility explanation beside its camera name. The other cameras and the shared setting remain unchanged. Network interruptions use reconnection, not an incompatibility label. Main/sub selection, fullscreen and audio controls remain available. These modes do not change recording, clips, archive playback or chronology.

New or resumed viewing uses the current setting, and an already-open view receives changes through its normal media-authority renewal. Reopen another device's existing view to apply a change immediately. No separate continuous settings polling is introduced. The managed updater adds the shared setting with Stable as its default; no manual database changes are needed.

## Camera calls on Android

Open one camera in Android Live and use the handset control. Only owners and administrators can initiate calls. Grant microphone permission when prompted; talk is never started automatically from an event or notification. Calls use full duplex if supported by the Tapo adapter or confirmed by the selected ONVIF audio profile. Otherwise Android uses hold-to-speak. The call menu provides a per-camera mode override; forcing full duplex cannot add support to a camera that lacks it.

The initial standard adapter supports mono 8 kHz G.711 A-law/µ-law. A speaker/microphone or ONVIF support alone does not guarantee a compatible backchannel. An unsupported device shows a reason rather than silently reporting a connected call. If Tapo requests its separate account password for local call authentication, it is encrypted on the NAS, not saved on the phone. It may differ from the camera account used for RTSP/ONVIF.

For Tapo, enter the password of the **TP-Link ID used to sign in to the Tapo app**. On firmware that restricts third-party access, check **Tapo → Me → Third-Party Services → Third-Party Compatibility**. This permission is separate from enabling the RTSP/ONVIF camera account. Enable it only if you want third-party applications to access the device; TP-Link notes that this can reduce its default security protections. A camera's sign-in rejection can mean either incorrect credentials or denied third-party access.

Calls temporarily use the low-latency video path and preserve the saved sound/PTZ choices. Backgrounding the app, leaving the camera, ending a call or losing the connection stops microphone capture; there is no background microphone service. One call per physical camera host and a bounded call duration prevent an abandoned session from holding the speaker indefinitely. Audio is relayed in memory, not recorded as a call file. Physical acoustic quality needs testing with the actual phone and camera. Browser microphone calling and special HTTPS setup are outside this release.

## Native Android client

KM VMS verifies a new call password before saving it. Rejected sign-ins allow another attempt; network failures do not erase credentials. Calls temporarily enable listening, respect manual speaker mute and restore the previous listening preference on hang-up.

1. Download **km-vms-android-0.9.2.apk** from the [signed Android 0.9.2 asset](https://github.com/kmishnev87/framebastion-km-vms/releases/download/android-v0.9.2/km-vms-android-0.9.2.apk), or open **Settings → Download APK** in the NAS web interface. The web interface lists the APK bundled with that NAS release; the standalone Android release may be newer.
2. Install it on Android **8.0 or later**, allowing installation from the selected source when Android asks.
3. Add the NAS address (a local **IP:port** is sufficient) and sign in with its existing account. Saved server profiles and sessions are separate; no new NAS administrator or camera account is created.
4. Both HTTP and HTTPS work. HTTP requires confirmation of its unencrypted connection; HTTPS retains normal certificate and hostname verification. Installing the APK does not obtain a certificate, change the NAS site or configure remote access.
5. After the first login to each NAS, accept the notification setup offer to request Android permission and register an available **UnifiedPush** provider. Declining is remembered for that NAS; existing explicit disabling is preserved. Revisit **Events → Notifications → Alerts on this phone** to change the choice. Provider/network access, OS notification permission and battery restrictions apply. The app does not poll the NAS in the background or guarantee delivery on every untested Huawei/microG configuration.

The app checks the official APK metadata on the first foreground opening in a new day and on manual request. It checks size, hash, package/version and signing certificate before offering the system installer. Download and installation confirmation are explicit; updates keep app data and NAS profiles. The NAS and mobile version numbers are independent. When release notes are available, the icon beside the installed or available version opens them. Use only the official signed APK for subsequent updates.

In **Recordings**, download an available original to Android's **Downloads** without creating a clip. Use the camera icon in **Events** to open an available event frame from either source. The NAS waits at most two seconds for a photo before sending the first push. If an ONVIF or AI photo becomes available later, it can quietly update the same active notification. Expand it to see the image and choose Live or Recording; an unavailable image still gives you the same actions in a text notification. A dismissed notification is not reopened.

To add the optional **2×1** notification widget, open **Settings → Notification widget**, select a saved NAS, and confirm Android's add-widget prompt. The widget contains alerts, Live and the shared unread count; nothing is added automatically during installation. Launcher cell sizes vary.

Tap the widget to open a compact translucent panel with your account's master alert switch and camera choices. These are the same personal preferences used by the web interface; common and per-camera schedules still apply in the NAS time zone. The widget does not disable event reception or recording, clear unread history, or enable visible phone alerts by itself. Each widget stays bound to its chosen NAS/account when you switch servers in the app.

The 2×1 widget has three areas: alert settings, a monitor icon for Live, and the NAS's shared unread-event count (including **0**) for event history. Read/delete actions in the web or mobile app update the count using a silent channel over UnifiedPush; it does not post an Android notification. No recurring NAS polling or permanent widget service is used. The count requires a compatible NAS and an available push distributor; one authenticated snapshot is also fetched when binding or opening the app. An unavailable count or signed-out account shows a dash, not a false zero. Android delivery restrictions can delay updates while the phone is offline or force-stopped.

Live view, low-latency PTZ where supported, recordings, clips, synchronized chronology, camera management, storage, status, backups and NAS updates use the server's existing permissions and protected operations. Missing footage, an offline camera or unsupported PTZ capability is not silently replaced with another camera's video.

For mobile-client problems, open **Settings → Android app diagnostics → Send an app report**, add an optional comment and approximate time, then send. The APK uploads bounded diagnostics directly to the HTTPS support receiver; no ZIP file is created or saved on the phone. Success requires a matching report number from the receiver. A retry of the same in-memory report does not create a duplicate. Nothing is uploaded automatically.

The private journal is capped at 5 MiB and seven days; a report includes the latest 2,000 typed entries plus app/Android versions, notification permission/channel state, provider and registration state, and available process-exit reasons. It does not include passwords, access tokens, NAS addresses, camera images, video or raw notification packets. Do not put passwords in the comment. If the problem is with the NAS/server rather than the APK, send a server report from the **web interface** instead. APK diagnostics can be sent without contacting the NAS; internet access to the support receiver is still required.

## Updating an existing installation

Updates to a release that ships ready images download and verify them before switching over. If that preparation fails, the existing release keeps running. No port, account, archive path, or storage setting needs to be changed to use ready images.

Prefer **Settings → Maintenance** in the web app or **NAS update** in Android's server settings (Android 0.8.28 or later). FrameBastion 1.0.27 can be installed from the built-in updater and uses the same database schema as 1.0.26. If you are still on 1.0.22, skip 1.0.23; its database transition could block automatic installation. The updater runs its own backup where required and verifies activation. Managed database checks and rollback remain in place. Android continues checking an active operation while the update screen is open, including through a short restart or connection failure. A reported failure is not a completed update; inspect the provided status/diagnostics before retrying.

**For the 1.0.3 upgrade from schema 13 to 14, use Settings → Maintenance in the browser or Android app.** The terminal launcher can stop this migration when its operation status is missing and restore the previous release. Do not bypass that safeguard or edit the database.

Do not rerun the new-install command over an existing installation. Do not replace application files manually, delete Docker volumes, or regenerate the existing configuration/secrets to force an update.

For the terminal update path, substitute your real application directory and an actual published tag. A non-mutating plan can be inspected first:

```sh
sh /path/to/km-vms/data/update-runtime/bootstrap/current/km-vms-update-launcher.sh \
  --app-dir /path/to/km-vms --branch vX.Y.Z --dry-run
```

After reviewing the plan, run the same launcher with `--yes` instead of `--dry-run`. The launcher's path is inside the existing installation; it is not the downloaded new-install script.

Keep configuration, database state, archive mounts, and required backup evidence intact. The updater's checks must not be disabled to force an incompatible migration or an unresolved recovery state.

### Switching an official KM VMS 1.0.14 installation to FrameBastion

This one-time path is available only in the published FrameBastion 1.0.18.
Later releases do not directly accept an installation from the former
repository. Installations already on FrameBastion use the normal update path.

The old release does not discover the new repository automatically. Verify a
private database and configuration backup first. Download and extract the
[official FrameBastion 1.0.18 source archive](https://github.com/kmishnev87/framebastion-km-vms/archive/refs/tags/v1.0.18.tar.gz)
in a temporary directory. Run its `scripts/update.sh` against the existing app:

```sh
cd /path/to/existing/km-vms
sh /path/to/extracted/framebastion-km-vms-1.0.18/scripts/update.sh \
  --github-repo kmishnev87/framebastion-km-vms --branch v1.0.18 --dry-run
```

Once the plan is verified, replace `--dry-run` with `--yes`. Use the 1.0.18
updater for this one transition, not the launcher of the old installation.
The handoff accepts only the exact published 1.0.14 of the former repository.
The database and recording paths stay in place, and subsequent updates use
the FrameBastion repository. Do not edit the installed source identity or
run the first-install command over it. A dry run checks source acquisition;
the actual update also checks compatibility before switching releases.

## Backups and recovery

Database/configuration backups contain sensitive application metadata and must remain private. They do **not** include your video archive. Arrange a separate video-backup strategy if the footage needs another copy.

Keep backup storage separate from archive retention. Never use `docker compose down -v`, delete database volumes, or prune active resources as a routine repair step for a failed installation/update.

## Remote access

The quick start exposes **HTTP**, not HTTPS, and is intended for initial setup on a trusted network. It does not automatically configure router forwarding, certificates, or a secure remote-access path.

For remote access, use a properly secured HTTPS reverse proxy or VPN with appropriate access restrictions. Do not expose Docker control interfaces. Creating a login account does not encrypt HTTP traffic.

## Health and restarts

The configured Docker health checks are frequent during startup so service dependencies can become ready. After the first successful check, the steady-state interval is **24 hours**; HTTP probes use native `curl` rather than repeatedly starting Python.

Persistent services use Docker restart policies. A Docker health status alone does not restart a live but unhealthy process, and a daily check is not a promise of immediate hang detection. Use the application's System Health and explicit diagnostics when investigating a problem.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Docker/Compose not found or permission denied | Install the supported Docker/Compose implementation and grant the current user appropriate Docker access. |
| Missing Python, `getfacl`, or another host utility | Provide the named prerequisite using the NAS/server's supported administration method; the installer does not install packages. |
| Application directory rejected | Use a specific persistent directory that is new/unused or is explicitly suitable for this operation, not a system root or unrelated non-empty folder. |
| Port already in use | Select a free `--http-port`. A separate API port is not required. |
| Browser cannot open setup | Wait for the installer to finish, verify the printed server/port, and check host firewall and container status. |
| Camera connects but a setting is unavailable | Confirm the device's ONVIF service/encoder options, credentials, streams, and codec/browser compatibility. |
| Update does not finish | Read the operation result and diagnostics; do not erase state or replace files to hide the failure. |

For private diagnostic delivery, use **Settings → Security**: describe the problem, choose normal or extended diagnostics, confirm consent, and click **Send report**. The receiver at **кмпрайм.рф** accepts the ZIP over HTTPS; an accepted report gets an ID in the form. The developer-only receiving service is not an additional component of your installation. Sending is optional, one-way, and only happens after your explicit action. You can download the ZIP instead when sending is unavailable.

Reports include application diagnostics and logs, potentially with device names and addresses; known secret fields are redacted and video recordings are not included. Do not include passwords in the description. For sanitized public discussion, use [GitHub Issues](https://github.com/kmishnev87/framebastion-km-vms/issues). Never publish diagnostic ZIPs, credentials, full camera connection URLs, tokens, database dumps, or private footage.
