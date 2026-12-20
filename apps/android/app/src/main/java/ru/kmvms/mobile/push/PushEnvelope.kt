package ru.kmvms.mobile.push

import org.json.JSONObject
import ru.kmvms.mobile.events.CameraEventKind
import ru.kmvms.mobile.events.AiEventCondition
import java.time.Instant
import java.time.OffsetDateTime
import java.util.UUID

/** A push can display text, not carry a credential, media address or command. */
data class PushEnvelope(val eventId: String, val cameraId: Long?, val cameraName: String,
    val kind: CameraEventKind, val occurred: Instant, val test: Boolean = false, val objects: Set<CameraEventKind> = emptySet(),
    val aiCondition: AiEventCondition? = null, val preview: Boolean = false,
    val previewReady: Boolean? = null, val previewUpdate: Boolean = false) {
    companion object {
        fun parse(bytes: ByteArray): PushEnvelope {
            require(bytes.size in 1..3000)
            val value = JSONObject(bytes.toString(Charsets.UTF_8))
            require(value.getInt("v") == 1)
            val test = value.getString("type") == "delivery_test"
            require(test || value.getString("type") == "camera_event")
            val id = value.getString("event_id")
            require(id.length == 36 && UUID.fromString(id).toString() == id.lowercase())
            val cameraId = if (!value.has("camera_id") || value.isNull("camera_id")) null else value.getLong("camera_id").also { require(it > 0) }
            val name = value.optString("camera_name").take(160).filterNot(Char::isISOControl)
            val classes = value.optJSONArray("objects")
            val objects = if (classes == null) emptySet() else (0 until minOf(3, classes.length())).map {
                CameraEventKind.parse(classes.optString(it)) }.filter { it in setOf(CameraEventKind.PERSON, CameraEventKind.VEHICLE, CameraEventKind.ANIMAL) }.toSet()
            return PushEnvelope(id, cameraId, name, CameraEventKind.parse(value.optString("kind")),
                // Android 8–12 Instant.parse rejects offsets accepted by newer
                // Android/JDKs. Accept both current UTC-Z and older NAS +00:00.
                OffsetDateTime.parse(value.getString("occurred_at")).toInstant(), test, objects,
                AiEventCondition.parse(value.optString("ai_condition")),
                !test && cameraId != null && value.optBoolean("preview"),
                value.opt("preview_ready") as? Boolean,
                !test && cameraId != null && value.opt("preview_update") == true)
        }
    }
}

/** A ready signal carries just the event identity. It never creates a notification. */
internal fun snapshotReadyId(bytes: ByteArray): String? = runCatching {
    require(bytes.size in 1..3000)
    val value = JSONObject(bytes.toString(Charsets.UTF_8))
    require(value.getInt("v") == 1 && value.getString("type") == "snapshot_ready")
    val id = value.getString("event_id")
    require(id.length == 36 && UUID.fromString(id).toString() == id.lowercase())
    id
}.getOrNull()

internal fun PushEnvelope.isOverdue(now: Instant): Boolean =
    !test && kind != CameraEventKind.FIRE && kind != CameraEventKind.TAMPER &&
        occurred.isBefore(now.minusSeconds(600))

/** A server may summarise expired alerts, but cannot specify their text or target. */
internal fun missedEventIds(bytes: ByteArray): Set<String>? = runCatching {
    require(bytes.size in 1..3000)
    val value = JSONObject(bytes.toString(Charsets.UTF_8))
    require(value.getInt("v") == 1 && value.getString("type") == "missed_events")
    val ids = value.getJSONArray("event_ids")
    require(ids.length() in 1..48)
    (0 until ids.length()).map {
        val id = ids.getString(it)
        require(id.length == 36 && UUID.fromString(id).toString() == id.lowercase())
        id.lowercase()
    }.toSet()
}.getOrNull()
