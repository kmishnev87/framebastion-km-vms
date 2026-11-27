package ru.kmvms.mobile.events

import ru.kmvms.mobile.chronology.ChronologyApi
import ru.kmvms.mobile.chronology.TimelineLookup
import ru.kmvms.mobile.core.ArchiveAvailability
import ru.kmvms.mobile.core.EventAction
import ru.kmvms.mobile.core.EventDestination
import ru.kmvms.mobile.core.eventDestination
import ru.kmvms.mobile.core.notificationEventAction
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.NasException
import org.json.JSONObject
import java.time.Instant
import java.time.ZoneId
import java.util.UUID

data class MobileVideoRequest(val cameraId: Long, val cameraName: String, val archiveTime: Long? = null,
                              val key: String = UUID.randomUUID().toString(), val singleCamera: Boolean = false,
                              val returnToEvents: Boolean = false, val archivePlaybackRef: String? = null)
data class EventVideoResult(val request: MobileVideoRequest?, val liveFallback: Boolean = false,
                            val archiveState: EventArchiveState? = null)

/** Navigation uses typed NAS identities, never a server-provided arbitrary URL. */
class EventVideoNavigation(private val api: NasApi) {
    suspend fun open(event: CameraEvent, action: EventAction, zone: ZoneId, now: Instant = Instant.now(),
                     fromPush: Boolean = false): EventVideoResult {
        val id = event.cameraId?.takeIf { it > 0 && !event.ambiguous } ?: return EventVideoResult(null)
        val chosen = if (fromPush) notificationEventAction(action, event.occurred, now) else action
        if (eventDestination(chosen, event.occurred, now, ArchiveAvailability.UNKNOWN) == EventDestination.Live) {
            val result = live(event, id)
            return if (fromPush) result.copy(request = result.request?.copy(singleCamera = true)) else result
        }
        val evidence = try {
            EventsApi(api).evidence(event, zone)
        } catch (error: NasException) {
            if (error.httpStatus != 404) throw error
            null
        }
        evidence?.start?.let { return EventVideoResult(MobileVideoRequest(id, event.camera, it.toEpochMilli(),
            archivePlaybackRef = evidence.playbackRef)) }
        if (event.ai == null && evidence?.sharedTarget != true &&
            (evidence == null || evidence.state == EventArchiveState.UNAVAILABLE)) {
            // Old NAS releases have no shared resolver. Fall back only to a
            // file proven to cover the event, never to the next available file.
            val at = event.occurred.toEpochMilli()
            val source = (ChronologyApi(api).resolve(id, at) as? TimelineLookup.Video)?.source
            if (source != null) return EventVideoResult(MobileVideoRequest(id, event.camera,
                maxOf(event.occurred.minusSeconds(5).toEpochMilli(), source.start)))
        }
        return EventVideoResult(null, archiveState = evidence?.state ?: EventArchiveState.UNAVAILABLE)
    }

    private suspend fun live(event: CameraEvent, cameraId: Long): EventVideoResult {
        val target = api.json("api/camera-events/${event.id}/target?mode=live") as JSONObject
        require(target.getLong("camera_id") == cameraId)
        return EventVideoResult(MobileVideoRequest(cameraId, event.camera, returnToEvents = true))
    }
}
