package ru.kmvms.mobile.chronology

import org.json.JSONObject
import ru.kmvms.mobile.archive.encode
import ru.kmvms.mobile.archive.parseTime
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.Camera
import org.json.JSONArray
import ru.kmvms.mobile.media.MediaLease
import java.time.Instant
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.ZoneOffset
import kotlin.math.roundToLong

// Map both ends of [start, end) onto representable instants, without
// skipping an already exact millisecond or landing before a fractional start.
internal fun Instant.timelineMillis(): Long =
    toEpochMilli() + if (nano % 1_000_000 == 0) 0L else 1L

data class TimelineRange(val start: Long, val end: Long) {
    fun contains(position: Long) = position >= start && position < end
}

data class TimelineRanges(val zone: ZoneId, val cameras: Map<Long, List<TimelineRange>>,
    val complete: Set<Long> = emptySet(), val from: Long = 0, val coveredUntil: Long = 0) {
    fun confirmedGap(id: Long, position: Long, age: Long): Boolean =
        age in 0L until 60_000L && id in complete && position >= from && position < coveredUntil &&
            cameras[id]?.none { it.contains(position) } == true
}

data class TimelineSource(
    val cameraId: Long,
    val segmentId: Long,
    val root: String,
    val reference: String?,
    val start: Long,
    val end: Long,
    val mime: String?,
) {
    val key: String get() = "$cameraId:$root:$segmentId"
    fun covers(position: Long) = position >= start && position < end
    fun query() = reference?.let { "playback_ref=${encode(it)}" }
        ?: "segment_id=$segmentId&archive_root_id=${encode(root)}"
}

sealed interface TimelineLookup {
    data class Video(val source: TimelineSource) : TimelineLookup
    data object Empty : TimelineLookup
    data object Unavailable : TimelineLookup
}

class ChronologyApi(val api: NasApi) {
    suspend fun cameras(): List<Camera> {
        val rows = api.json("api/chronology/cameras") as JSONArray
        return (0 until rows.length()).map { Camera.fromJson(rows.getJSONObject(it)) }
    }
    private fun rangeInstant(row: JSONObject, field: String, zone: ZoneId): Instant? =
        runCatching { OffsetDateTime.parse(row.optString(field)).toInstant() }.getOrNull()
            ?: parseTime(row.optString("${field}_system").ifBlank { row.optString(field) }, zone)
    suspend fun ranges(cameraIds: List<Long>, from: Instant, to: Instant): TimelineRanges {
        require(cameraIds.isNotEmpty() && cameraIds.all { it > 0 } && to > from)
        val body = api.json("api/chronology/ranges?camera_ids=${cameraIds.distinct().joinToString(",")}" +
            "&from=${encode(from.toString())}&to=${encode(to.toString())}") as JSONObject
        val zone = runCatching { ZoneId.of(body.getJSONObject("timezone").getString("id")) }.getOrDefault(ZoneOffset.UTC)
        val items = body.getJSONObject("items")
        val complete = mutableSetOf<Long>()
        val observed = rangeInstant(body, "observed_at", zone)?.toEpochMilli()
        val coverage = cameraIds.distinct().associateWith { id ->
            val ranges = items.optJSONObject(id.toString())?.optJSONArray("ranges")
            val valid = if (ranges == null) emptyList() else (0 until ranges.length()).mapNotNull { index ->
                val range = ranges.getJSONObject(index)
                val start = rangeInstant(range, "start", zone)?.timelineMillis()
                val end = rangeInstant(range, "end", zone)?.timelineMillis()
                if (start != null && end != null && end > start) TimelineRange(start, end) else null
            }.sortedBy { it.start }
            if (ranges != null && valid.size == ranges.length() &&
                items.optJSONObject(id.toString())?.optBoolean("coverage_complete") == true) complete.add(id)
            valid
        }
        return TimelineRanges(zone, coverage, complete, from.toEpochMilli(),
            minOf(to.toEpochMilli(), observed?.minus(600_000L) ?: Long.MIN_VALUE))
    }

    suspend fun nextRecording(cameraIds: List<Long>, position: Long): Long? {
        require(cameraIds.isNotEmpty() && cameraIds.size <= 64 && cameraIds.all { it > 0 })
        val after = encode(Instant.ofEpochMilli(position).toString())
        val body = api.json("api/chronology/next-recording?camera_ids=${cameraIds.distinct().joinToString(",")}&after=$after") as JSONObject
        return body.optJSONObject("next")?.getString("timestamp_utc")?.let { Instant.parse(it).timelineMillis() }
    }

    suspend fun resolve(cameraId: Long, position: Long, playbackRef: String? = null): TimelineLookup {
        require(cameraId > 0)
        // Two civil clock readings can be identical at the fall DST boundary.
        // Send the actual selected instant and keep the time zone for display.
        val reference = playbackRef?.let { "&playback_ref=${encode(it)}" }.orEmpty()
        val body = api.json("api/chronology/playback?camera_id=$cameraId&ts=${encode(Instant.ofEpochMilli(position).toString())}$reference") as JSONObject
        if (!body.optBoolean("has_video")) {
            return if (body.optString("availability_status", "no_recording") == "no_recording") TimelineLookup.Empty
                else TimelineLookup.Unavailable
        }
        require(body.getLong("camera_id") == cameraId)
        val root = body.getString("archive_root_id").also { require(it.isNotBlank()) }
        val duration = body.getDouble("duration_sec")
        val offset = body.getDouble("offset_sec")
        require(duration.isFinite() && duration > 0 && offset.isFinite() && offset >= 0 && offset < duration)
        // The NAS supports legacy local-naive archive timestamps. Its offset is
        // already resolved against the requested instant; never assume file_start
        // without a timezone is UTC and shift an old archive by several hours.
        val offsetUs = (offset * 1_000_000).roundToLong()
        val start = position - offsetUs / 1000
        val end = position + ((duration * 1_000_000).roundToLong() - offsetUs + 999) / 1000
        return TimelineLookup.Video(TimelineSource(cameraId, body.getLong("segment_id"), root,
            body.optString("playback_ref").takeUnless { it.isBlank() || it == "null" },
            start, end,
            body.optString("mime_type").takeUnless { it.isBlank() || it == "null" }))
    }

    suspend fun authorize(source: TimelineSource): MediaLease {
        val body = api.json("api/chronology/media-token?${source.query()}", "POST", JSONObject()) as JSONObject
        return MediaLease(body.getString("media_token"), body.getLong("expires_in"))
    }
}
