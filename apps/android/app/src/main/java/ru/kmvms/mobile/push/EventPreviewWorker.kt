package ru.kmvms.mobile.push

import android.content.Context
import android.graphics.Bitmap
import android.os.Build
import android.os.SystemClock
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import kotlinx.coroutines.CancellationException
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
import ru.kmvms.mobile.diagnostics.PhotoResult
import ru.kmvms.mobile.diagnostics.PhotoTrace
import ru.kmvms.mobile.events.EventFrameCache
import ru.kmvms.mobile.events.validEventId
import java.util.concurrent.TimeUnit

private const val FRAME_JOB_VERSION = 2
private const val FRAME_JOB_MAX_AGE_MS = 22_000L
private const val FRAME_JOB_BUDGET_MS = 20_000L
private const val PHOTO_QUICK_MS = 3200
private const val PHOTO_RECOVERY_MS = 9000
private val recoverySlots = Semaphore(2)
private class SkipPhoto : Exception()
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
        // For expedited ready images the OS can schedule us before the card
        // shows up in getActiveNotifications(). Never create a card ourselves.
        if (inputData.getBoolean("immediate", false) && !available()) delay(160)
        if (!available()) return Result.success()
        val start = SystemClock.elapsedRealtime()
        val deadline = minOf(start + FRAME_JOB_BUDGET_MS, born + maxAge)
        val camera = inputData.getLong("camera", 0L).takeIf { it > 0 }
        val bitmap = withTimeoutOrNull(deadline - start) retry@{
            val api = runCatching { previewApi(context, profile) }.getOrNull() ?: return@retry null
            var transientFailures = 0
            var prolonged = false
            for (index in 0..lateProbeOffsets.size) {
                if (!prolonged) {
                    if (index >= lateProbeOffsets.size) break
                    delay((start + lateProbeOffsets[index] - SystemClock.elapsedRealtime()).coerceAtLeast(0))
                }
                val budget = if (prolonged) PHOTO_RECOVERY_MS else PHOTO_QUICK_MS
                suspend fun fetch(): Bitmap? = lateSlots.withPermit {
                    if (!available() || deadline - SystemClock.elapsedRealtime() < budget) return@withPermit null
                    val trace = PhotoTrace(index + 1, budget)
                    val began = SystemClock.elapsedRealtime()
                    var outcome = PhotoResult.INVALID
                    try {
                        val image = EventFrameCache.load(context, profileId, eventId, trace) {
                            // A history view may have held this cache lock. Do not start a
                            // truncated HTTP call or use a binding revoked in the meantime.
                            if (!available() || deadline - SystemClock.elapsedRealtime() < budget) {
                                outcome = if (available()) PhotoResult.EXPIRED else PhotoResult.INACTIVE
                                throw SkipPhoto()
                            }
                            api.eventSnapshot(eventId, quick = true, trace = trace)
                        }
                        if (image != null) outcome = PhotoResult.OK
                        image
                    } catch (_: SkipPhoto) {
                        null
                    } catch (error: NasException) {
                        outcome = when (error.problem) {
                            ApiProblem.AUTHENTICATION, ApiProblem.FORBIDDEN -> PhotoResult.AUTH
                            ApiProblem.CONNECTION -> trace.io ?: PhotoResult.IO
                            else -> PhotoResult.HTTP
                        }
                        throw error
                    } catch (cancelled: CancellationException) {
                        outcome = PhotoResult.CANCELLED
                        throw cancelled
                    } finally {
                        AppDiagnostics.record(DiagnosticCode.PUSH_PHOTO_ATTEMPT, DiagnosticArea.PUSH,
                            profileId, eventId, camera, (SystemClock.elapsedRealtime() - began).toInt(), trace.finish(outcome))
                    }
                }
                try {
                    // Reserve at least one of the three slots for fresh notifications.
                    return@retry if (prolonged) recoverySlots.withPermit { fetch() } else fetch()
                } catch (error: NasException) {
                    if (prolonged) break
                    if (error.httpStatus == 404) continue // JPEG not ready on older servers
                    if (error.problem != ApiProblem.CONNECTION &&
                        error.httpStatus !in setOf(408, 500, 502, 503, 504)) break
                    transientFailures++
                    prolonged = transientFailures >= 2 || index == lateProbeOffsets.lastIndex ||
                        deadline - SystemClock.elapsedRealtime() < PHOTO_QUICK_MS + PHOTO_RECOVERY_MS + 300
                    if (prolonged) delay(200)
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) { break }
            }
            null
        }
        if (bitmap != null) AppDiagnostics.record(DiagnosticCode.PUSH_PREVIEW_READY, DiagnosticArea.PUSH,
            profileId, eventId, camera, (SystemClock.elapsedRealtime() - start).toInt())
        val attached = bitmap != null && available() && MobileNotifications.attachPhoto(context, profileId, eventId, bitmap)
        if (attached || available()) AppDiagnostics.record(
            if (attached) DiagnosticCode.PUSH_PREVIEW_ATTACHED else DiagnosticCode.PUSH_PREVIEW_MISSING,
            DiagnosticArea.PUSH, profileId, eventId, camera, (SystemClock.elapsedRealtime() - start).toInt())
        return Result.success()
    }

    companion object {
        fun enqueue(context: Context, profileId: String, instance: String, event: PushEnvelope) {
            val camera = event.cameraId?.takeIf { event.preview && !event.test } ?: return
            enqueue(context, profileId, instance, event.eventId, camera, ready = false, immediate = event.previewReady == true)
        }

        fun enqueueReady(context: Context, profileId: String, instance: String, eventId: String, cardJustPosted: Boolean = false) =
            enqueue(context, profileId, instance, eventId, 0L, ready = true, replace = cardJustPosted,
                immediate = cardJustPosted)

        private fun enqueue(
            context: Context, profileId: String, instance: String, eventId: String, camera: Long,
            ready: Boolean, replace: Boolean = false, immediate: Boolean = false,
        ) {
            val expedite = immediate && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S
            val request = OneTimeWorkRequestBuilder<EventPreviewWorker>()
                .setInputData(workDataOf("frame_version" to FRAME_JOB_VERSION, "profile" to profileId, "event" to eventId,
                    "instance" to instance, "camera" to camera, "ready_signal" to ready, "immediate" to expedite,
                    "queued_elapsed" to SystemClock.elapsedRealtime()))
                // A local NAS can be reachable on LAN/VPN without Android Internet validation.
                // The card check, session and finite retry budget still apply.
                .apply {
                    if (expedite) setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                    else setInitialDelay(160, TimeUnit.MILLISECONDS)
                }.build()
            // Keep the legacy key so an APK upgrade does not fork work already queued.
            val key = if (ready) "push-frame-ready:$profileId:$eventId" else "push-frame:$profileId:$eventId"
            WorkManager.getInstance(context).enqueueUniqueWork(
                key,
                if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP, request)
        }
    }
}

/** Only an in-memory image can join the first alert. No I/O precedes that alert. */
internal fun postPushFirst(
    event: PushEnvelope, cached: () -> Bitmap?,
    post: (Bitmap?) -> Boolean, deferPhoto: () -> Unit,
) {
    val image = if (event.preview && !event.test) cached() else null
    if (post(image) && image == null && event.preview && !event.test) deferPhoto()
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
