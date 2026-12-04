package ru.kmvms.mobile.archive

import org.json.JSONObject
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.media.MediaLease
import java.net.URLEncoder
import java.time.*

private fun JSONObject.optionalText(key: String) = optString(key).takeUnless { it.isBlank() || it == "null" }
data class ArchiveCamera(val id: Long, val name: String, val deleted: Boolean, val value: String = "camera:$id", val filterById: Boolean = false)
data class Recording(val id: Long, val root: String?, val reference: String?, val cameraId: Long,
                     val camera: String, val filename: String, val displayTime: String,
                     val startedSystem: String?, val endedSystem: String?, val mime: String?,
                     val size: String, val canPlay: Boolean, val canDownload: Boolean = canPlay) {
    val identityKey: String get() = reference ?: "${root.orEmpty()}:$id"
    fun identity() = JSONObject().apply {
        if (reference != null) put("recording_ref", reference)
        else { put("segment_id", id); root?.let { put("archive_root_id", it) } }
    }
    fun query() = if (reference != null) "recording_ref=" + encode(reference)
        else "segment_id=$id" + (root?.let { "&archive_root_id=" + encode(it) } ?: "")
    fun instant(zone: ZoneId): Instant? = startedSystem?.let { parseTime(it, zone) }
    companion object {
        fun fromJson(value: JSONObject) = Recording(value.getLong("segment_id"), value.optionalText("archive_root_id"),
            value.optionalText("recording_ref"), value.getLong("camera_id"), value.getString("camera"),
            value.getString("filename"), value.optString("created_at"), value.optionalText("started_at_system"),
            value.optionalText("ended_at_system"), value.optionalText("mime_type"), value.optString("size_human"),
            value.optBoolean("playback_available"), value.optBoolean("download_available"))
    }
}
data class RecordingPage(val items: List<Recording>, val total: Int?, val more: Boolean, val zone: ZoneId,
                         val summaryRevision: String? = null)
data class ArchiveOptions(val names: List<String>, val exportable: List<ArchiveCamera>, val cameras: List<ArchiveCamera>)
data class Clip(val id: String, val title: String, val camera: String, val status: String,
                val progress: Int, val filename: String?, val size: Long, val canDownload: Boolean,
                val start: String?, val end: String?, val gaps: Int = 0, val errorCode: String? = null,
                val durationSeconds: Double? = null, val canCancel: Boolean = false, val canRetry: Boolean = false,
                val packageState: ClipPackage? = null) {
    companion object {
        fun fromJson(value: JSONObject) = Clip(value.getString("id"), value.optionalText("title") ?: value.optionalText("filename").orEmpty(),
            value.optJSONObject("camera")?.optString("label").orEmpty(), value.getString("status"), value.optInt("progress_percent"),
            value.optionalText("filename"), value.optLong("output_size_bytes"), value.optBoolean("download_ready"),
            value.optionalText("start_ts_utc") ?: value.optionalText("start_ts"), value.optionalText("end_ts_utc") ?: value.optionalText("end_ts"),
            value.optJSONArray("gap_warnings")?.length() ?: 0, value.optionalText("error_code"),
            value.optDouble(if (value.has("output_duration_seconds")) "output_duration_seconds" else "duration_seconds")
                .takeIf { it.isFinite() && it > 0 }, value.optBoolean("can_cancel"), value.optBoolean("can_retry"),
            value.optJSONObject("package")?.let { ClipPackage(it.optInt("selected_count"), it.optInt("ready_count"), packageItems(it), it.optString("mode") == "chronology") })
    }
}
data class ClipLimits(val seconds: Long, val background: Boolean, val packages: Boolean = false, val portableTimeline: Boolean = false)
data class ClipCoverage(val start: Instant, val end: Instant)
data class ClipPlan(val recorded: Double, val gaps: Double, val bytes: Long?, val canStart: Boolean,
                    val spaceWarning: Boolean, val coverage: List<ClipCoverage>, val coverageTruncated: Boolean)
data class ClipPackageItem(val cameraId: Long, val camera: String, val status: String, val seconds: Double?, val bytes: Long?, val error: String?)
data class ClipPackage(val selected: Int, val ready: Int, val items: List<ClipPackageItem>, val portableTimeline: Boolean = false)
data class ClipPackagePlan(val items: List<ClipPackageItem>, val exportable: Int, val bytes: Long?, val canStart: Boolean, val spaceWarning: Boolean)

private fun packageItems(value: JSONObject): List<ClipPackageItem> {
    val items = value.optJSONArray("items") ?: return emptyList()
    return (0 until items.length()).map { i -> items.getJSONObject(i).let {
        ClipPackageItem(it.getLong("camera_id"), it.getString("label"), it.getString("status"),
            it.optDouble(if (it.has("output_duration_seconds")) "output_duration_seconds" else "recorded_seconds").takeIf { seconds -> seconds.isFinite() && seconds > 0 },
            it.optLong("estimated_bytes").takeIf { bytes -> bytes > 0 }, it.optionalText("error_code"))
    } }
}

data class ClipActivity(val id: String, val status: String, val progress: Int, val ready: Boolean, val isPackage: Boolean = false) {
    val pending get() = status in setOf("queued", "running", "cancelling")
}

class ArchiveApi(val api: NasApi) {
    suspend fun options(): ArchiveOptions {
        val value = api.json("api/recordings/cameras") as JSONObject
        val names = value.getJSONArray("items"); val exportable = value.getJSONArray("export_items")
        val legacyNames = (0 until names.length()).map { names.getString(it) }
        val exportItems = (0 until exportable.length()).map {
            exportable.getJSONObject(it).let { item -> ArchiveCamera(item.getString("id").toLong(), item.getString("name"), item.optBoolean("deleted")) }
        }
        val browser = value.optJSONArray("camera_items")
        val cameras = if (browser != null) (0 until browser.length()).map { index ->
            val item = browser.getJSONObject(index)
            ArchiveCamera(item.getString("id").toLong(), item.getString("name"), item.optBoolean("deleted"), item.getString("value"), true)
        } else legacyNames.map { name ->
            val old = exportItems.find { it.name == name }
            ArchiveCamera(old?.id ?: 0, name, old?.deleted == true, name)
        }
        return ArchiveOptions(legacyNames, exportItems, cameras.sortedBy { it.deleted })
    }
    suspend fun list(camera: String? = null, date: LocalDate? = null, offset: Int = 0, cameraId: Long? = null,
                     summaryRevision: String? = null): RecordingPage {
        require(cameraId == null || cameraId > 0)
        val path = "api/recordings?limit=30&offset=$offset" + (cameraId?.let { "&camera_id=$it" } ?: camera?.let { "&camera=" + encode(it) } ?: "") +
            (date?.let { "&date=$it" } ?: "") +
            (summaryRevision?.let { "&include_summary=false&summary_revision=" + encode(it) } ?: "")
        val value = api.json(path) as JSONObject
        val items = value.getJSONArray("items")
        val zone = try { ZoneId.of(value.getJSONObject("timezone").getString("id")) } catch (_: Exception) { ZoneOffset.UTC }
        return RecordingPage((0 until items.length()).map { Recording.fromJson(items.getJSONObject(it)) },
            value.optInt("total", -1).takeIf { it >= 0 },
            value.getJSONObject("pagination").optBoolean("has_more"), zone,
            value.optionalText("summary_revision")?.takeIf { it.length <= 64 })
    }
    suspend fun authorize(recording: Recording): MediaLease = authorizeRecording(recording, "stream")

    suspend fun authorizeDownload(recording: Recording): MediaLease = authorizeRecording(recording, "download")

    private suspend fun authorizeRecording(recording: Recording, action: String): MediaLease {
        val value = api.json("api/recordings/media-token", "POST", recording.identity().put("action", action)) as JSONObject
        return MediaLease(value.getString("media_token"), value.getLong("expires_in"))
    }
    suspend fun deleteRecording(recording: Recording, operationId: String) {
        require(java.util.UUID.fromString(operationId).toString() == operationId)
        val result = api.json("api/recordings?${recording.query()}&operation_id=$operationId", "DELETE") as JSONObject
        check(result.optBoolean("ok"))
    }
    suspend fun clips(offset: Int = 0): Pair<List<Clip>, Boolean> {
        val value = api.json("api/archive/exports?saved_only=true&limit=30&offset=$offset&include_packages=true") as JSONObject
        val items = value.getJSONArray("items")
        return (0 until items.length()).map { Clip.fromJson(items.getJSONObject(it)) }
            .filter { it.status in setOf("done", "queued", "running", "failed", "interrupted", "cancelled", "cancelling") } to value.optBoolean("has_more")
    }
    suspend fun createClip(cameraId: Long, title: String, start: OffsetDateTime, end: OffsetDateTime, requestId: String? = null): Clip {
        val body = JSONObject().put("camera_id", cameraId).put("title", title).put("start_ts", start.toString()).put("end_ts", end.toString())
        if (requestId != null) body.put("background", true).put("request_id", validId(requestId))
        return Clip.fromJson(api.json("api/archive/exports", "POST", body) as JSONObject)
    }
    suspend fun generate(id: String): Clip = Clip.fromJson(api.generateClip(validId(id)) as JSONObject)
    suspend fun createPackage(cameraIds: List<Long>, title: String, start: OffsetDateTime, end: OffsetDateTime, requestId: String,
                              portableTimeline: Boolean = false): Clip {
        val body = packagePayload(cameraIds, start, end).put("title", title).put("request_id", validId(requestId))
        if (portableTimeline) body.put("mode", "chronology")
        return Clip.fromJson(api.json("api/archive/exports/package", "POST", body) as JSONObject)
    }
    private fun packagePayload(cameraIds: List<Long>, start: OffsetDateTime, end: OffsetDateTime): JSONObject {
        require(cameraIds.size in 2..16 && cameraIds.distinct().size == cameraIds.size && cameraIds.all { it > 0 })
        return JSONObject().put("camera_ids", org.json.JSONArray(cameraIds)).put("start_ts", start.toInstant().toString()).put("end_ts", end.toInstant().toString())
    }
    suspend fun previewPackage(cameraIds: List<Long>, start: OffsetDateTime, end: OffsetDateTime): ClipPackagePlan {
        val value = api.json("api/archive/exports/package/preview", "POST", packagePayload(cameraIds, start, end)) as JSONObject
        return ClipPackagePlan(packageItems(value), value.optInt("exportable_count"), value.optLong("estimated_bytes").takeIf { it > 0 },
            value.optBoolean("can_start"), value.optBoolean("estimate_exceeds_budget"))
    }
    suspend fun clip(id: String): Clip = Clip.fromJson(api.json("api/archive/exports/${validId(id)}") as JSONObject)
    suspend fun manifest(id: String) { api.prepareClipManifest(validId(id)) }
    suspend fun limits(): ClipLimits = (api.json("api/archive/exports/limits") as JSONObject).let {
        ClipLimits(it.getLong("max_duration_seconds"), it.optBoolean("background_queue"), it.optBoolean("package_exports"),
            it.optBoolean("portable_timeline_exports"))
    }
    suspend fun previewClip(camera: Long, start: OffsetDateTime, end: OffsetDateTime): ClipPlan {
        val value = api.json("api/archive/exports/preview?camera_id=$camera&start_ts=${encode(start.toInstant().toString())}&end_ts=${encode(end.toInstant().toString())}") as JSONObject
        val episodes = value.optJSONArray("episodes")
        return ClipPlan(value.getDouble("recorded_seconds"), value.getDouble("gap_seconds"),
            value.optLong("estimated_bytes").takeIf { it > 0 }, value.optBoolean("can_start", true), value.optBoolean("estimate_exceeds_budget"),
            (0 until (episodes?.length() ?: 0)).map { i -> episodes!!.getJSONObject(i).let {
                ClipCoverage(Instant.parse(it.getString("start_utc")), Instant.parse(it.getString("end_utc")))
            } }, value.optBoolean("coverage_truncated"))
    }
    suspend fun activity(ids: List<String>): List<ClipActivity> {
        if (ids.isEmpty()) return emptyList()
        val items = (api.json("api/archive/exports/activity?ids=${ids.joinToString(",") { validId(it) }}") as JSONObject).getJSONArray("items")
        return (0 until items.length()).map { i -> items.getJSONObject(i).let {
            ClipActivity(it.getString("id"), it.getString("status"), it.optInt("progress_percent"), it.optBoolean("download_ready"), it.optBoolean("is_package"))
        } }
    }
    suspend fun changeClip(id: String, retry: Boolean): Clip = Clip.fromJson(api.json(
        "api/archive/exports/${validId(id)}/${if (retry) "retry" else "cancel"}", "POST", JSONObject()) as JSONObject)
    suspend fun downloadToken(id: String): JSONObject = api.json("api/archive/exports/${validId(id)}/download-token", "POST", JSONObject()) as JSONObject
    suspend fun deleteClip(id: String) { api.json("api/archive/exports/${validId(id)}?confirm=true", "DELETE") }
    private fun validId(value: String) = value.also { require(it.matches(Regex("[a-fA-F0-9-]{1,64}"))) }
}

fun encode(value: String): String = URLEncoder.encode(value, Charsets.UTF_8.name())
fun parseTime(value: String, zone: ZoneId): Instant? = try { OffsetDateTime.parse(value).toInstant() }
    catch (_: Exception) { try { LocalDateTime.parse(value).atZone(zone).toInstant() } catch (_: Exception) { null } }
fun zoneLabel(zone: ZoneId): String = zone.rules.getOffset(Instant.now()).id.let { if (it == "Z") "UTC" else "UTC$it" }
