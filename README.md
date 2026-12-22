# FrameBastion — KM VMS

**A self-hosted video management system (VMS) and network video recorder (NVR) for RTSP and ONVIF IP cameras. Record continuously, on a weekly schedule, or when your cameras or local AI detect an event.**

Bring cameras from different manufacturers into one system on your NAS or Linux server. Watch live in the browser or the native Android app, and use a shared timeline to see what happened from more than one angle. Your footage stays on the storage you choose. Local recording, viewing, and AI don't require a camera manufacturer's cloud service.

[Install on your NAS](#quick-start) · [Download the Android APK](https://github.com/kmishnev87/framebastion-km-vms/releases/download/android-v0.9.6/km-vms-android-0.9.6.apk) · [Product overview](docs/OVERVIEW.md) · [Why KM VMS](#why-km-vms) · [Compatibility](#compatibility) · [Complete feature map](#complete-feature-map)

![KM VMS web dashboard with Cameras, Recordings, Chronology, Live, and AI & Recording](./docs/images/dashboard-en.png)

## Why KM VMS

### Follow an event across cameras, then save just the clip you need

Someone comes through the gate. Open the alert to check the camera live, or find the moment by photo in the web **Event feed**. Filter by date, camera (including deleted cameras with retained recordings), event type, or source. Double-click an event to start about five seconds before it happened when footage is available. In **Recordings** and **Chronology**, including fullscreen, fold the feed out of the way and return to the same spot.

Choose **Recording** on an alert or pick an event in the feed: available footage starts playing without a separate Play click. In Recordings, the player switches files if the event is in a different recording. In Chronology, the event camera joins the views already on screen. Even in single-camera fullscreen, you can drag the timeline to preview a time, then release to move every camera there together. A manual seek leaves paused playback paused.

Hover over a timeline marker to see its available snapshot, type, date, and time. If one camera has a gap, the others keep playing. The NAS looks for the event frame in video it already received, including pre-recording. The Recorder keeps those frame times aligned with the NAS clock while an input is running. For ONVIF, the NAS checks the camera clock offset before deciding whether an event is current. A fresh event falls back to NAS receipt time if the offset or camera timestamp is unavailable. For video already received, the matching window extends up to 600 ms after the event. A missing ONVIF or AI photo can be recovered from the matching recording. Recording does not wait for photos; the first push waits at most two seconds for an in-progress photo.

The timeline distinguishes events from video coverage. When there is a gap the clock keeps moving; **Next recording** skips to the next video. Deleting video doesn't delete the event or its photo. If its archive was kept, a removed camera's footage stays available. The interface uses the NAS time zone; archive time stays in UTC.

In **Chronology**, pick a period of up to 24 hours and select one or several cameras from the workspace. The form shows the latest end time and which cameras have footage. One camera produces an MKV; several produce one ZIP with an MP4 per available camera, a manifest and `Chronology.html`. Extract the ZIP and open the HTML for synchronized playback with gaps preserved, or play the MP4s individually without gaps. The offline workspace can go fullscreen with the camera panel and timeline hidden independently. The NAS copies compatible tracks when exact cuts and synchronization allow; otherwise it converts the necessary tracks without targeting a smaller file. The originals are unchanged.

### Choose what each camera records — including what happened before the trigger

Keep a critical view recording continuously, record on selected days and hours, or start recording from camera events or local AI. Link another camera to an incident to keep both the wide shot and a second angle.

Choose **Scheduled** in **AI & Recording**, then use the calendar button to set weekly intervals, including overnight windows. The gear still opens AI rules when AI is selected. Choose whether camera or AI alerts can arrive at any time or only during the same schedule. The schedule starts recording; detections do not.

Choose an event recording profile based on the lead-up you want to keep and how much bandwidth you want to use:

- **Economy:** For events sent by the camera, open the recording stream only when an event arrives. There is no pre-event footage.
- **Balanced:** Keep the lead-up from the lighter viewing stream until the selected recording stream is ready.
- **Full quality:** Buffer the selected recording stream so the lead-up is saved at recording quality as well.

Set how long to record after the last matching event. New activity extends the recording window, but Recorder still starts a new file at the configured segment limit. The viewing and recording streams are those you assigned to the camera.

Enable **Record all on an event** to react to a matching detection on any enabled source: it starts or extends a shared window for event-based and linked cameras. Set a common lead-up and hold time. Continuous and scheduled recording keep their own policies; disabled cameras stay disabled.

### Make local AI look for what matters to you

Draw a zone around your driveway and leave out the road, or draw a line at the gate and detect a person crossing in one direction. Choose which objects matter to each rule — people, vehicles, or supported animals. A rule can also react when an object stays in an area for a set time. A scene-change rule can optionally trigger on a person, vehicle, or supported animal even if the camera hasn't moved — useful when a PTZ camera is watching a blind spot.

Edit rules on a camera frame. In the web editor and Android app, you can refresh and save that frame without changing the rules. A changed view is flagged so you can check that lines and zones still match. In the web editor you can work fullscreen and still reach the rule controls. On supported views, turn on the saved outlines in Live to check where your rules are drawn, then hide them for a clean picture. Analysis runs on your own server; a dedicated graphics card isn't required.

### Get one alert for the episode, not one for every repeat

The first matching event opens an episode and generates an alert. Further activity extends the episode without sending another alert. With continuous recording and analytics, you can set how much quiet time must pass before the next event starts a new episode.

Pick the cameras and hours you want to hear from, for all cameras together or camera by camera. Muting alerts changes your delivery without stopping detection, recording, or the shared unread queue. When an operator, administrator, or owner marks an event as read, everyone sees it as handled. A viewer can receive an alert and open Live without closing it for the team. In the web history, select **Source** to compare camera detections and NAS AI, or narrow AI results to a rule and condition.

While a camera is visible in Live, ordinary events from it stay in history without a popup in that client, even during a PTZ move or video buffering. Critical alerts still appear. This does not mute other devices or acknowledge the event.

### Watch and control cameras without changing tools

Build a wall of up to 16 cameras in web **Live** or **Chronology**. **Grid** uses equal tiles and fits them to the workspace. **Fit to frame** uses the video's actual proportions without cropping; a wide panorama can span a row, and you can flag one camera for a larger slot. Adding all cameras starts in Grid. If adding a camera to a frame layout takes more than 1.8 seconds, choose whether to add it in Grid or keep the current wall. The two workspaces remember their cameras and mode separately and recalculate in that mode on resize. Drag a camera row to move it within the list or onto the wall.

Switch between Main and Sub or open a camera fullscreen. Pick **Fast** Live for lower latency or **Stable** for more buffering on an uneven connection. A stream can fall back without changing the others.

Web Live and Chronology adapt picture smoothing to the decoded frame and the size of the tile. During a Live buffering pause the last picture stays in place; a small indicator appears only if the wait persists. Chronology also keeps the displayed frame while it reconnects to an interrupted archive recording.

In Grid mode, switch to **2×X** or **3×X** for equal-width video tiles in a vertical scrolling layout. The web timeline keeps up to five camera tracks in view; scroll within it for the rest.

Use supported PTZ controls and camera presets from Live. When you're at the door or away from home, use Android to talk through a compatible camera. On supported models, speak and listen at the same time; others use hold-to-speak. Discover compatible cameras on your local network or selected reachable private subnets, or add them by address.

### Know what is recording, what needs attention, and where the video goes

Record to several folders or disks at once. Choose where each camera writes and set its retention limits in the same table. Changing a destination doesn't hide older footage: **Recordings** and **Chronology** still show it alongside the new video. When retiring an archive folder, move its recordings to another one or explicitly confirm deletion. If an archive volume is missing at startup, KM VMS can still open with the remaining volumes. With optional storage failover enabled, affected cameras can write to the healthy volume with the most free space. This is not a backup.

System Health shows whether a camera is recording, waiting for an event, disabled, or having a problem. It counts active issues and affected cameras separately, distinguishes an unreachable camera from a failed event subscription, and takes you to the relevant settings. Disable a camera from its card to pause recording and event monitoring without losing manual Live viewing. For event-based recording, you can opt into continuous recording when a camera event feed or local AI is confirmed to have failed and video is still available. An ordinary quiet period isn't treated as a failure.

KM VMS can recover usable unfinished recordings. It checks retention as recordings close and keeps archive and playback requests scoped to the relevant cameras and times. Permissions are enforced on the server. Manual configuration and database backups get an automatic trial restore; back up video files separately. NAS updates include preflight, verification, and rollback support.

### Keep surveillance responsive as the archive grows

- **Archive and timeline.** Search indexed time ranges and reuse verified playback windows. Chronology opens its active-camera catalog without scanning the archive and requests the sources for a shared web seek in one batch. Recorder tracks changes to the active directory where Linux supports it, groups progress updates, and checks retention for the cameras with new segments.
- **Live and export.** Compatible HLS viewing can reuse a matching stream already received by Recorder. Live probes audio and video together and reuses unchanged camera metadata. Compatible clips avoid intermediate copies; downloads still verify the file and support byte ranges.
- **Events and background jobs.** ONVIF renews subscriptions when needed. Web tabs in the same session share the event listener, and the NAS maintains the history and shared unread totals as events change. Android can reuse the unread total for the widget. The photo queue wakes when work arrives or a retry is due; requests for archive photos survive a restart.

## Native Android app

[**Download the signed APK**](https://github.com/kmishnev87/framebastion-km-vms/releases/download/android-v0.9.6/km-vms-android-0.9.6.apk) for **Android 8.0 or later**, or get it on your NAS under **Settings → Download APK**. Save more than one NAS connection and switch between them. Choose which cameras to watch, swipe between them in fullscreen, or pinch to zoom. In Chronology, changing the fullscreen camera doesn't pause shared playback. Save an original recording straight to Android Downloads without making a clip first. Manage supported NAS settings within your account's permissions.

In **Recordings** and fullscreen **Chronology**, double-tap the left or right side to jump 10 seconds. Drag the playhead to see the target time. In fullscreen Chronology, speed is on the left, play/pause is in the center, and the next segment is on the right. A reset button appears only when the picture is zoomed. Playback controls hide while you watch and return with a tap. In **Cameras → Video**, refresh a saved camera's thumbnail without changing its settings.

In **Camera Events**, use a compact list when you want to scan more rows, or show large photos to recognise an incident at a glance. Filter Android history by a specific day or a custom date range.

Use the **2×1 widget** to configure alerts, open Live, or jump to events from the shared unread count. The server name appears below the controls. Android shows a received alert without waiting to download its photo. Expand it to see the available photo, or choose Live or Recording. With NAS 1.0.21 and Android 0.8.29 or later, a photo that becomes ready afterward can quietly update the original alert without reviving a dismissed card. Opening an event's photo, Live, or recording acknowledges it if your role allows it. For background delivery Android shows the active UnifiedPush distributor, with a selector when an alternative is available.

With NAS 1.1.0 and Android 0.9.5, older ordinary alerts are grouped into a silent summary after ten minutes. Fire and tampering alerts stay separate. If the NAS is reachable on your LAN or VPN, Android can retrieve the photo even without a verified internet connection. Android 0.9.6 can make one longer attempt after a temporary photo download failure; it does not delay the text or sound the alert again.

Open **System Health** from Android settings. Beside the installed or available NAS or APK version, tap the icon to see its release notes. In **AI & Recording**, tap a camera's status to see its available diagnostics.

<img width="300" src="./docs/images/android-home-en.jpg" alt="Native KM VMS Android home screen with access to live video, recordings, and camera events">

## Quick start

Use a compatible NAS or Linux host with Docker Engine **25.0+**, Docker Compose **2.20.2+** (or compatible `healthcheck.start_interval` support), and the [required host utilities and permissions](https://github.com/kmishnev87/framebastion-km-vms/blob/v1.1.1/docs/INSTALL.md#before-you-start). You do not need Node.js, npm, or Git on the host for a normal installation.

1. **Install release `v1.1.1`** on the server:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/kmishnev87/framebastion-km-vms/v1.1.1/scripts/install.sh -o km-vms-install.sh
   sh km-vms-install.sh --branch v1.1.1
   ```

2. **Open `http://<NAS-IP>:8088/setup`** on a trusted network. Choose where to keep the archive and create your owner account. There is no default administrator password.
3. **Add a camera** in Cameras, verify its picture in Live, and choose a recording policy in **AI & Recording**.

**Already installed?** Use **Settings → Maintenance** to update. Do not run the new installation command over your existing directory.

[Installation and maintenance guide](https://github.com/kmishnev87/framebastion-km-vms/blob/v1.1.1/docs/INSTALL.md) · [All releases](https://github.com/kmishnev87/framebastion-km-vms/releases)

## Compatibility

- **Server.** Tested on Intel platforms, on Intel integrated graphics, and on ARM64 in an emulator. Intel and AMD x86-64 CPUs use `linux/amd64`; `linux/arm64` is a separate build. For a release that ships the matching ready images, the installer selects them automatically. AI can run on the CPU; Intel graphics acceleration is optional.
- **Cameras.** Connect compatible fixed, PTZ, and multi-lens IP cameras over RTSP or ONVIF. ONVIF events, encoder settings, PTZ, and two-way audio depend on the device and its firmware. Microphone calling is supported in Android with compatible cameras.
- **Network.** Use HTTP on a trusted local network. For remote access, use a VPN or HTTPS through a secured reverse proxy. Android accepts a local `IP:port` address, warns before connecting over unencrypted HTTP, and verifies HTTPS certificates. The installer doesn't open your NAS to the internet or issue a certificate.
- **Languages.** The web and Android interfaces are available in English, Russian, and Simplified Chinese.

[Camera setup and compatibility notes](https://github.com/kmishnev87/framebastion-km-vms/blob/v1.1.1/docs/INSTALL.md#4-add-cameras-and-choose-your-language)

## Documentation and support

- [Install, update, and troubleshoot](https://github.com/kmishnev87/framebastion-km-vms/blob/v1.1.1/docs/INSTALL.md)
- [Set up recording profiles and local AI rules](https://github.com/kmishnev87/framebastion-km-vms/blob/v1.1.1/docs/AI-RECORDING.md)
- [Report a bug or suggest an improvement](https://github.com/kmishnev87/framebastion-km-vms/issues)

Diagnostic reports are sent only at your request. Server reports don't contain video recordings; the Android app sends its own diagnostics separately. Keep credentials and private diagnostic archives out of public issues.

**Source-available under the [KM VMS Own Use License 1.0](LICENSE).** It covers our code and original artwork; you can use and adapt them for your own home or organization under its terms. [Third-party components retain their own licenses and notices](THIRD_PARTY_NOTICES.md).

## Complete feature map

The current NAS and Android source tree: 640 entries in 21 tables. Each row describes an action, setting, or observable behavior. Availability can depend on the client, role, camera, and the release installed.

### Installation and first launch

<details>

<summary>Show 25 functions</summary>

| No. | Function |
|---:|---|
| 1 | Install a self-hosted VMS/NVR on a compatible NAS or Linux server with Docker. |
| 2 | Choose a specific published release to install. |
| 3 | Choose a persistent application directory on the NAS. |
| 4 | Set a custom web interface port. |
| 5 | Choose a separate Docker project name during deployment. |
| 6 | Review the installation plan without changing the server. |
| 7 | Check host utilities, Docker permissions, and the installation path before proceeding. |
| 8 | Deploy and start the required application services. |
| 9 | Open the guided setup wizard in a browser. |
| 10 | Choose the interface language during setup. |
| 11 | View available volumes and their free space. |
| 12 | Select a recommended volume for the archive. |
| 13 | Enter another existing archive root manually. |
| 14 | Preview the resolved archive path before applying it. |
| 15 | Check that the archive directory is writable. |
| 16 | Create an archive directory or select an existing one. |
| 17 | Apply the archive location and monitor its activation. |
| 18 | Create an owner account with your own username and password; there is no factory password. |
| 19 | Choose the NAS time zone. |
| 20 | Choose the initial recording format: MKV or MP4. |
| 21 | Review the selected settings before completing setup. |
| 22 | Finish first-time setup and close access to the initial setup wizard. |
| 23 | Use the same installer on Intel and AMD x86-64 servers; when the release includes ARM64 images, use that installer on 64-bit ARM as well. |
| 24 | Select the release's ready images automatically for the NAS architecture and verify their pinned digests. |
| 25 | Expose only the configurable web entry point; application services use Docker's private network. |

</details>

### Cameras

<details>

<summary>Show 49 functions</summary>

| No. | Function |
|---:|---|
| 1 | Add a compatible camera via RTSP. |
| 2 | Add a compatible camera via ONVIF. |
| 3 | Enter the address, port, and credentials manually. |
| 4 | Set a custom ONVIF service path. |
| 5 | Specify a reachable RTSP address and port separately from the ONVIF endpoint. |
| 6 | Set the paths to the main and secondary RTSP streams. |
| 7 | Choose TCP or UDP for RTSP transport. |
| 8 | Discover ONVIF cameras on the NAS's local network. |
| 9 | Find responding RTSP devices in the selected network. |
| 10 | Discover cameras on reachable private subnets over existing network routes or a VPN. |
| 11 | Select a detected subnet or enter a private address or range manually. |
| 12 | Specify additional discovery ports. |
| 13 | Monitor discovery progress by checked addresses. |
| 14 | Stop discovery and review the results collected so far. |
| 15 | Fill the camera form from a discovered device. |
| 16 | Check the connection before saving the camera. |
| 17 | Read the manufacturer, model, firmware version, and other information exposed by the device. |
| 18 | Read available ONVIF Media1 and Media2 profiles. |
| 19 | Select a specific lens or channel on a multi-lens camera. |
| 20 | Get suggested stream assignments when the camera exposes enough information. |
| 21 | Assign any suitable stream as the main recording stream. |
| 22 | Assign a different stream for ordinary live viewing. |
| 23 | Use one stream for both recording and viewing. |
| 24 | Check Main and Sub independently. |
| 25 | Preview a test frame from the selected stream. |
| 26 | See the detected resolution, codec, and video properties. |
| 27 | Check whether audio is present and inspect its available properties. |
| 28 | Repeat the test after changing the connection or stream. |
| 29 | Save the camera explicitly as unverified if the check does not pass. |
| 30 | Read the current encoder settings of the selected profile. |
| 31 | Change a supported video codec or codec profile. |
| 32 | Change the resolution when the camera allows it through ONVIF. |
| 33 | Change the frame rate. |
| 34 | Change the bitrate mode where the camera provides a choice. |
| 35 | Change the bitrate limit. |
| 36 | Change encoding quality or the keyframe interval where supported. |
| 37 | Read back applied settings to confirm that the camera accepted them. |
| 38 | See a warning when multiple profiles share the same encoder settings. |
| 39 | Edit a saved camera connection. |
| 40 | Switch the web camera catalog between a list and cards. |
| 41 | See a preview, address, protocol, and recording state on the camera card. |
| 42 | Open an individual live view from a preview: double-click in the web app or tap in Android. |
| 43 | Disable or re-enable a camera's recording and event monitoring from its card, without resetting its policy or losing manual Live viewing. |
| 44 | Remove a camera from the system while retaining its archive. |
| 45 | Remove a camera and its recordings through a separate confirmed action. |
| 46 | Refresh a saved camera's Android thumbnail without saving other settings; keep the previous image if capture fails. |
| 47 | Require confirmation before switching an event-recording camera to RTSP-only when that removes its ONVIF event source. |
| 48 | Store the actual Main and Sub frame proportions independently of the saved camera thumbnail. |
| 49 | Use only the configured camera host for ONVIF requests, without following redirects to another address. |

</details>

### Recordings

<details>

<summary>Show 38 functions</summary>

| No. | Function |
|---:|---|
| 1 | Open the catalog of saved recordings. |
| 2 | Filter recordings by camera. |
| 3 | Filter recordings by date. |
| 4 | Browse recordings from all cameras or all dates. |
| 5 | Find a removed camera's recordings in a separate group. |
| 6 | See recording time and file size. |
| 7 | See the number and total size of matching recordings. |
| 8 | Refresh the list manually. |
| 9 | Sort recordings by file size in the web app. |
| 10 | Change the web catalog's page size. |
| 11 | Jump to a specific page of recordings. |
| 12 | Open the selected recording for playback. |
| 13 | Play and pause a recording. |
| 14 | Seek within a recording on the playback bar. |
| 15 | See the elapsed time and total duration in the player. |
| 16 | Turn recording audio on or off. |
| 17 | Watch recordings fullscreen; the Android app opens them fullscreen by default. |
| 18 | Pinch to zoom into a recording on Android. |
| 19 | Remember the playback position when closing an unfinished recording on Android. |
| 20 | Replay a recording from the beginning after it ends. |
| 21 | Download the original recording file from the web app or Android. |
| 22 | Delete an individual recording after confirmation. |
| 23 | Swipe a recording card on Android to reveal the delete action. |
| 24 | Select and delete multiple recordings in one operation. |
| 25 | Prepare and confirm the deletion of all recordings for one camera in the web app. |
| 26 | Prepare and confirm deletion of the entire recording archive in the web app. |
| 27 | See which files a bulk deletion removed, skipped, or could not process. |
| 28 | Follow an original recording's download in Android and find the file in Downloads. |
| 29 | Double-tap the left or right side of an Android recording to seek back or forward by 10 seconds. |
| 30 | See the target time as you drag the Android playhead; seek when you release it. |
| 31 | Hide playback controls after five seconds and show them again with one tap. |
| 32 | Browse the photo event feed on the web Recordings page even when no video is open. |
| 33 | Open or fold away the event feed in the recording player, including fullscreen, without losing your place or stopping playback. |
| 34 | Double-click a card or use its play button to open the recording without a separate Play click, starting up to five seconds before the event when contiguous footage exists. |
| 35 | Continue through contiguous archive files if the lead-in begins in an earlier file. |
| 36 | List and filter recordings in the configured NAS time zone while keeping each archive point unambiguous in UTC. |
| 37 | Give new recording files local-time names with the UTC offset in effect when they were written; changing the time zone does not rename existing files. |
| 38 | Keep the original camera event and its photo if a recording is removed; distinguish deleted footage, unavailable storage and an unfinished file. |

</details>

### Live view

<details>

<summary>Show 41 functions</summary>

| No. | Function |
|---:|---|
| 1 | Watch multiple cameras at the same time. |
| 2 | Add an individual camera from the list to the workspace. |
| 3 | Drag a camera from the list to a specific workspace position in the web app. |
| 4 | Add all available cameras, up to 16, in Grid mode. |
| 5 | Remove a camera from the workspace without deleting it from the system. |
| 6 | Clear the entire workspace in one action. |
| 7 | Choose a subset of cameras to watch on Android. |
| 8 | See the order of selected cameras on Android. |
| 9 | Change the camera order without selecting the cameras again. |
| 10 | Move camera tiles in the web workspace. |
| 11 | Resize an individual tile. |
| 12 | Bring a selected tile to the front. |
| 13 | Arrange cameras in an equal-tile grid sized for the workspace, keeping the full video visible. |
| 14 | Fit whole Main or Sub frames to the workspace and recalculate in the background as it changes, with limits on how much an individual view can shrink. |
| 15 | Keep your web live-view layout for the next sign-in. |
| 16 | Collapse the camera sidebar. |
| 17 | Open the entire web workspace in fullscreen. |
| 18 | Open a single camera in fullscreen. In web Live, hidden video streams are released after a short delay unless audio or PTZ controls need them. |
| 19 | Return to the previous view when leaving fullscreen. |
| 20 | Stay in single-camera mode on Android until leaving that live view. |
| 21 | Switch between Main and Sub while viewing, including in fullscreen. |
| 22 | Turn camera audio on or off during live viewing. |
| 23 | See the camera name before its first frame loads. |
| 24 | Pinch to zoom and pan the enlarged image on Android. |
| 25 | Swipe through cameras in either direction, wrapping around the list, in the Android individual view. |
| 26 | Pan a zoomed image by swiping without switching cameras. |
| 27 | Choose Fast for lower viewing latency or Stable for a larger buffer. |
| 28 | Automatically fall back to HLS for an incompatible stream without switching the other cameras. |
| 29 | Show why a stream fell back to HLS. |
| 30 | Reconnect temporarily interrupted live views. |
| 31 | Show saved AI outlines on demand on an eligible live camera. |
| 32 | Flag one camera in web Fit to frame to prefer a larger slot when the layout allows it; the choice is saved for Live. |
| 33 | Adapt web picture smoothing to the actual stream resolution and the size of the tile. |
| 34 | Keep the last displayed frame and its smoothing during buffering, with a hint only if the wait persists. |
| 35 | Display up to 16 cameras at once without limiting the size of the camera catalog. |
| 36 | Use the grid when adding all cameras, then switch explicitly to Fit to frame if desired. |
| 37 | Use one grid slot for one camera; for an odd count above one, add a single empty slot without stretching the last camera. |
| 38 | If Fit to frame cannot place an additional camera within 1.8 seconds, choose between adding it in Grid and keeping the current wall. |
| 39 | Keep the chosen automatic layout mode and selected cameras across reopening and resize in that mode after changing the workspace or going fullscreen. |
| 40 | Reorder cameras in the sidebar by inserting one at the desired position and shifting the others; dragging by the row can also add a camera to the wall. |
| 41 | In Grid, choose two or three columns with equal tiles and vertical scrolling. |

</details>

#### Live view → PTZ controls

<details>

<summary>Show 14 functions</summary>

| No. | Function |
|---:|---|
| 1 | Detect PTZ support for the selected lens. |
| 2 | Open PTZ from the camera tile header in web Live. In camera fullscreen, the button appears on the video. A hidden sidebar stays hidden when opening the remote. |
| 3 | Pan the camera horizontally. |
| 4 | Tilt the camera vertically. |
| 5 | Move diagonally when the selected lens supports it. |
| 6 | Zoom in and out optically. |
| 7 | Adjust movement speed. |
| 8 | Stop camera movement. |
| 9 | Recall a camera preset, including from fullscreen on Android. |
| 10 | Aim the camera at a point in the picture where supported. |
| 11 | Select an area to aim and zoom into. |
| 12 | Move the floating controls in the fullscreen web view. |
| 13 | Switch the controlled camera to a compatible low-latency view when opening the controls. |
| 14 | Send supported PTZ commands to the configured ONVIF device using the selected lens profile. |

</details>

#### Live view → two-way camera audio on Android

<details>

<summary>Show 15 functions</summary>

| No. | Function |
|---:|---|
| 1 | Start talking through a compatible camera from its live view. |
| 2 | Check for a compatible audio backchannel. |
| 3 | Ask for Android microphone permission when using talk. |
| 4 | Hold a button to speak when only half-duplex is supported or the capability is unknown. |
| 5 | Talk and listen simultaneously when the Android app detects a supported full-duplex mode. |
| 6 | Mute the microphone during a call. |
| 7 | Turn incoming camera audio on or off during a call. |
| 8 | Automatically turn on incoming audio when the call starts. |
| 9 | Restore the previous audio setting after ending the call. |
| 10 | Verify separate camera talk credentials before saving them on the NAS. |
| 11 | Re-enter the password after an authentication failure. |
| 12 | See when another session is using the camera speaker. |
| 13 | End the call manually. |
| 14 | Stop microphone capture when leaving the camera, backgrounding the app, or losing the connection. |
| 15 | Select automatic detection, full duplex, or hold-to-speak without dropping the call or automatically enabling the microphone. |

</details>

### Chronology

<details>

<summary>Show 55 functions</summary>

| No. | Function |
|---:|---|
| 1 | Open several cameras on one shared timeline. |
| 2 | Add a particular camera by double-clicking or dragging in the web app. |
| 3 | Add all current cameras at once. |
| 4 | Manually add a removed camera that still has recordings. |
| 5 | Exclude removed cameras from the automatic add-all action. |
| 6 | Remove one camera from the workspace. |
| 7 | Remove all cameras at once. |
| 8 | Choose which cameras to view and in what order on Android, with at most 16 in the workspace. |
| 9 | Reorder cameras after selecting them. |
| 10 | Move archive tiles in the web workspace. |
| 11 | Resize an individual archive tile. |
| 12 | Fit entire archive frames to the workspace using their actual proportions, without cropping or interrupting shared playback. |
| 13 | Use the equal-tile grid for archives, including the extra empty slot for odd camera counts above one. |
| 14 | Save your Chronology layout in the web app. |
| 15 | Collapse the camera panel or timeline in the web app. |
| 16 | Jump to a specified date and time. |
| 17 | Scroll the timeline across day boundaries. |
| 18 | Change the timeline scale; the web app offers ranges from three hours to seven days. |
| 19 | Scrub the shared playback position on the timeline. |
| 20 | See which time ranges have recordings. |
| 21 | See event markers even where no video was recorded. When markers fail to load or only the latest 5,000 are returned, the web timeline offers a retry or a narrower window. |
| 22 | Browse events by time in the photo event feed and open the one you need. |
| 23 | Jump from event history to the relevant recording time. |
| 24 | Start or pause all available recordings together. |
| 25 | Jump back or forward ten seconds using the shared web controls. |
| 26 | Change the shared playback speed in the web app, from 0.2× to 4×. |
| 27 | Keep playing other cameras when one has no recording at that time. |
| 28 | Buffer available cameras together when video data runs short and resume in sync. |
| 29 | Retain the last frame while switching to the next recording segment. |
| 30 | Open one recorded camera in fullscreen. |
| 31 | Open the whole Chronology workspace fullscreen in the web app. |
| 32 | Swipe between fullscreen cameras on Android without pausing shared playback. |
| 33 | Download the original recording covering the chosen point in time. A multi-camera download keeps the same moment and original files even if playback moves on. |
| 34 | Download those originals for multiple cameras through the web app. |
| 35 | Start creating a clip from the current point in Chronology. |
| 36 | Let the shared timeline keep moving through a gap when there is footage ahead. |
| 37 | Skip a gap and jump to the nearest recording ahead for a selected camera in web or Android. |
| 38 | Flag one camera in web Fit to frame to prefer a larger archive view; the choice is saved separately from Live. |
| 39 | Open the photo event feed in the web Chronology workspace or either fullscreen view and hide it without losing the filters or your place. |
| 40 | Play footage from an event, adding the event camera without replacing other views. |
| 41 | Switch the visible camera from the feed without leaving single-camera fullscreen. |
| 42 | Preview an event snapshot, type, date and time by hovering over its timeline marker. |
| 43 | Open a list of nearby, overlapping event markers and select an individual timestamp. |
| 44 | Scrub the shared timeline from a single camera in fullscreen on web or Android. Preview the target time while dragging and seek on release without canceling a pause. |
| 45 | Change the scale of the fullscreen timeline to seek more precisely or see a longer span of recordings. |
| 46 | Keep the displayed frame in place, with the same smoothing, while web Chronology reopens a recording after a read error. |
| 47 | Use Grid or Fit to frame for up to 16 displayed cameras; save the Chronology wall and mode separately from Live. |
| 48 | Recalculate the chosen automatic mode when the workspace resizes; if adding a camera exceeds the 1.8-second frame budget, let the operator switch to Grid or cancel the addition. |
| 49 | Drag a camera row into a new position in the sidebar, or onto the archive wall. |
| 50 | Play through a gap without repeatedly reopening the same unavailable range, and prepare a known upcoming recording before reaching it. |
| 51 | Preview the seek time before releasing the shared timeline in fullscreen; seek all cameras together without automatically resuming from Pause. The web requests sources for up to 16 cameras together. |
| 52 | On Android, double-tap the left or right side of fullscreen video to seek 10 seconds; use speed on the left, play/pause in the center, and next segment on the right. |
| 53 | On Android, zoom the fullscreen archive video and reset to 1× with a button shown only while zoomed in. |
| 54 | Scroll through camera tracks while keeping the time ruler and up to five lanes visible. |
| 55 | Choose two or three equal video tiles per row with vertical scrolling in web Grid. |

</details>

### AI & Recording

#### Recording policies and profiles

<details>

<summary>Show 32 functions</summary>

| No. | Function |
|---:|---|
| 1 | Set a separate recording policy for each camera or lens. |
| 2 | Record continuously without analytics. |
| 3 | Record continuously while receiving the camera's own events. |
| 4 | Record continuously while analyzing video on the NAS. |
| 5 | Start recording when the camera sends a matching event. |
| 6 | Start recording on a local AI detection. |
| 7 | Record a second viewpoint while the explicitly selected source camera's recording window is active. |
| 8 | Link cameras whether or not they are part of the same device. |
| 9 | Keep a linked camera waiting when its source recording is manually paused. |
| 10 | Pause a linked camera independently without affecting its source recording. |
| 11 | Prevent circular camera links. |
| 12 | Use all camera event types or select specific types as triggers. |
| 13 | End the NAS subscription to camera events when switching to a different event source. |
| 14 | Use Economical mode to connect the recording stream on a trigger without pre-event footage. |
| 15 | Use Balanced mode to keep pre-event footage from the preview stream until recording quality is available, without dropping the covered transition. |
| 16 | Use Full quality mode to keep pre-event footage from the assigned recording stream. |
| 17 | Set the pre-event duration for buffered recording profiles. |
| 18 | Set recording to continue one to five minutes after the last matching activity. |
| 19 | Extend recording with matching activity without notifying again for every signal. |
| 20 | Set a separate quiet interval between alerts for continuous recording with analytics. |
| 21 | See whether a policy is waiting, starting, recording, extending, paused, or encountering a problem. |
| 22 | Opt in to temporary continuous recording during a confirmed event-source failure. |
| 23 | Avoid triggering emergency recording during ordinary quiet periods. |
| 24 | Preserve the active policy and manual pause when updating the application. |
| 25 | Retry saving the AI event that opened an episode after a temporary queue failure without changing its time or snapshot. |
| 26 | Let a matching camera or NAS AI event start or extend a common window for enabled event-based and linked cameras; continuous and scheduled recording keep their own policies. |
| 27 | Set the shared pre-event and post-event durations and apply them together with the mode using the save checkmark. |
| 28 | Choose Scheduled mode for continuous recording on selected days and at selected times, without waiting for a detection. |
| 29 | Open the camera's calendar button to edit weekly recording intervals, including all-day and overnight windows in the NAS time zone. The gear opens AI rules independently. |
| 30 | In Scheduled mode, select camera events or local AI only as an alert source, not as a trigger to start recording. |
| 31 | With a scheduled camera's alert source set, choose whether detections can notify at any time or only inside its recording schedule. |
| 32 | Roll to the next segment at the configured limit even when new activity keeps extending the same episode. |

</details>

#### Local AI and rule editor

<details>

<summary>Show 42 functions</summary>

| No. | Function |
|---:|---|
| 1 | Analyze video on your NAS without cloud inference. |
| 2 | Run analysis on compatible Intel integrated graphics. |
| 3 | Run analysis on the CPU when compatible acceleration is unavailable or disabled. |
| 4 | Detect people. |
| 5 | Detect vehicles. |
| 6 | Detect supported animal classes. |
| 7 | Detect major scene changes separately from object detection. |
| 8 | Trigger on object presence anywhere in the frame. |
| 9 | Trigger on object presence in a selected zone. |
| 10 | Trigger when an object enters a zone. |
| 11 | Trigger when an object leaves a zone. |
| 12 | Trigger when an object remains in a zone for a chosen duration. |
| 13 | Trigger when an object crosses a line. |
| 14 | Choose which crossing direction triggers the rule. |
| 15 | Select the object classes for each rule. |
| 16 | Request a fresh reference frame from the camera. |
| 17 | Save an updated reference frame without changing rules in web and Android, and see it when you reopen the editor. |
| 18 | See a warning when the new view differs and check the lines and zones before saving. |
| 19 | Create multiple rules for one camera. |
| 20 | Name or rename a rule. |
| 21 | Select a rule in the list and edit its geometry. |
| 22 | See all saved outlines when no individual rule is selected. |
| 23 | Draw a polygonal zone. |
| 24 | Draw a line with two points. |
| 25 | Move points on an existing line or zone. |
| 26 | Clear the geometry without deleting the rule. |
| 27 | Delete an individual rule. |
| 28 | Draw exclusion zones that the AI should ignore. |
| 29 | Adjust the detection confidence threshold. |
| 30 | Set the detection confirmation time. |
| 31 | Set the activity release time after an object disappears. |
| 32 | Set the threshold for time spent in a zone. |
| 33 | Schedule a rule by day of the week and time of day. |
| 34 | Open the reference frame fullscreen in the web editor. |
| 35 | Add and edit rules beside the frame without leaving the fullscreen web editor. |
| 36 | Validate lines and zones before saving. |
| 37 | Save or discard rule changes without changing the camera video. |
| 38 | Use one reference frame for a fixed camera across lighting changes. |
| 39 | Apply spatial rules to a moving PTZ lens only when the viewpoint matches. |
| 40 | Show AI outlines in web and Android live views only when there are contours to display. |
| 41 | Let a scene-change rule also trigger when selected object classes appear without a major scene change. |
| 42 | Run a scene-change-only rule without unnecessary object inference; when object classes are selected, continue analyzing them in the same rule. |

</details>

### Storage

#### Disk space and retention rules

<details>

<summary>Show 17 functions</summary>

| No. | Function |
|---:|---|
| 1 | See total capacity, used space, and available space. |
| 2 | See how much disk space KM VMS recordings occupy. |
| 3 | View recording usage by camera. |
| 4 | Check whether the archive is readable and writable. |
| 5 | Set the recording segment length per camera. |
| 6 | Set a retention period for each camera. |
| 7 | Set an archive size limit for each camera. |
| 8 | Edit retention rules for several cameras in one dialog. |
| 9 | Apply the same values to selected cameras. |
| 10 | Save changed rules together with a check for conflicting edits. |
| 11 | Automatically remove the oldest recordings based on age or size limits. |
| 12 | See how many cameras have retention rules and when the rules were last applied. |
| 13 | See which cameras have unmet retention rules. |
| 14 | Opt in to separate low-space protection after confirming its conditions. |
| 15 | Free space on a full volume by removing the oldest eligible recordings. |
| 16 | Suspend recording when critical low space makes it unsafe to write. |
| 17 | Apply retention and space checks as new recordings arrive without repeatedly grouping the whole archive just to find a camera's oldest retained recording. Cleanup rechecks the current rules before deleting files and lets other disks progress when one is full. |

</details>

#### Archive locations and migration

<details>

<summary>Show 34 functions</summary>

| No. | Function |
|---:|---|
| 1 | View the archive roots and their status. |
| 2 | See whether a folder is ready, connecting, read-only, unavailable, or low on space. |
| 3 | Find available archive locations. |
| 4 | Prepare and connect a new archive folder on an eligible volume without switching other cameras. |
| 5 | Choose the archive folder when adding or editing an individual camera. |
| 6 | Keep access to recordings stored in the previous location. |
| 7 | Retire an archive folder even when it is assigned to cameras. |
| 8 | Choose the source and destination for an archive migration. |
| 9 | Prepare a plan to move finalized recordings before any files are moved. |
| 10 | Review the size, contents, and exclusions in the plan. |
| 11 | Start the migration after confirmation. |
| 12 | Monitor the recording migration progress. |
| 13 | Cancel a migration at a safe boundary. |
| 14 | Keep successfully moved files in their new location after cancellation. |
| 15 | Retry an eligible stage of an unfinished migration. |
| 16 | Complete remaining cleanup separately from the finished migration. |
| 17 | Return to an in-progress migration from its operation indicator. |
| 18 | Set archive folders for several cameras in the storage rules table. |
| 19 | Write to multiple ready folders, including folders on different disks, at once. |
| 20 | See the archive folder's NAS path instead of its container path. |
| 21 | Choose whether to move existing footage when changing a camera's archive folder. |
| 22 | Select which cameras' old recordings to move in one confirmation after a batch change. |
| 23 | Pick a replacement folder for cameras assigned to a folder being retired. |
| 24 | Move recordings to the selected replacement before retiring the old folder. |
| 25 | Review and explicitly confirm the recording count when retiring a folder without moving its recordings. |
| 26 | Get a brief completion message after a camera's background archive move finishes. |
| 27 | Opt into recording on another healthy volume if the assigned storage stops accepting writes. |
| 28 | Fail over to the healthy volume with the most free space without changing the camera's saved assignment. |
| 29 | Return to the assigned folder at a segment boundary when that volume is consistently writable again. |
| 30 | Retire a folder without removing its physical volume or files outside the selected archive recordings. |
| 31 | Start KM VMS with a missing archive volume while the accessible archive locations keep working. |
| 32 | Verify a recovered volume's identity before reconnecting it, instead of treating an empty folder at the same path as the archive. |
| 33 | Open recordings seamlessly across the previous and new archive destinations of a camera without selecting a disk in Recordings or Chronology. |
| 34 | Recover an interrupted archive move without dropping files from the catalog or overwriting a destination the operator has changed since the move started. |

</details>

#### Archive integrity and operation history

<details>

<summary>Show 24 functions</summary>

| No. | Function |
|---:|---|
| 1 | Start a background archive integrity scan. |
| 2 | Monitor scan progress and the number of findings. |
| 3 | Close the scan dialog without stopping the scan. |
| 4 | Stop the scan and view its partial results. |
| 5 | Find recording entries whose files are missing. |
| 6 | Identify unfinished recordings. |
| 7 | Find unreadable files. |
| 8 | Find files not matched to the recording catalog. |
| 9 | See when scan results are stale. |
| 10 | Filter findings by camera, issue type, date, location, and state. |
| 11 | Search findings by camera or filename. |
| 12 | Select specific findings or all matching findings. |
| 13 | Recheck selected recordings without deleting them. |
| 14 | Repair recording status or catalog metadata when a safe repair is available. |
| 15 | Acknowledge a finding while keeping the file on disk. |
| 16 | Delete selected problematic files only after verification and confirmation. |
| 17 | Apply actions to a batch of selected findings. |
| 18 | See the result of each action, including skipped items. |
| 19 | View the archive operation history. |
| 20 | Filter the history by time range, action, and outcome. |
| 21 | View a summary of space freed and files removed. |
| 22 | Distinguish a past failed attempt from a problem that still needs attention. |
| 23 | Open the relevant scan or migration from the operation history. |
| 24 | Resume persisted background archive operations after interruption, and avoid continuous write polling while the task queue is empty. |

</details>

### Camera events and notifications

<details>

<summary>Show 74 functions</summary>

| No. | Function |
|---:|---|
| 1 | Receive events from a compatible camera through an ONVIF subscription. |
| 2 | Recognize camera-reported motion. |
| 3 | Recognize camera-reported person detections. |
| 4 | Recognize camera-reported vehicle detections. |
| 5 | Recognize camera-reported animal detections. |
| 6 | Recognize zone intrusion events. |
| 7 | Recognize line crossing events. |
| 8 | Recognize loitering events. |
| 9 | Recognize camera-reported tampering. |
| 10 | Recognize camera-reported sound. |
| 11 | Recognize wrong-direction events. |
| 12 | Receive smoke or flame events when the camera reports them. |
| 13 | Separate camera service messages from user-relevant events. |
| 14 | Show a device-level event without assigning it to a lens when the device does not identify one. |
| 15 | Use the receipt time when the camera's timestamp cannot be verified. |
| 16 | Keep one history for camera events and local AI detections. |
| 17 | Open an episode on the first accepted event without waiting for a recording file. |
| 18 | Extend the same camera's episode with matching activity, without new history rows, pushes, or unread increments. |
| 19 | Allow a new alert when matching activity arrives after the configured quiet interval. |
| 20 | Filter event history by camera. |
| 21 | Filter event history by event type. |
| 22 | Filter event history by time range. |
| 23 | Show only unread events. |
| 24 | Filter web event history by source: all, camera events, or NAS AI. |
| 25 | Choose an AI rule from the selected camera and period or filter by condition. |
| 26 | Open the available frame for either event source from web or Android history. |
| 27 | Review the rule and detected object details. |
| 28 | Mark or unmark an AI event as a false positive without retraining the model. |
| 29 | Open the relevant camera's live view directly from an event. |
| 30 | Start available footage in Chronology around the event time without a separate Play click. |
| 31 | Distinguish a segment still being written from a missing recording. |
| 32 | Let an operator, administrator or owner mark an event as read for the whole NAS; viewers can open its snapshot and Live without acknowledging it. |
| 33 | Mark selected events as read for everyone. |
| 34 | Mark retained events as read for everyone without affecting newly arrived events. |
| 35 | Select all results matching a filter, not just the current page. |
| 36 | Exclude individual rows from a bulk selection. |
| 37 | Keep newly arrived events out of an existing bulk selection. |
| 38 | Delete selected events from shared history if authorized. |
| 39 | Clear shared event history through a separate confirmed action. |
| 40 | Keep recordings when deleting event history. |
| 41 | Enable or disable personal notifications independently of event reception on the NAS. |
| 42 | Choose which cameras can send alerts to each user. |
| 43 | Set a common notification schedule. |
| 44 | Set a separate notification schedule per camera. |
| 45 | Set an overnight schedule that crosses midnight. |
| 46 | Mute personal alerts without changing the shared event state or video. |
| 47 | See a shared unread count in web, Android and the widget regardless of personal alert settings. |
| 48 | Receive alerts while the web app is open. Critical notifications are queued ahead of ordinary motion alerts. |
| 49 | Receive background alerts through the bundled UnifiedPush delivery option on phones with Google Play services, or a compatible installed distributor. |
| 50 | Enable or disable delivery to a specific phone only. |
| 51 | Send a test notification to the phone. |
| 52 | The NAS waits up to two seconds for an in-progress photo. Android shows the received alert without waiting for a download. A late photo updates the same active card without sounding again or reopening a dismissed card. |
| 53 | Open Live or Recording from separate buttons on the notification. |
| 54 | Tap a notification to open Live for an event under an hour old, or check archive availability for an older one. |
| 55 | Update the widget's unread count without posting a separate visible notification. |
| 56 | Give a PTZ camera time to turn before taking the snapshot when a NAS AI scene change opens the episode. |
| 57 | Automatically acknowledge an event when an authorized operator opens its snapshot, Live or archive playback from the event. |
| 58 | Retry push delivery after a temporary DNS failure without disabling notifications for the phone. A delayed retry, unread-counter update or silent photo update does not hold up newer events. Delivery to different phones can run in parallel. |
| 59 | Recover an incorrectly disabled registration when opening Android, without overriding a user's decision to turn notifications off. |
| 60 | Choose between a compact event history and large photos in web or Android; the view choice is remembered. On the web, the window uses the same height and the Live and Recording buttons keep their positions. |
| 61 | Filter Android event history by one calendar day or a custom date range. |
| 62 | Browse the web photo feed newest first and filter by date, camera, event type, and source. Deleted cameras with retained recordings are in their own group. |
| 63 | Load available snapshots while browsing without marking those events as read. |
| 64 | See the event time before the date, with seconds hidden in list and feed captions. |
| 65 | Dismiss a web feed filter by clicking outside it without cancelling the action you clicked. |
| 66 | See a temporary warning if a feed or recording cannot load, without shifting the event cards. |
| 67 | Keep an event and its snapshot in history after footage or the camera itself is removed with history retained; removing the event also removes access to its snapshot. |
| 68 | Tie an event's archive action to its camera and recording episode; when Economical recording starts late, don't substitute unrelated footage. |
| 69 | Update the same Android notification when its snapshot becomes available, without a second alert or reopening a notification already dismissed. |
| 70 | Keep individual delivery schedules separate from the NAS-wide read status and unread badge. |
| 71 | Keep ordinary events from cameras visible in Live without a popup in that client, including during PTZ control and buffering. History, unread status and critical alerts are unchanged. |
| 72 | Account for a camera’s clock offset before checking ONVIF event freshness. For fresh events without a reliable camera timestamp, use NAS receipt time. Use the same time for fast snapshots and archive recovery, and reuse incoming video when available. The Recorder verifies actual frame timestamps before returning a buffered segment. |
| 73 | Receive ordinary alerts up to 10 minutes old individually. Older ones go into one silent summary linked to history. Fire and tampering alerts remain separate. |
| 74 | Add photos to active Android alerts over LAN or VPN when the NAS is reachable even without Android internet validation. |

</details>

### Clips

<details>

<summary>Show 27 functions</summary>

| No. | Function |
|---:|---|
| 1 | Create a clip from Recordings. |
| 2 | Create a clip from Chronology. |
| 3 | Create a separate clip from available footage for an AI event. |
| 4 | Select a camera, including a removed camera with retained footage. |
| 5 | Set the start and end of the clip. |
| 6 | Enter a clip title or an export reason where the form offers it. |
| 7 | Select a period of up to 24 elapsed hours, using the NAS time zone. |
| 8 | Preview the requested duration, available footage, gaps, and estimated size. |
| 9 | Distinguish an empty interval from a source or storage error. |
| 10 | Close the window while the NAS processes clips one at a time in the background. |
| 11 | Cancel an active export or retry an interrupted or failed job without duplicating it. |
| 12 | See a completed clip's size, duration, and time range. |
| 13 | Download the finished clip separately from the original recordings. |
| 14 | Download a clip manifest with the selected period, source episodes and output offsets, excluded gaps, and checksum. |
| 15 | Keep the completed clip separately from its source files. |
| 16 | Delete the clip and its manifest without deleting the originals. |
| 17 | Export precise in-segment ranges, re-encoding the edges when necessary instead of shifting the requested start to a previous keyframe. |
| 18 | Join compatible complete segments without unnecessary intermediate copies; keep the full processing path for incompatible parts. |
| 19 | Reuse export verification only while the clip file is unchanged; verify again on a different file version. |
| 20 | Get an in-app notice when a clip is ready and open that exact clip in the results. Ready notices are scoped to the current account and no longer require server polling. |
| 21 | Preview an interval across the timeline; temporarily bring selected tracks to the top without seeking or changing the workspace. |
| 22 | Play a clip with gaps removed and use MKV chapters to find the start of each separated episode. |
| 23 | In web or Android Chronology, select any subset of the displayed cameras, or select all. |
| 24 | Preview available duration and size per camera; skip cameras without footage and report unavailable sources separately. |
| 25 | Download one uncompressed ZIP with individual MP4s, an offline synchronized timeline, per-camera coverage, and checksums. Use its fullscreen workspace with independently hideable camera and timeline panels. A fullscreen camera plays independently; returning to the grid restores group synchronization. |
| 26 | See the exact 24-hour limit; dates and times outside the range are unavailable in the web picker, and a later manual entry is adjusted to the limit. |
| 27 | Save the ZIP to Android Downloads and return to it from the saved clips list. |

</details>

### System Health

<details>

<summary>Show 23 functions</summary>

| No. | Function |
|---:|---|
| 1 | See overall system health, active issues, and affected cameras counted once each. |
| 2 | Review camera health separately from recording health. |
| 3 | See whether video is actually being recorded, not just whether recording is enabled. |
| 4 | Distinguish manual pause, waiting for an event, and a recording failure. |
| 5 | See the status of active live streams. |
| 6 | Treat an idle live view with no viewers as normal. |
| 7 | Review storage accessibility problems. |
| 8 | See which retention rules could not be fulfilled. |
| 9 | Distinguish old file findings from current recording failures. |
| 10 | See when event reception fails on a camera confirmed to be reachable. |
| 11 | See when local AI analysis fails. |
| 12 | See whether the camera continues recording during an analysis or subscription failure. |
| 13 | See whether emergency recording is active. |
| 14 | See the next scheduled attempt to restore the event source. |
| 15 | Request another recovery attempt when available. |
| 16 | Jump from an issue to the relevant view. A subscription issue opens the camera's row in AI & Recording. |
| 17 | Distinguish last-known data from a fresh health check. |
| 18 | Automatically recover usable unfinished recordings after an interruption or sudden NAS restart. |
| 19 | See when only the event endpoint fails to respond and the camera's video reachability is unconfirmed. |
| 20 | See unreachable cameras grouped in one warning instead of separate subscription failures. |
| 21 | Count active issues and affected cameras separately, without counting one camera twice when it has multiple issues. |
| 22 | Keep an intentionally disabled camera out of event-subscription warnings while leaving manual Live available. |
| 23 | Open the relevant AI & Recording settings for a confirmed event-source issue rather than the ordinary camera connection form. |

</details>

### Home, settings, users, and roles

<details>

<summary>Show 28 functions</summary>

| No. | Function |
|---:|---|
| 1 | Open the main workspaces from the Home screen. |
| 2 | Open System Health from web navigation or the first Android settings screen. |
| 3 | Show navigation items appropriate to the user's permissions. |
| 4 | Switch the interface between Russian, English, and Simplified Chinese. |
| 5 | Change the time zone used to display archives and events. |
| 6 | Change the format of new recordings to MKV or MP4. |
| 7 | View how and when a new recording format is being applied. |
| 8 | Change the NAS-wide live mode from the web or Android app with the required permissions. |
| 9 | Check hardware acceleration availability on the server. |
| 10 | Rescan hardware capabilities after an environment change. |
| 11 | Choose an available acceleration mode or run on the CPU. |
| 12 | Sign in with an individual account. |
| 13 | Choose to stay signed in to the web app until the end of the NAS system day. |
| 14 | Sign out and revoke that server session without signing out other devices. Android needs a connection to the NAS to complete server-side revocation. |
| 15 | View the user list. |
| 16 | Create a user with an individual sign-in. |
| 17 | Change a user's display name. |
| 18 | Change sign-in credentials within the allowed permissions. |
| 19 | Assign owner, administrator, operator, or viewer roles under the system's rules. |
| 20 | Disable or reactivate an account. |
| 21 | Delete an account after confirmation. |
| 22 | Manage users and roles from the phone under the same server-enforced rules. |
| 23 | Enforce permissions on the server for viewing, management, export, and deletion. |
| 24 | Prevent changes that would leave the system without a valid owner. |
| 25 | Require a new sign-in after changing your own credentials. |
| 26 | Protect web sessions with HttpOnly cookies; use Secure cookies on HTTPS, without changing normal Android sign-in. |
| 27 | Revoke a specific account's active sessions and media access when credentials change or the account is disabled. Revoke delivery to old mobile registrations as well. |
| 28 | Use an explicitly trusted HTTPS reverse proxy when remote access needs the verified client address; keep sign-in limits in force. |

</details>

### Security Journal

<details>

<summary>Show 11 functions</summary>

| No. | Function |
|---:|---|
| 1 | View administrative events separately from camera events. |
| 2 | See each action's time, type, and severity. |
| 3 | See who initiated the action and what it affected. |
| 4 | Filter the journal by category and severity. |
| 5 | Filter the journal by time range. |
| 6 | Filter by actor or target. |
| 7 | Search the security journal. |
| 8 | Open the journal using a link with supported filters. |
| 9 | Expand an event's safe details. |
| 10 | Load older journal entries in batches. |
| 11 | Retain administrative audit records when camera history is cleared. |

</details>

### Backups and recovery

<details>

<summary>Show 18 functions</summary>

| No. | Function |
|---:|---|
| 1 | Manually create a backup of the database and settings. |
| 2 | List available backups. |
| 3 | See a backup's date, size, status, and schema version. |
| 4 | Verify that the backup files exist and are intact. |
| 5 | Check backup compatibility with the current application version. |
| 6 | Automatically test a new manual backup by restoring it to a temporary database. Android reuses the result on supported servers rather than repeating the restore. |
| 7 | Manually run a trial restore of an existing backup. |
| 8 | See the result and time of the last check. The web app shows the current step while creating and verifying the backup. A space check precedes trial recovery. |
| 9 | Distinguish an untested backup from an incomplete or incompatible one. |
| 10 | Create, verify, and delete backups from the phone within your permissions. |
| 11 | Delete one backup without touching the live database or footage. |
| 12 | Preflight the selected backup for a live database restore. |
| 13 | Restore the live database from a verified backup through web Maintenance. |
| 14 | Create a safety backup of the current database before replacing it. |
| 15 | Monitor restore stages and service restarts. |
| 16 | Verify the schema and administrator access after the restore. |
| 17 | Restore the original database from its safety backup after a failure when rollback is available. |
| 18 | Restore settings and metadata without replacing the video archive files. Background cleanup waits until recovery or rollback is confirmed. Unread badges start a new sequence. |

</details>

### NAS updates and maintenance

<details>

<summary>Show 22 functions</summary>

| No. | Function |
|---:|---|
| 1 | See the installed NAS version and release description. |
| 2 | Check for an official NAS update from the web app. The web and Android apps can reconnect to a slow check without submitting another request to start it. |
| 3 | Automatically check for an update when opening the NAS Updates screen on Android. |
| 4 | See the available release and its changelog. |
| 5 | See why an update is currently blocked. |
| 6 | Confirm an update from the web app or a phone. |
| 7 | Verify prerequisites and release authenticity before applying an update. |
| 8 | Create and verify a pre-update database backup automatically when required by the managed update. |
| 9 | Apply managed database schema migrations when changing versions. |
| 10 | See the current operation: downloading, verifying, building, preparing the database, or starting services. |
| 11 | See completed stages and elapsed time. |
| 12 | Manually request the status of an update. Android also keeps checking an active NAS update while its screen is open, including after a short interruption. |
| 13 | Recover the operation view after reconnecting to the NAS. |
| 14 | Verify the services and installed version after applying the update. |
| 15 | Restore the previous installation after an unsuccessful update when rollback is available. |
| 16 | See database status, schema status, and maintenance readiness. |
| 17 | Preview a supported migration without executing it. |
| 18 | Apply an available migration through managed maintenance after confirmation. |
| 19 | Download a maintenance report for troubleshooting. |
| 20 | Review an update plan with the official command-line helper without applying it. |
| 21 | Use the pinned ready-image set for a release that declares it, without building the NAS application images or contacting PyPI on that NAS. |
| 22 | Resolve the image set from the release manifest automatically for the NAS architecture; Intel and AMD share the x86-64 set. |

</details>

### Android: servers, app updates, and widgets

<details>

<summary>Show 36 functions</summary>

| No. | Function |
|---:|---|
| 1 | Use the native client on Android 8.0 or later. |
| 2 | Give a saved NAS connection a name of your choice. |
| 3 | Enter a local address in `IP:port` form. |
| 4 | Connect over HTTPS with normal certificate validation. |
| 5 | Connect over HTTP after acknowledging the unencrypted connection warning. |
| 6 | Save multiple servers with separate sessions. |
| 7 | Switch NAS connections without re-entering credentials while the saved sign-in remains valid. |
| 8 | Keep saved sign-in data in protected Android storage. |
| 9 | Sign out of the active account. |
| 10 | Remove an individual saved connection from the phone. The app attempts to stop push delivery and sign out even when the profile was not opened. A warning indicates unconfirmed server removal. |
| 11 | Choose the app language independently of the NAS language. |
| 12 | Offer notification setup after the first sign-in to a NAS. |
| 13 | Remember the delivery choice separately for each connection. |
| 14 | Download the official APK from the NAS web Settings. |
| 15 | Check for an app update the first time the app opens on a new day. |
| 16 | Check for an app update manually. |
| 17 | See measured APK download progress. |
| 18 | See a separate verification stage after the APK downloads. |
| 19 | Verify the APK size, hash, package, version, and certificate before installation. |
| 20 | Hand the verified APK to the Android installer for confirmation. |
| 21 | Preserve connections and app settings during a normal APK update. |
| 22 | Add a widget from app settings or the launcher widget menu. |
| 23 | Choose which NAS and account the widget is bound to. |
| 24 | Use a 2×1 widget with controls for notifications, Live, and event history, with the server name below. |
| 25 | Open personal notification settings by tapping the widget's bell. See configured alert hours regardless of whether events come from the camera or NAS AI. |
| 26 | Mute alerts from individual cameras on the home screen. |
| 27 | Keep your personal schedule in effect when changing camera notification settings from the widget. |
| 28 | Open Live for the chosen NAS from the widget. |
| 29 | See the unread count on the 2×1 widget, shown as 99+ above 99. |
| 30 | Open event history by tapping the count. |
| 31 | Distinguish an unavailable count from a real zero. |
| 32 | Open release notes from an icon beside the installed or available NAS version in Android. |
| 33 | Open release notes for the installed or available APK from its version panel. |
| 34 | See which push distributor is active; show a selector only if an actual alternative is available. |
| 35 | Switch to an available push distributor without resetting the existing per-NAS opt-in settings. |
| 36 | Open the available AI & Recording diagnostics by tapping the status on a camera card. |

</details>

### Support and diagnostics

<details>

<summary>Show 15 functions</summary>

| No. | Function |
|---:|---|
| 1 | Manually create a NAS diagnostics archive from the web app. |
| 2 | Choose the normal or extended log time range. |
| 3 | Add a problem description to a server report. |
| 4 | Download the ZIP for local review without sending it to support. |
| 5 | Send a server report directly after giving explicit consent. |
| 6 | Receive a report number once delivery is confirmed. |
| 7 | Retry delivery without duplicating an already accepted report. |
| 8 | Redact known secret fields and exclude video recordings from server reports. |
| 9 | Keep a separate, bounded diagnostics log for the Android app. |
| 10 | Log notification registration and receipt, plus connection, download, decoding and attachment stages for alert photos. |
| 11 | Add a comment and approximate issue time to an Android report. |
| 12 | Send Android diagnostics directly without creating a ZIP on the phone. |
| 13 | Receive a report number for the separate Android submission. |
| 14 | Keep phone and NAS diagnostics separate so their issues can be investigated independently. |
| 15 | Gather only bounded portions of known KM VMS logs without walking the video archive or unrelated system folders. |

</details>
