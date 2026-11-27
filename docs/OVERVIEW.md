# FrameBastion — KM VMS: product overview

FrameBastion is a source-available video management system and network video recorder for RTSP and ONVIF IP cameras. It runs on a NAS or Linux server with Docker. The web application and native Android client connect to your own server; local recording and AI don't need a camera vendor's cloud.

## Record the angles and time periods you need

Choose continuous recording, weekly schedules, camera events, or local AI. Recording by schedule writes video throughout selected hours, even without detections. Separately choose whether camera or AI alerts follow those hours. Link cameras to a source or let a detection open a shared event recording window for multiple angles. Buffered profiles can preserve the lead-in instead of starting the video at the detection.

## Find what happened quickly

Events from compatible ONVIF cameras and local NAS AI can include a photo. Local rules can react to people, vehicles, supported animals, lines, zones, or a major scene change. Filter by time, camera, type, or source. Open the matching recording with up to five seconds of available lead-in, or add its viewpoint to synchronized Chronology. Removing the video does not remove its event or photo. Export a clip without modifying the original recordings.

## Watch and control your cameras

Use up to 16 camera views in web Live or Chronology. Choose an equal grid or fit tiles to their actual frame proportions, prioritize one camera, and save the two workspaces separately. Switch streams, use compatible PTZ and presets, or talk through a supported camera from Android. Camera-specific features depend on the device and firmware.

## Keep the archive on your infrastructure

Assign cameras to different folders or disks. Recordings from those locations appear together without selecting a disk at playback. Background moves, per-camera retention, integrity checks, and optional recording failover help manage the archive. The NAS time zone controls the visible calendar, while the archive uses UTC internally to select the correct footage.

## Use your phone without keeping the web app open

Save multiple NAS profiles in Android. See camera events, use background UnifiedPush alerts and the 2×1 widget, watch Live or Chronology, and download original recordings to the phone. The NAS shares the read state across operators, administrators, and owners; viewers can open authorized views without marking an alert handled for others.

The project has been tested on Intel platforms, Intel integrated graphics, and ARM64 in an emulator. Intel and AMD x86-64 use the same image set; ARM64 uses a separate set within the same release. See the [installation guide](INSTALL.md) and the [expandable feature map](../README.md#complete-feature-map) for details.

**Source-available under the [KM VMS Own Use License 1.0](../LICENSE).** [Third-party terms and notices](../THIRD_PARTY_NOTICES.md) apply separately.
