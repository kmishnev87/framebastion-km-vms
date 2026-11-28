package ru.kmvms.mobile.push

import android.content.Context
import android.graphics.Bitmap
import android.os.SystemClock
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withTimeoutOrNull
import ru.kmvms.mobile.data.ApiProblem
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.NasException
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.ServerProfile
import ru.kmvms.mobile.diagnostics.AppDiagnostics
import ru.kmvms.mobile.diagnostics.DiagnosticArea
import ru.kmvms.mobile.diagnostics.DiagnosticCode
import ru.kmvms.mobile.events.EventFrameCache
import ru.kmvms.mobile.events.validEventId
import java.util.concurrent.TimeUnit

internal const val READY_FRAME_GRACE_MS = 750L
private const val FRAME_JOB_VERSION = 2
private const val FRAME_JOB_MAX_AGE_MS = 22_000L
private const val FRAME_JOB_BUDGET_MS = 7200L
private val fastSlots = Semaphore(4)
private val lateSlots = Semaphore(3)
private val lateProbeOffsets = longArrayOf(0, 500, 1400, 2800, 4600, 6100)

/** Bounded fetch of an existing card; a ready signal can arrive long after the alert. */
class EventPreviewWorker(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    override suspend fun doWork(): Result {
        if (inputData.getInt("frame_version", 0) != FRAME_JOB_VERSION) return Result.success()
        val profileId = inputData.getString("profile") ?: return Result.success()
        val eventId = inputData.getString("event")?.let { runCatching { validEventId(it) }.getOrNull() }
            ?: return Result.success()
        val instance = inputData.getString("instance") ?: return Result.success()
        val maxAge = if (inputData.getBoolean("ready_signal", false)) READY_SIGNAL_AGE_MS else FRAME_JOB_MAX_AGE_MS
        val born = inputData.getLong("queued_elapsed", -1L)
        val age = SystemClock.elapsedRealtime() - born
        if (born < 0 || age !in 0 until maxAge) return Result.success()
        val context = applicationContext
        val vault = ProfileVault(context)
        val profile = vault.profiles().find { it.id == profileId } ?: return Result.success()
        val store = PushStore(context)
        fun available() = SystemClock.elapsedRealtime() - born in 0 until maxAge &&
            store.binding(profileId)?.let { it.instance == instance && it.enabled } == true &&
            profile in vault.profiles() && runCatching { vault.signIn(profileId) }.getOrNull() != null &&
            MobileNotifications.awaitingPhoto(context, profileId, eventId)
        if (!available()) return Result.success()
        val start = SystemClock.elapsedRealtime()
        val bitmap = withTimeoutOrNull(minOf(FRAME_JOB_BUDGET_MS, maxAge - age)) retry@{
            if (!available()) return@retry null
            val api = runCatching { previewApi(context, profile) }.getOrNull() ?: return@retry null
            val first = SystemClock.elapsedRealtime()
            for (offset in lateProbeOffsets) {
                delay((first + offset - SystemClock.elapsedRealtime()).coerceAtLeast(0))
                if (!available()) return@retry null
                try {
                    return@retry lateSlots.withPermit {
                        if (!available()) return@withPermit null
                        EventFrameCache.load(context, profileId, eventId) { api.eventSnapshot(eventId, quick = true) }
                    }
                } catch (error: NasException) {
                    if (error.httpStatus != 404 && error.problem != ApiProblem.CONNECTION) return@retry null
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) { return@retry null }
            }
            null
        }
        val camera = inputData.getLong("camera", 0L).takeIf { it > 0 }
        val attached = bitmap != null && available() && MobileNotifications.attachPhoto(context, profileId, eventId, bitmap)
        if (attached || available()) AppDiagnostics.record(
            if (attached) DiagnosticCode.PUSH_PREVIEW_ATTACHED else DiagnosticCode.PUSH_PREVIEW_MISSING,
            DiagnosticArea.PUSH, profileId, eventId, camera, (SystemClock.elapsedRealtime() - start).toInt())
        return Result.success()
    }

    companion object {
        fun enqueue(context: Context, profileId: String, instance: String, event: PushEnvelope) {
            val camera = event.cameraId?.takeIf { event.preview && !event.test } ?: return
            enqueue(context, profileId, instance, event.eventId, camera, ready = false)
        }

        fun enqueueReady(context: Context, profileId: String, instance: String, eventId: String, cardJustPosted: Boolean = false) =
            enqueue(context, profileId, instance, eventId, 0L, ready = true, replace = cardJustPosted)

        private fun enqueue(
            context: Context, profileId: String, instance: String, eventId: String, camera: Long,
            ready: Boolean, replace: Boolean = false,
        ) {
            val request = OneTimeWorkRequestBuilder<EventPreviewWorker>()
                .setInputData(workDataOf("frame_version" to FRAME_JOB_VERSION, "profile" to profileId, "event" to eventId,
                    "instance" to instance, "camera" to camera, "ready_signal" to ready, "queued_elapsed" to SystemClock.elapsedRealtime()))
                // Give NotificationManager time to publish the original card before testing its presence.
                .setInitialDelay(160, TimeUnit.MILLISECONDS)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build()
            // Keep the legacy key so an APK upgrade does not fork work already queued.
            val key = if (ready) "push-frame-ready:$profileId:$eventId" else "push-frame:$profileId:$eventId"
            WorkManager.getInstance(context).enqueueUniqueWork(
                key,
                if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP, request)
        }
    }
}

/** Await an already-ready or legacy hint briefly; a known pending image cannot hold the alert. */
internal suspend fun showPushWithPreview(
    event: PushEnvelope, authorized: () -> Boolean, fetch: suspend () -> Bitmap?,
    post: (Bitmap?) -> Boolean, deferPhoto: () -> Unit,
) = coroutineScope {
    if (!authorized()) return@coroutineScope
    val load = if (event.preview && event.previewReady != false) async(Dispatchers.IO) {
        if (!fastSlots.tryAcquire()) return@async null
        try { fetch() } finally { fastSlots.release() }
    } else null
    // Post before waiting for a cancelled HTTP body read to unwind.
    val image = load?.let { withTimeoutOrNull(READY_FRAME_GRACE_MS) { it.await() } }
    if (image == null) load?.cancel()
    if (authorized() && post(image) && image == null && event.preview) deferPhoto()
}

private fun previewApi(context: Context, profile: ServerProfile): NasApi? {
    val vault = ProfileVault(context)
    val saved = vault.signIn(profile.id) ?: return null
    return NasApi(ServerAddress.parse(profile.address)).apply {
        useSession(saved.access); sessionUser(profile.username)
        allowSessionRenewal({ vault.signIn(profile.id) }, { expected, value -> vault.renewAccess(profile.id, expected, value) })
    }
}

internal suspend fun prepareEventPreview(context: Context, profile: ServerProfile, event: PushEnvelope): Bitmap? {
    val started = SystemClock.elapsedRealtime()
    val bitmap = try {
        val api = previewApi(context, profile) ?: return null
        EventFrameCache.load(context, profile.id, event.eventId) { api.eventSnapshot(event.eventId, quick = true) }
    } catch (cancelled: CancellationException) { throw cancelled }
    catch (_: Exception) { null }
    if (bitmap != null) AppDiagnostics.record(DiagnosticCode.PUSH_PREVIEW_READY,
        DiagnosticArea.PUSH, profile.id, event.eventId, event.cameraId, (SystemClock.elapsedRealtime() - started).toInt())
    return bitmap
}
