package ru.kmvms.mobile.events

import org.json.JSONArray
import org.json.JSONObject
import ru.kmvms.mobile.archive.encode
import ru.kmvms.mobile.archive.parseTime
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.widget.WidgetUnread
import java.time.Instant
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.ZoneOffset
import java.util.UUID

enum class CameraEventKind(val code: String) {
    MOTION("motion"), PERSON("person"), VEHICLE("vehicle"), ANIMAL("animal"),
    INTRUSION("intrusion"), LINE_CROSSING("line_crossing"), LOITERING("loitering"),
    TAMPER("tamper"), AUDIO("audio"), WRONG_DIRECTION("wrong_direction"), FIRE("fire"), OTHER("other");
    companion object {
        fun parse(value: String) = entries.firstOrNull { it.code == value } ?: OTHER
        val useful: Set<CameraEventKind> get() = entries.filter { it != OTHER }.toSet()
    }
}

enum class AiEventCondition(val code: String) {
    PRESENCE("presence"), ENTER("enter"), EXIT("exit"), CROSSING("crossing"), DWELL("dwell"), SCENE("scene");
    companion object { fun parse(value: String) = entries.firstOrNull { it.code == value } }
}

data class AiEvent(val condition: AiEventCondition?, val ruleName: String, val snapshot: Boolean, val falsePositive: Boolean, val scope: String = "frame") {
    companion object {
        fun from(value: JSONObject) = AiEvent(AiEventCondition.parse(value.optString("condition")),
            value.optString("rule_name").take(48), value.optBoolean("snapshot_available"), value.optBoolean("false_positive"),
            value.optString("scope", "frame"))
    }
}

data class EventClip(val cameraId: Long, val start: OffsetDateTime, val end: OffsetDateTime)
enum class EventArchiveState { READY, PENDING, UNAVAILABLE, FORBIDDEN, DELETED, STORAGE_UNAVAILABLE }
data class EventEvidence(val event: CameraEvent, val state: EventArchiveState, val start: Instant?, val clip: EventClip?,
                         val sharedTarget: Boolean = false, val playbackRef: String? = null)

data class CameraEvent(
    val id: String, val cameraId: Long?, val camera: String, val kind: CameraEventKind,
    val objects: Set<CameraEventKind>, val occurred: Instant, val read: Boolean,
    val ambiguous: Boolean, val uncertainClock: Boolean, val ai: AiEvent? = null,
    val snapshotAvailable: Boolean = ai?.snapshot == true,
) {
    companion object {
        fun from(value: JSONObject, zone: ZoneId): CameraEvent {
            val classes = value.optJSONArray("object_kinds")
            return CameraEvent(validEventId(value.getString("id")),
                if (value.has("camera_id") && !value.isNull("camera_id")) value.getLong("camera_id") else null,
                value.optString("camera_name"), CameraEventKind.parse(value.optString("kind")),
                (if (classes != null) (0 until classes.length()).map { CameraEventKind.parse(classes.optString(it)) }
                    else listOf(CameraEventKind.parse(value.optString("object_kind"))))
                    .filter { it in setOf(CameraEventKind.PERSON, CameraEventKind.VEHICLE, CameraEventKind.ANIMAL) }.toSet(),
                parseTime(value.getString("occurred_at"), zone) ?: throw IllegalArgumentException("event_time_invalid"),
                value.optBoolean("read"), value.optBoolean("source_ambiguous"), value.optBoolean("clock_uncertain"),
                value.optJSONObject("ai")?.let(AiEvent::from),
                value.optBoolean("snapshot_available", value.optJSONObject("ai")?.optBoolean("snapshot_available") == true))
        }
    }
}

data class EventFilter(val cameraId: Long? = null, val kind: CameraEventKind? = null, val days: Int = 7, val unread: Boolean = false,
    val source: String = "", val rule: String = "", val condition: AiEventCondition? = null,
    val dateFrom: LocalDate? = null, val dateTo: LocalDate? = null) {
    fun dateBounds(): Pair<String, String>? {
        val start = dateFrom ?: return null
        val end = dateTo ?: start
        require(!end.isBefore(start))
        // Naive calendar dates are interpreted in the NAS timezone, not the phone's.
        return "${start}T00:00:00" to "${end}T23:59:59.999999"
    }
}
data class EventPage(val items: List<CameraEvent>, val total: Int, val offset: Int, val more: Boolean,
                     val unread: Int, val cursor: String?, val historyCount: Int, val zone: ZoneId,
                     val since: String = Instant.EPOCH.toString(), val selectionId: String? = null,
                     val visibleIds: Set<String> = emptySet(), val unreadBadge: WidgetUnread? = null)
data class EventSelection(val id: String, val count: Int, val since: String,
                          val visibleIds: Set<String>, val excluded: Set<String> = emptySet()) {
    val selectedCount get() = (count-excluded.size).coerceAtLeast(0)
    fun contains(id: String) = id in visibleIds && id !in excluded
}
data class EventCamera(val id: Long, val name: String, val receiving: Boolean, val protocol: String = "onvif")
data class EventHours(val startMinute: Int, val endMinute: Int) {
    init { require(startMinute in 0..1439 && endMinute in 0..1439) }
    fun json() = JSONObject().put("start_minute", startMinute).put("end_minute", endMinute)
}
data class EventPreferences(val notifications: Boolean = true, val cameraIds: Set<Long>? = null,
    val kinds: Set<CameraEventKind>? = null, val hoursEnabled: Boolean = false, val startMinute: Int = 0, val endMinute: Int = 0,
    val perCameraHours: Boolean = false, val cameraSchedules: Map<Long, EventHours> = emptyMap()) {
    fun hoursFor(cameraId: Long) = cameraSchedules[cameraId] ?: EventHours(startMinute, endMinute)
    fun json() = JSONObject().put("notifications", notifications)
        .put("camera_ids", cameraIds?.let { JSONArray(it.toList()) } ?: JSONObject.NULL)
        .put("kinds", kinds?.let { JSONArray(it.map(CameraEventKind::code)) } ?: JSONObject.NULL)
        .put("hours_enabled", hoursEnabled).put("start_minute", startMinute).put("end_minute", endMinute)
        .put("schedule_mode", if (perCameraHours) "per_camera" else "all")
        .put("camera_schedules", JSONObject().also { result -> cameraSchedules.forEach { (id, hours) -> result.put(id.toString(), hours.json()) } })
    companion object {
        fun from(value: JSONObject): EventPreferences {
            val ids = value.optJSONArray("camera_ids")
            val kinds = value.optJSONArray("kinds")
            val schedules = value.optJSONObject("camera_schedules")
            val hours = schedules?.keys()?.asSequence()?.associate { key ->
                val id = key.toLong().also { require(it in 1..Int.MAX_VALUE.toLong()) }
                val range = schedules.getJSONObject(key)
                id to EventHours(range.getInt("start_minute"), range.getInt("end_minute"))
            }.orEmpty()
            return EventPreferences(value.optBoolean("notifications", true),
                ids?.let { (0 until it.length()).map(it::getLong).toSet() },
                kinds?.let { (0 until it.length()).map { index -> CameraEventKind.parse(it.getString(index)) }.toSet() },
                value.optBoolean("hours_enabled"), value.optInt("start_minute"), value.optInt("end_minute"),
                value.optString("schedule_mode") == "per_camera", hours)
        }
    }
}

data class EventDeletion(val ids: Set<String>? = null, val count: Int,
                         val snapshot: EventSelection? = null) {
    init { require((ids == null) != (snapshot == null)) }
}

class EventsApi(val api: NasApi) {
    suspend fun single(id: String): Pair<CameraEvent, ZoneId> {
        val body = api.json("api/mobile/push/events/${validEventId(id)}") as JSONObject
        val zone = ZoneId.of(body.getString("timezone"))
        return CameraEvent.from(body.getJSONObject("event"), zone) to zone
    }
    suspend fun evidence(event: CameraEvent, zone: ZoneId): EventEvidence {
        val body = api.json("api/camera-events/${validEventId(event.id)}/evidence") as JSONObject
        val updated = CameraEvent.from(body.getJSONObject("event"), zone)
        require(updated.id == event.id && updated.cameraId == event.cameraId &&
            (updated.ai != null) == (event.ai != null))
        val archive = body.getJSONObject("archive")
        val shared = body.optInt("archive_target_version") >= 1
        val state = EventArchiveState.entries.find { it.name.equals(archive.optString("state"), ignoreCase = true) } ?: EventArchiveState.UNAVAILABLE
        if (state != EventArchiveState.READY) return EventEvidence(updated, state, null, null, shared)
        require(archive.getLong("camera_id") == event.cameraId)
        val start = OffsetDateTime.parse(archive.getString("timestamp_utc")).toInstant()
        require(!start.isBefore(event.occurred.minusSeconds(5)) && (shared || start <= event.occurred))
        val clip = archive.optJSONObject("clip")?.let { value ->
            val id = value.getLong("camera_id")
            val from = OffsetDateTime.parse(value.getString("start_ts"))
            val to = OffsetDateTime.parse(value.getString("end_ts"))
            require(id == event.cameraId && from.toInstant() == start && to.toInstant() > maxOf(event.occurred, start))
            EventClip(id, from, to)
        }
        val reference = archive.optString("playback_ref").takeUnless { it.isBlank() || it == "null" }
        return EventEvidence(updated, state, start, clip, shared, reference)
    }
    suspend fun snapshot(id: String) = api.eventSnapshot(validEventId(id))
    suspend fun review(event: CameraEvent, zone: ZoneId, falsePositive: Boolean): CameraEvent {
        val value = api.json("api/camera-events/${validEventId(event.id)}/review", "POST",
            JSONObject().put("false_positive", falsePositive)) as JSONObject
        return CameraEvent.from(value, zone).also { require(it.id == event.id && it.ai != null) }
    }
    suspend fun page(filter: EventFilter, offset: Int = 0, selection: EventSelection? = null): EventPage {
        require(filter.days in setOf(1, 7, 30))
        val bounds = filter.dateBounds()
        val since = selection?.since ?: bounds?.first ?: Instant.now().minusSeconds(filter.days * 86400L).toString()
        val path = "api/camera-events?limit=30&offset=${offset.coerceAtLeast(0)}" +
            "&since=${encode(since)}" +
            (bounds?.let { "&until=${encode(it.second)}" } ?: "") +
            (filter.cameraId?.let { "&camera_id=$it" } ?: "") +
            (filter.kind?.let { "&kind=${it.code}" } ?: "") + (if (filter.unread) "&unread=true" else "") +
            (if (filter.source in setOf("ai", "camera")) "&source=${filter.source}" else "") +
            (filter.rule.trim().take(48).takeIf(String::isNotEmpty)?.let { "&rule=${encode(it)}" } ?: "") +
            (filter.condition?.let { "&condition=${it.code}" } ?: "") +
            (selection?.let { "&selection_id=${validEventId(it.id)}" } ?: "")
        val body = api.json(path) as JSONObject
        val zone = runCatching { ZoneId.of(body.getString("timezone")) }.getOrDefault(ZoneOffset.UTC)
        val rows = body.getJSONArray("items")
        val unread = body.optInt("unread_count")
        return EventPage((0 until rows.length()).map { CameraEvent.from(rows.getJSONObject(it), zone) },
            body.getInt("total"), body.optInt("offset"), body.optInt("offset") + rows.length() < body.getInt("total"),
            unread, body.optString("read_cursor").takeUnless { it.isBlank() || it == "null" },
            body.optInt("history_count"), zone, since,
            body.optJSONObject("selection")?.optString("id"),
            body.optJSONObject("selection")?.optJSONArray("visible_ids")?.strings().orEmpty(),
            WidgetUnread.fromEventPage(body.optJSONObject("unread_badge"), unread))
    }
    suspend fun selectFiltered(filter: EventFilter, page: EventPage): EventSelection {
        val request = JSONObject().put("through",requireNotNull(page.cursor)).put("since",page.since)
            .put("unread",filter.unread).put("visible_ids",JSONArray(page.items.map { it.id }))
        filter.dateBounds()?.let { request.put("until", it.second) }
        filter.cameraId?.let { request.put("camera_id",it) }
        filter.kind?.let { request.put("kind",it.code) }
        if (filter.source in setOf("ai", "camera")) request.put("source", filter.source)
        filter.rule.trim().take(48).takeIf(String::isNotEmpty)?.let { request.put("rule", it) }
        filter.condition?.let { request.put("condition", it.code) }
        val result = api.json("api/camera-events/selections","POST",request) as JSONObject
        return EventSelection(validEventId(result.getString("id")),result.getInt("count").also{require(it in 1..100_000)},
            page.since,result.optJSONArray("visible_ids")?.strings().orEmpty())
    }
    suspend fun readSelection(selection: EventSelection) {
        api.json("api/camera-events/selections/${validEventId(selection.id)}/read","POST",selection.action())
    }
    suspend fun prepareHistoryDeletion(): EventDeletion? {
        val result = api.json("api/camera-events/selections/history-delete", "POST", JSONObject()) as JSONObject
        val count = result.getInt("count").also { require(it in 0..110_000) }
        if (count == 0) return null
        return EventDeletion(count = count, snapshot = EventSelection(validEventId(result.getString("id")), count, "", emptySet()))
    }
    suspend fun cameras(): List<EventCamera> {
        val rows = (api.json("api/camera-events/cameras") as JSONObject).getJSONArray("items")
        return (0 until rows.length()).map { index -> rows.getJSONObject(index).let {
            EventCamera(it.getLong("id"), it.getString("name"), it.optBoolean("events_enabled"), it.optString("protocol"))
        } }
    }
    suspend fun preferences() = EventPreferences.from(api.json("api/camera-events/preferences") as JSONObject)
    suspend fun chooseNotifications(enabled: Boolean) = EventPreferences.from(api.json("api/camera-events/preferences", "PATCH",
        JSONObject().put("notifications", enabled)) as JSONObject)
    suspend fun chooseCamera(cameraId: Long, enabled: Boolean): EventPreferences {
        require(cameraId in 1..Int.MAX_VALUE.toLong())
        return EventPreferences.from(api.json("api/camera-events/preferences", "PATCH",
            JSONObject().put("camera_id", cameraId).put("enabled", enabled)) as JSONObject)
    }
    suspend fun save(value: EventPreferences): EventPreferences {
        require(value.startMinute in 0..1439 && value.endMinute in 0..1439)
        require(value.cameraSchedules.size <= 512 && value.cameraSchedules.keys.all { it in 1..Int.MAX_VALUE.toLong() })
        return EventPreferences.from(api.json("api/camera-events/preferences", "PUT", value.json()) as JSONObject)
    }
    suspend fun read(ids: Set<String>) {
        require(ids.size in 1..200)
        api.json("api/camera-events/read", "POST", JSONObject().put("ids", JSONArray(ids.map(::validEventId))))
    }
    suspend fun readAll(through: String) {
        require(through.length in 39..100)
        api.json("api/camera-events/read-all", "POST", JSONObject().put("through", through))
    }
    suspend fun delete(target: EventDeletion) {
        target.snapshot?.let {
            api.json("api/camera-events/selections/${validEventId(it.id)}/delete","POST",it.action())
            return
        }
        val ids = requireNotNull(target.ids)
        require(ids.size in 1..200)
        api.json("api/camera-events/delete", "POST", JSONObject().put("ids", JSONArray(ids.map(::validEventId))))
    }
    suspend fun updates(cursor: String?): JSONObject = api.longPoll("api/camera-events/updates?wait=${if (cursor == null) 0 else 25}" +
        (cursor?.let { "&after=${encode(it)}" } ?: "")) as JSONObject
}

private fun JSONArray.strings() = (0 until length()).map { validEventId(getString(it)) }.toSet()
private fun EventSelection.action() = JSONObject().put("excluded_ids",JSONArray(excluded.map(::validEventId)))

internal fun validEventId(value: String) = value.also {
    require(it.length == 36 && UUID.fromString(it).toString() == it.lowercase())
}
